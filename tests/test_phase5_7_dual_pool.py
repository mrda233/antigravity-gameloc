"""
Phase 5.7 Unit Tests:
  1. Dual-pool lane quota mapping (`1+1 / 2+1 / 4+2 / 8+2`, total <= 10)
  2. Stage 1 four-wave database concurrency & strict wave barrier + term inheritance
  3. Stage 3B dual-pool work-stealing (small pool steals untouched large epoch,
     never splits an active epoch, Layer 0 warmup fork & cooperative pause)
  4. MCP `app_flywheel_matrix` dual-pool `large_counts / small_counts / pool` reporting
"""

from __future__ import annotations

import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.glossary import load_workspace_glossary
from core.models import DocumentIR, ProjectManifest, TextUnit
from core.term_graph import match_terms_with_chain
from core.workspace import GameWorkspace
from mcp_app.mcp_server import GameLocMcpServer
from pipeline.flywheel import (
    ChunkTask,
    FlywheelCheckpoint,
    FlywheelExecutor,
    make_chunk_key,
    resolve_dual_pool_lanes,
)
from pipeline.runner import (
    MAX_CONCURRENCY,
    _absorb_chunk_into_glossary_pairs,
    reset_workspace_translation,
    run_mode_b,
)

_ANCHOR_RE = re.compile(r"^\[#([0-9A-Za-z_]+)\]\s*(.*)$")


def _echo_translate_prompt(messages: List[Dict[str, str]], *, prefix: str = "译:") -> str:
    """Deterministic mock ChatFn that echoes [#xxxx] anchors with translated text."""
    user_text = messages[-1]["content"]
    marker = "【待翻译锚点文本】\n"
    idx = user_text.rfind(marker)
    block = user_text[idx + len(marker) :] if idx >= 0 else user_text
    out_lines: List[str] = []
    for raw in block.splitlines():
        m = _ANCHOR_RE.match(raw.strip())
        if not m:
            continue
        uid, rest = m.group(1), m.group(2)
        # Preserve [field] or 【speaker】 prefix
        fm = re.match(r"^(\[[^\]]+\]|【[^】]+】)\s*(.*)$", rest)
        if fm:
            out_lines.append(f"[#{uid}] {fm.group(1)} {prefix}{fm.group(2)}")
        else:
            out_lines.append(f"[#{uid}] {prefix}{rest}")
    return "\n".join(out_lines)


def _init_minimal_workspace(root: Path, docs: List[DocumentIR]) -> GameWorkspace:
    ws = GameWorkspace(root)
    ws.ensure_layout()
    mf = ProjectManifest(
        project_name="test_phase57",
        game_dir=str(root / "fake_game"),
        engine_family="rpg",
        adapter_name="rpgmaker_rgss3",
        engine_label="RPG Maker VX Ace",
        encoding="utf-8",
        state="extracted",
        documents=[
            {"doc_id": d.doc_id, "doc_kind": d.doc_kind, "rel_txt_path": d.rel_txt_path, "unit_count": len(d.units)}
            for d in docs
        ],
        stats={
            "total_documents": len(docs),
            "database_documents": sum(1 for d in docs if d.doc_kind == "database"),
            "script_documents": sum(1 for d in docs if d.doc_kind != "database"),
            "total_units": sum(len(d.units) for d in docs),
        },
    )
    ws.save_manifest(mf)
    for d in docs:
        ws.save_document_map(d)
    return ws


class TestPhase57DualPoolAndWaves(unittest.TestCase):
    def test_01_resolve_dual_pool_lanes_tiers(self) -> None:
        self.assertEqual(MAX_CONCURRENCY, 8)
        self.assertEqual(resolve_dual_pool_lanes(1), (1, 1))
        self.assertEqual(resolve_dual_pool_lanes(2), (2, 1))
        self.assertEqual(resolve_dual_pool_lanes(4), (4, 2))
        self.assertEqual(resolve_dual_pool_lanes(8), (8, 2))
        # Clamp above 8 and ensure total <= 10
        l_hi, s_hi = resolve_dual_pool_lanes(16)
        self.assertEqual((l_hi, s_hi), (8, 2))
        self.assertLessEqual(l_hi + s_hi, 10)
        # Single-pool fallback
        self.assertEqual(resolve_dual_pool_lanes(4, enable_dual_pool=False), (4, 0))

    def test_02_stage1_four_wave_dependency_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def _make_db_doc(stem: str, entries: List[Tuple[str, str]]) -> DocumentIR:
                units = [
                    TextUnit(uid=f"{i:04d}", source=src, field_name="name", context=f"{stem}#{i}")
                    for i, (src, _) in enumerate(entries, start=1)
                ]
                return DocumentIR(
                    doc_id=f"db_{stem}",
                    doc_kind="database",
                    rel_txt_path=f"database/{stem}.txt",
                    source_file=f"Data/{stem}.rvdata2",
                    encoding="utf-8",
                    token_profile="rpgmaker",
                    units=units,
                )

            docs = [
                _make_db_doc("Actors", [("トルテ", "托尔蒂")]),
                _make_db_doc("Classes", [("聖騎士", "圣骑士")]),
                _make_db_doc("Skills", [("トルテ斬り", "托尔蒂斩")]),
                _make_db_doc("States", [("魅了", "魅惑")]),
                _make_db_doc("Enemies", [("魔蛇", "魔蛇")]),
                _make_db_doc("Weapons", [("聖剣", "圣剑")]),
                _make_db_doc("Armors", [("銀鎧", "银铠")]),
                _make_db_doc("Items", [("魔蛇の牙", "魔蛇之牙")]),
            ]
            ws = _init_minimal_workspace(root / "ws", docs)

            events_lock = threading.Lock()
            events: List[Tuple[str, str, float]] = []
            prompts_by_src: Dict[str, str] = {}

            def _lead_chat(messages: List[Dict[str, str]]) -> str:
                user_msg = messages[-1]["content"]
                marker = "【待翻译锚点文本】\n"
                body = user_msg[user_msg.rfind(marker) + len(marker) :] if marker in user_msg else user_msg
                # Detect which doc source is being translated (exact match inside anchor body)
                tag = "unknown"
                body_lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
                for d in docs:
                    if any(ln.endswith(f"] {d.units[0].source}") or ln.endswith(f"]{d.units[0].source}") for ln in body_lines):
                        tag = d.doc_id
                        break
                t0 = time.monotonic()
                with events_lock:
                    events.append(("start", tag, t0))
                    prompts_by_src[tag] = user_msg
                time.sleep(0.03)
                out = _echo_translate_prompt(messages, prefix="汉化_")
                t1 = time.monotonic()
                with events_lock:
                    events.append(("end", tag, t1))
                return out

            res = run_mode_b(
                ws,
                chat_fn=_lead_chat,
                lead_chat_fn=_lead_chat,
                concurrency=4,
                direct_through=True,
                auto_inject=False,
            )
            self.assertTrue(res.ok, res.message)

            starts = {tag: ts for kind, tag, ts in events if kind == "start"}
            ends = {tag: ts for kind, tag, ts in events if kind == "end"}

            # Wave 1 (Actors -> Classes) strictly serial and finishes before Wave 2
            self.assertLessEqual(ends["db_Actors"], starts["db_Classes"] + 1e-4)
            wave1_end = max(ends["db_Actors"], ends["db_Classes"])
            wave2_start = min(starts["db_Skills"], starts["db_States"], starts["db_Enemies"])
            self.assertLessEqual(wave1_end, wave2_start + 1e-4)

            # Wave 2 finishes before Wave 3A (Weapons || Armors)
            wave2_end = max(ends["db_Skills"], ends["db_States"], ends["db_Enemies"])
            wave3a_start = min(starts["db_Weapons"], starts["db_Armors"])
            self.assertLessEqual(wave2_end, wave3a_start + 1e-4)

            # Wave 3A finishes before Wave 3B (Items)
            wave3a_end = max(ends["db_Weapons"], ends["db_Armors"])
            self.assertLessEqual(wave3a_end, starts["db_Items"] + 1e-4)

            # Cross-wave term inheritance: Wave 1 'トルテ' visible in Wave 2 'db_Skills',
            # Wave 2 '魔蛇' visible in Wave 3B 'db_Items'
            self.assertIn("トルテ", prompts_by_src["db_Skills"])
            self.assertIn("汉化_トルテ", prompts_by_src["db_Skills"])
            self.assertIn("魔蛇", prompts_by_src["db_Items"])
            self.assertIn("汉化_魔蛇", prompts_by_src["db_Items"])

    def test_03_stage3b_dual_pool_work_stealing_and_epoch_atomicity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 4 large docs (2 chunks each) + 1 tiny map (1 chunk)
            # With concurrency=2 -> (2 large lanes + 1 small lane = 3 lanes).
            # Small lane finishes the 1 tiny doc quickly and must steal an untouched large epoch!
            docs: List[DocumentIR] = []
            tasks: List[ChunkTask] = []

            for idx in range(1, 5):
                doc_id = f"script_Large{idx:02d}"
                u1 = TextUnit(uid="0001", source=f"大剧情{idx}第1段" + ("あ" * 1200))
                u2 = TextUnit(uid="0002", source=f"大剧情{idx}第2段" + ("い" * 1200))
                d = DocumentIR(
                    doc_id=doc_id,
                    doc_kind="script",
                    rel_txt_path=f"scripts/{doc_id}.txt",
                    source_file=f"Data/{doc_id}.rvdata2",
                    encoding="utf-8",
                    token_profile="rpgmaker",
                    units=[u1, u2],
                )
                docs.append(d)
                for c_idx, u in enumerate([u1, u2], start=1):
                    tasks.append(
                        ChunkTask(
                            chunk_key=make_chunk_key(doc_id, c_idx),
                            doc=d,
                            chunk_index=c_idx,
                            chunk_total=2,
                            units=[u],
                            char_count=len(u.source),
                            target_encoding="utf-8",
                            is_tiny_doc=False,
                            pool="large",
                        )
                    )

            tiny_u = TextUnit(uid="0001", source="小さな部屋の会話。")
            tiny_doc = DocumentIR(
                doc_id="script_Tiny01",
                doc_kind="script",
                rel_txt_path="scripts/script_Tiny01.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpgmaker",
                units=[tiny_u],
            )
            docs.append(tiny_doc)
            tasks.append(
                ChunkTask(
                    chunk_key=make_chunk_key("script_Tiny01", 1),
                    doc=tiny_doc,
                    chunk_index=1,
                    chunk_total=1,
                    units=[tiny_u],
                    char_count=len(tiny_u.source),
                    target_encoding="utf-8",
                    is_tiny_doc=True,
                    map_region="宿屋",
                    pool="small",
                )
            )

            ws = _init_minimal_workspace(root / "ws", docs)
            progress_logs: List[str] = []
            log_lock = threading.Lock()

            def _chat(messages: List[Dict[str, str]]) -> str:
                # Slow down large chunks slightly so the small lane finishes tiny quickly and steals a large epoch
                if "大剧情" in messages[-1]["content"]:
                    time.sleep(0.05)
                else:
                    time.sleep(0.005)
                return _echo_translate_prompt(messages, prefix="译:")

            def _on_prog(_ph: str, dt: str) -> None:
                with log_lock:
                    progress_logs.append(dt)

            executor = FlywheelExecutor(
                ws,
                primary_chat_fn=_chat,
                concurrency=2,
                enable_dual_pool=True,
                enable_story_summary=False,
                progress_cb=_on_prog,
            )
            fw_res = executor.run(tasks)
            self.assertEqual(fw_res.completed_chunks, 9)
            self.assertEqual(len(fw_res.abnormal_chunks), 0)

            cp = FlywheelCheckpoint.load(ws)
            chunks_map = cp.data["chunks"]

            # Every large doc's 2 chunks belong to the same epoch and MUST be executed by the exact same lane_id
            large_lanes_used = set()
            for idx in range(1, 5):
                c1 = chunks_map[make_chunk_key(f"script_Large{idx:02d}", 1)]
                c2 = chunks_map[make_chunk_key(f"script_Large{idx:02d}", 2)]
                self.assertEqual(c1["pool"], "large")
                self.assertEqual(c2["pool"], "large")
                self.assertEqual(c1["epoch_id"], c2["epoch_id"])
                self.assertEqual(c1["lane_id"], c2["lane_id"])
                large_lanes_used.add(c1["lane_id"])

            self.assertEqual(chunks_map[make_chunk_key("script_Tiny01", 1)]["pool"], "small")
            # Lane 3 is the small-pool lane; verify it stole at least one large epoch
            self.assertIn(3, large_lanes_used, f"Expected small lane 3 to steal a large epoch, used={large_lanes_used}")
            self.assertTrue(any("小池支援大池" in s for s in progress_logs), f"No steal log found in {progress_logs}")

    def test_04_mcp_flywheel_matrix_dual_pool_response(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            u_large = TextUnit(uid="0001", source="長文ストーリー" + ("あ" * 1200))
            u_small = TextUnit(uid="0001", source="短い小部屋。")
            d_large = DocumentIR(
                doc_id="script_Main01",
                doc_kind="script",
                rel_txt_path="scripts/script_Main01.txt",
                source_file="Data/Map010.rvdata2",
                encoding="utf-8",
                token_profile="rpgmaker",
                units=[u_large],
            )
            d_small = DocumentIR(
                doc_id="script_Map002",
                doc_kind="script",
                rel_txt_path="scripts/script_Map002.txt",
                source_file="Data/Map002.rvdata2",
                encoding="utf-8",
                token_profile="rpgmaker",
                units=[u_small],
            )
            ws = _init_minimal_workspace(root / "ws", [d_large, d_small])
            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=make_chunk_key("script_Main01", 1),
                        doc=d_large,
                        chunk_index=1,
                        chunk_total=1,
                        units=[u_large],
                        char_count=len(u_large.source),
                        target_encoding="utf-8",
                        is_tiny_doc=False,
                        pool="large",
                    ),
                    ChunkTask(
                        chunk_key=make_chunk_key("script_Map002", 1),
                        doc=d_small,
                        chunk_index=1,
                        chunk_total=1,
                        units=[u_small],
                        char_count=len(u_small.source),
                        target_encoding="utf-8",
                        is_tiny_doc=True,
                        pool="small",
                    ),
                ]
            )
            cp.mark_done(make_chunk_key("script_Map002", 1), {"0001": "短小房间。"}, lane_id=3, epoch_id=2)

            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            resp = srv.tool_app_flywheel_matrix({"action": "get_matrix", "workspace": str(ws.root), "show_all": True})
            sc = resp["structuredContent"]
            self.assertTrue(sc["ok"])
            sm = sc["script_matrix"]
            self.assertEqual(sm["large_counts"]["total"], 1)
            self.assertEqual(sm["large_counts"]["pending"], 1)
            self.assertEqual(sm["small_counts"]["total"], 1)
            self.assertEqual(sm["small_counts"]["done"], 1)
            self.assertEqual(sm["large_chunks"][0]["pool"], "large")
            self.assertEqual(sm["small_chunks"][0]["pool"], "small")

    def test_05_katakana_compound_stem_and_colon_prefix_absorption(self) -> None:
        pairs = [
            ("マスター", "主人"),
            ("ミノタウロス", "弥诺陶洛斯"),
            ("グリュプス", "格里普斯"),
            ("ファントム", "幽灵"),
        ]
        # 1) Short 4-char katakana 'マスター' must NOT fire inside 'ギルドマスター'
        hits_gm = match_terms_with_chain("ギルドマスターに報告した。", pairs, None)
        self.assertEqual([h["source"] for h in hits_gm], [])

        # 2) Long >=5-char katakana stems MUST fire inside compound katakana names
        haystack = "ミノタウロスパワーとヴェノムグリュプスとファントムメイジ"
        hits_cmp = match_terms_with_chain(haystack, pairs, None)
        srcs = {h["source"] for h in hits_cmp}
        self.assertIn("ミノタウロス", srcs)
        self.assertIn("グリュプス", srcs)
        self.assertIn("ファントム", srcs)

        # 3) Colon-prefixed skill names also fold bare suffix into glossary_pairs
        u1 = TextUnit(uid="0001", source="特能：チェインスペル", field_name="name")
        u2 = TextUnit(uid="0002", source="特能：危険察知", field_name="name")
        absorbed = _absorb_chunk_into_glossary_pairs(
            [u1, u2],
            {"0001": "特能：连锁魔法", "0002": "特能：危险感知"},
            [],
        )
        ab_map = dict(absorbed)
        self.assertEqual(ab_map.get("特能：チェインスペル"), "特能：连锁魔法")
        self.assertEqual(ab_map.get("チェインスペル"), "连锁魔法")
        self.assertEqual(ab_map.get("危険察知"), "危险感知")

    def test_06_reset_database_restores_lead_guide_raw_terms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_actors = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpgmaker",
                units=[
                    TextUnit(uid="0001", source="トルテ", field_name="name", context="Actors#0001"),
                    TextUnit(uid="0002", source="ファノ", field_name="name", context="Actors#0002"),
                ],
            )
            ws = _init_minimal_workspace(root / "ws", [doc_actors])
            raw_archive = ws.extracted_dir / "lead_guide_raw.md"
            raw_archive.write_text(
                "## 二、主要角色性格与口吻把控\n\n"
                "### トルテ（托尔蒂 / 奴隷の姫騎士）\n端庄傲娇。\n\n"
                "### ファノ（法侬 / 奴隷の巫女）\n温和天然。\n",
                encoding="utf-8",
            )
            res = reset_workspace_translation(ws, "database")
            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["guide_terms_restored"], 2)
            entries = {e["source"]: e["target"] for e in load_workspace_glossary(ws)}
            self.assertEqual(entries.get("トルテ"), "托尔蒂")
            self.assertEqual(entries.get("ファノ"), "法侬")

    def test_07_concurrent_proofread_checkpoint_and_matrix_badges(self) -> None:
        from pipeline.runner import run_proofread, _write_document_units

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            u_db = TextUnit(uid="0001", source="トルテ", field_name="name", context="Actors#0001")
            d_db = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[u_db],
            )
            u_s1 = TextUnit(uid="0001", source="「ちょっと！覗かないでよ！」", speaker="トルテ")
            d_s1 = DocumentIR(
                doc_id="script_Map001",
                doc_kind="script",
                rel_txt_path="scripts/Map001.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[u_s1],
            )
            u_s2 = TextUnit(uid="0001", source="「ありがとう。」", speaker="ファノ")
            d_s2 = DocumentIR(
                doc_id="script_Map002",
                doc_kind="script",
                rel_txt_path="scripts/Map002.txt",
                source_file="Data/Map002.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[u_s2],
            )
            ws = _init_minimal_workspace(root / "ws", [d_db, d_s1, d_s2])
            _write_document_units(ws, d_db, {"0001": "托尔蒂"})
            _write_document_units(ws, d_s1, {"0001": "「等等！不要偷看！」"})
            _write_document_units(ws, d_s2, {"0001": "「谢谢。」"})

            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=make_chunk_key("db_Actors", 1),
                        doc=d_db,
                        chunk_index=1,
                        chunk_total=1,
                        units=[u_db],
                        char_count=3,
                        target_encoding="utf-8",
                        pool="database",
                    ),
                    ChunkTask(
                        chunk_key=make_chunk_key("script_Map001", 1),
                        doc=d_s1,
                        chunk_index=1,
                        chunk_total=1,
                        units=[u_s1],
                        char_count=12,
                        target_encoding="utf-8",
                        pool="large",
                    ),
                    ChunkTask(
                        chunk_key=make_chunk_key("script_Map002", 1),
                        doc=d_s2,
                        chunk_index=1,
                        chunk_total=1,
                        units=[u_s2],
                        char_count=7,
                        target_encoding="utf-8",
                        pool="small",
                    ),
                ]
            )
            cp.mark_done(make_chunk_key("db_Actors", 1), {"0001": "托尔蒂"}, lane_id=1, epoch_id=1)
            cp.mark_done(make_chunk_key("script_Map001", 1), {"0001": "「等等！不要偷看！」"}, lane_id=1, epoch_id=1)
            cp.mark_done(make_chunk_key("script_Map002", 1), {"0001": "「谢谢。」"}, lane_id=2, epoch_id=1)

            seen_main_calls = []

            def fake_main(sys_p: str, user_p: str) -> str:
                seen_main_calls.append(user_p)
                if "不要偷看" in user_p:
                    return '[{"uid": "0001", "issue": "翻译腔", "suggested": "「喂！别偷看啦！」"}]'
                return "[]"

            def fake_lead(sys_p: str, user_p: str) -> str:
                return '[{"uid": "0001", "decision": "accept", "final_text": "「喂！别偷看啦！」", "reason": "更自然"}]'

            rep = run_proofread(
                ws,
                main_translator_fn=fake_main,
                lead_translator_fn=fake_lead,
                concurrency=4,
            )
            self.assertTrue(rep["ok"])
            # Database doc skipped by default when script docs exist
            self.assertEqual(len(seen_main_calls), 2)
            self.assertEqual(rep["total_flagged"], 1)
            self.assertEqual(rep["total_applied"], 1)

            # Verify MCP matrix & chunk modal expose proofread status + diff changes
            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            mx = srv.tool_app_flywheel_matrix({"action": "get_matrix", "workspace": str(ws.root), "show_all": True})["structuredContent"]
            self.assertEqual(mx["script_matrix"]["large_counts"]["pr_fixed"], 1)
            self.assertEqual(mx["script_matrix"]["small_counts"]["pr_passed"], 1)
            self.assertEqual(mx["db_matrix"]["counts"]["pr_passed"], 0)
            self.assertEqual(mx["script_matrix"]["large_chunks"][0]["proofread_status"], "fixed")
            self.assertEqual(mx["script_matrix"]["large_chunks"][0]["proofread_fixes"], 1)
            self.assertEqual(mx["script_matrix"]["small_chunks"][0]["proofread_status"], "passed")

            ch_info = srv.tool_app_flywheel_matrix(
                {"action": "get_chunk", "workspace": str(ws.root), "chunk_key": make_chunk_key("script_Map001", 1)}
            )["structuredContent"]
            self.assertEqual(ch_info["chunk"]["proofread_status"], "fixed")
            self.assertEqual(len(ch_info["chunk"]["proofread_changes"]), 1)
            self.assertEqual(ch_info["pairs"][0]["target"], "「喂！别偷看啦！」")

            # Resume run skips both already-proofread chunks (0 new API calls)
            seen_main_calls.clear()
            rep2 = run_proofread(
                ws,
                main_translator_fn=fake_main,
                lead_translator_fn=fake_lead,
                concurrency=4,
                resume=True,
            )
            self.assertEqual(len(seen_main_calls), 0)
            self.assertEqual(rep2["skipped_resumed_chunks"], 2)

    def test_08_proofread_small_batch_static_sys_and_flagged_resume(self) -> None:
        """Small-pool chunks batch into 1 Main call with static System Prompt, and flagged chunks resume without re-running Main."""
        from pipeline.runner import run_proofread, _write_document_units
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docs = []
            tr_by_idx = {}
            for idx, (src, tr) in enumerate(
                [
                    ("こんにちは。", "你好。"),
                    ("ちょっと！見て！", "等等！快看！"),
                    ("ありがとう。", "谢谢。"),
                ],
                start=1,
            ):
                d = DocumentIR(
                    doc_id=f"script_Map00{idx}",
                    doc_kind="script",
                    rel_txt_path=f"scripts/Map00{idx}.txt",
                    source_file=f"Data/Map00{idx}.rvdata2",
                    encoding="utf-8",
                    token_profile="rpg",
                    units=[TextUnit(uid="0001", source=src, speaker="トルテ")],
                )
                docs.append(d)
                tr_by_idx[d.doc_id] = tr

            ws = _init_minimal_workspace(root / "ws", docs)
            for d in docs:
                _write_document_units(ws, d, {"0001": tr_by_idx[d.doc_id]})

            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=make_chunk_key(d.doc_id, 1),
                        doc=d,
                        chunk_index=1,
                        chunk_total=1,
                        units=list(d.units),
                        char_count=len(d.units[0].source),
                        target_encoding="utf-8",
                        pool="small",
                    )
                    for d in docs
                ]
            )
            for d in docs:
                cp.mark_done(make_chunk_key(d.doc_id, 1), {"0001": "已译"}, lane_id=1, epoch_id=1)

            main_sys_list = []
            main_user_list = []
            pause_ev = threading.Event()

            def fake_main_pause(sys_p: str, user_p: str) -> str:
                main_sys_list.append(sys_p)
                main_user_list.append(user_p)
                # Trigger pause right after batch finishes Stage 1 so Stage 2 doesn't run yet
                pause_ev.set()
                return '[{"uid": "D2:0001", "issue": "翻译腔", "suggested": "喂！快看！"}]'

            def fake_lead(sys_p: str, user_p: str) -> str:
                return '[{"uid": "0001", "decision": "accept", "final_text": "喂！快看！", "reason": "自然"}]'

            rep1 = run_proofread(
                ws,
                main_translator_fn=fake_main_pause,
                lead_translator_fn=fake_lead,
                concurrency=4,
                pause_event=pause_ev,
            )
            self.assertTrue(rep1["paused"])
            # 3 small-pool maps packed into 1 single Main-model API call!
            self.assertEqual(len(main_user_list), 1)
            self.assertIn("[#D1:0001]", main_user_list[0])
            self.assertIn("[#D2:0001]", main_user_list[0])
            self.assertIn("[#D3:0001]", main_user_list[0])
            self.assertNotIn("=>", main_sys_list[0])

            # Disk checkpoint preserved flagged status + proofread_flags on Map002, passed on Map001/Map003
            cp_after_pause = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp_after_pause.get_proofread_status(make_chunk_key("script_Map001", 1)), "passed")
            self.assertEqual(cp_after_pause.get_proofread_status(make_chunk_key("script_Map002", 1)), "flagged")
            self.assertEqual(len(cp_after_pause.get_proofread_flags(make_chunk_key("script_Map002", 1))), 1)
            self.assertEqual(cp_after_pause.get_proofread_status(make_chunk_key("script_Map003", 1)), "passed")

            # Resume run: 0 Main-model calls, straight to Lead review -> Map002 becomes fixed!
            main_calls_resume = []

            def fake_main_should_not_run(sys_p: str, user_p: str) -> str:
                main_calls_resume.append(user_p)
                return "[]"

            rep2 = run_proofread(
                ws,
                main_translator_fn=fake_main_should_not_run,
                lead_translator_fn=fake_lead,
                concurrency=4,
                resume=True,
            )
            self.assertFalse(rep2["paused"])
            self.assertEqual(len(main_calls_resume), 0)
            self.assertEqual(rep2["total_applied"], 1)
            cp_final = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp_final.get_proofread_status(make_chunk_key("script_Map002", 1)), "fixed")
            self.assertEqual(cp_final.get_proofread_flags(make_chunk_key("script_Map002", 1)), [])

    def test_09_proofread_guardrails_json_escapes_and_revert(self) -> None:
        """Verify JSON RPG escape repair, proofread writeback guardrails, lean proofread guide, and lossless proofread revert."""
        from pipeline.runner import (
            _extract_json_payload,
            _validate_and_normalize_proofread_revision,
            _write_document_units,
            reset_workspace_translation,
            run_proofread,
        )
        from pipeline.store import build_proofread_style_guide

        # 1) JSON escape repair preserves \t[79] & \>【Name】 instead of tab/dropped backslash
        raw_json = (
            '[{"uid": "0001", "decision": "accept", '
            '"final_text": "\\>【托尔蒂】\\n「打开了\\t[79]！\\!", "reason": "修正"}]'
        )
        parsed = _extract_json_payload(raw_json)
        self.assertIsInstance(parsed, list)
        self.assertEqual(parsed[0]["final_text"], "\\>【托尔蒂】\n「打开了\\t[79]！\\!")
        self.assertNotIn("\t", parsed[0]["final_text"])

        # 2) Guardrail normalizations & hard rejections
        doc = DocumentIR(
            doc_id="script_Test",
            doc_kind="script",
            rel_txt_path="scripts/Test.txt",
            source_file="Data/Map001.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            units=[],
        )
        u_spk = TextUnit(uid="0001", source="\\>【トルテ】\n「こんにちは。")
        # Bare `>【` header is normalized to `\>【` instead of duplicated!
        ok, norm, err = _validate_and_normalize_proofread_revision(
            u_spk, doc, "\\>【托尔蒂】\n「你好。", ">【托尔蒂】\n「你好啊。」", reason="润色"
        )
        self.assertTrue(ok, err)
        # Also auto-strips unsolicited closing `」` on VX Ace half-open dialogue
        self.assertEqual(norm, "\\>【托尔蒂】\n「你好啊。")

        # Leaked [choice_1] prefix is stripped cleanly
        u_ch = TextUnit(uid="0002", source="強行する。", field_name="choice_1")
        ok, norm, err = _validate_and_normalize_proofread_revision(
            u_ch, doc, "强行做。", "[choice_1]强行推进。", reason="修正"
        )
        self.assertTrue(ok, err)
        self.assertEqual(norm, "强行推进。")

        # Leading blank line + multi-fullwidth indent (centered black-screen caption) is preserved verbatim
        u_center = TextUnit(uid="0006", source="\n　　　　　帝国本土から出航")
        ok, norm, err = _validate_and_normalize_proofread_revision(
            u_center, doc, "\n　　　　　从帝国本土出航", "从帝国本土出港", reason="修正"
        )
        self.assertTrue(ok, err)
        self.assertEqual(norm, "\n　　　　　从帝国本土出港")

        # Hard reject: no-op identical & no-op reason
        ok, _, err = _validate_and_normalize_proofread_revision(
            u_ch, doc, "强行做。", "强行做。", reason="修正"
        )
        self.assertFalse(ok)
        self.assertEqual(err, "noop_identical")

        ok, _, err = _validate_and_normalize_proofread_revision(
            u_ch, doc, "强行做。", "强行做！", reason="现译准确，无需修改"
        )
        self.assertFalse(ok)
        self.assertEqual(err, "noop_reason")

        # Hard reject: line count drop & merged speaker newline
        u_multi = TextUnit(uid="0003", source="\\>【ファノ】\n「行1。\n　行2。")
        ok, _, err = _validate_and_normalize_proofread_revision(
            u_multi, doc, "\\>【法侬】\n「第一行。\n　第二行。", "\\>【法侬】\n「只剩一行。", reason="改"
        )
        self.assertFalse(ok)
        self.assertEqual(err, "line_count_drop")

        ok, _, err = _validate_and_normalize_proofread_revision(
            u_spk, doc, "\\>【托尔蒂】\n「你好。", "\\>【托尔蒂】「你好啊。", reason="改"
        )
        self.assertFalse(ok)

        # Hard reject: deleted if(s[556]) or corrupted \t[79]
        u_if = TextUnit(uid="0004", source="転職する。if(s[556])")
        ok, _, err = _validate_and_normalize_proofread_revision(
            u_if, doc, "转职。if(s[556])", "变更职业。", reason="去控制符"
        )
        self.assertFalse(ok)
        self.assertEqual(err, "critical_token_mismatch")

        u_tab = TextUnit(uid="0005", source="　\\t[79]が開いた！")
        ok, _, err = _validate_and_normalize_proofread_revision(
            u_tab, doc, "　\\t[79]打开了！", "　打开了\t[79]！", reason="语序"
        )
        self.assertFalse(ok)
        self.assertEqual(err, "literal_tab_corrupt")

        # 3) build_proofread_style_guide strips [全局规范] and keeps [作品规范]
        composed = (
            "## [全局规范] 规则2\n4. 轻喘优先哈啊\n5. 胸部改胸\n\n---\n\n"
            "## [作品规范] 迷宫物语\n## 二、主要角色性格与口吻把控\n### トルテ（托尔蒂）\n傲娇。"
        )
        pr_guide = build_proofread_style_guide(composed)
        self.assertNotIn("轻喘优先哈啊", pr_guide)
        self.assertIn("托尔蒂", pr_guide)

        # 4) reset_workspace_translation(scope="proofread") reverts edits back to `before`
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = DocumentIR(
                doc_id="script_Map001",
                doc_kind="script",
                rel_txt_path="scripts/Map001.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source="\\>【トルテ】\n「おしおきよ！")],
            )
            ws = _init_minimal_workspace(root / "ws", [d])
            orig_tr = "\\>【托尔蒂】\n「保密哦！"
            _write_document_units(ws, d, {"0001": orig_tr})
            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=make_chunk_key("script_Map001", 1),
                        doc=d,
                        chunk_index=1,
                        chunk_total=1,
                        units=list(d.units),
                        char_count=12,
                        target_encoding="utf-8",
                        pool="large",
                    )
                ]
            )
            cp.mark_done(make_chunk_key("script_Map001", 1), {"0001": orig_tr}, lane_id=1, epoch_id=1)

            rep = run_proofread(
                ws,
                main_translator_fn=lambda s, u: '[{"uid": "0001", "issue": "错译", "suggested": ">【托尔蒂】\\n「要惩罚你哦！"}]',
                lead_translator_fn=lambda s, u: '[{"uid": "0001", "decision": "accept", "final_text": ">【托尔蒂】\\n「要惩罚你哦！", "reason": "修正错译"}]',
                concurrency=1,
            )
            self.assertEqual(rep["total_applied"], 1)
            after_disk = ws.translated_path(d).read_text(encoding="utf-8")
            self.assertIn("要惩罚你哦！", after_disk)
            self.assertNotIn("\n>【托尔蒂】", after_disk)

            res_rst = reset_workspace_translation(ws, "proofread")
            self.assertEqual(res_rst["reverted_edits"], 1)
            reverted_disk = ws.translated_path(d).read_text(encoding="utf-8")
            self.assertIn("保密哦！", reverted_disk)
            self.assertNotIn("要惩罚你哦！", reverted_disk)

    def test_10_five_stage_model_routing_and_prefs(self) -> None:
        """Verify 5-stage independent model routing in run_mode_b & stage_models persistence in MCP prefs."""
        from pipeline.runner import run_mode_b

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d_db = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source="トルテ", field_name="name")],
            )
            d_sc = DocumentIR(
                doc_id="script_Map001",
                doc_kind="script",
                rel_txt_path="scripts/Map001.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source="こんにちは。", speaker="トルテ")],
            )
            ws = _init_minimal_workspace(root / "ws", [d_db, d_sc])

            calls = {"db": 0, "pilot": 0, "main": 0, "critique": 0, "review": 0}

            def fn_db(sys_p: str, user_p: str) -> str:
                calls["db"] += 1
                return "[#0001] [name]托尔蒂"

            def fn_pilot(sys_p: str, user_p: str) -> str:
                calls["pilot"] += 1
                return "[#0001] 【トルテ】你好。"

            def fn_main(sys_p: str, user_p: str) -> str:
                calls["main"] += 1
                return "[#0001] 【トルテ】你好。"

            def fn_critique(sys_p: str, user_p: str) -> str:
                calls["critique"] += 1
                return '[{"uid": "0001", "issue": "语气", "suggested": "你好呀。"}]'

            def fn_review(sys_p: str, user_p: str) -> str:
                calls["review"] += 1
                return '[{"uid": "0001", "decision": "accept", "final_text": "你好呀。", "reason": "更自然"}]'

            res = run_mode_b(
                ws,
                translator_fn=fn_main,
                lead_translator_fn=fn_pilot,
                db_translator_fn=fn_db,
                pilot_translator_fn=fn_pilot,
                critique_translator_fn=fn_critique,
                review_translator_fn=fn_review,
                direct_through=True,
                enable_proofread=True,
                auto_inject=False,
                concurrency=1,
            )
            self.assertTrue(res.ok, res.message)
            self.assertGreaterEqual(calls["db"], 1)
            self.assertGreaterEqual(calls["pilot"], 1)
            self.assertGreaterEqual(calls["main"], 1)
            self.assertEqual(calls["critique"], 1)
            self.assertEqual(calls["review"], 1)

            # Verify MCP stage_models persistence
            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            sm = {
                "lead_api_id": "p_pro",
                "db_api_id": "p_flash_low",
                "pilot_api_id": "p_pro",
                "main_api_id": "p_flash_low",
                "critique_api_id": "p_kimi",
                "review_api_id": "p_flash_med",
            }
            r = srv.tool_app_style_guides({"action": "save_ui_prefs", "workspace": str(ws.root), "stage_models": sm})["structuredContent"]
            self.assertEqual(r["ui_prefs"]["stage_models"]["critique_api_id"], "p_kimi")
            self.assertEqual(r["ui_prefs"]["stage_models"]["review_api_id"], "p_flash_med")
            self.assertEqual(r["ui_prefs"]["stage_models"]["db_api_id"], "p_flash_low")

    def test_11_rgss3_extended_notes_vars_and_scripts_roundtrip(self) -> None:
        """Verify RGSS3 extraction & roundtrip injection for <図鑑特徴:...>, code=122 vars, and code=355/655 scripts."""
        from adapters.rpg.rpgmaker_rgss import RpgMakerRgss3Adapter, append_rgss3_extended_docs
        from adapters.rpg.ruby_marshal import RubyObject, RubyString, RubySymbol, dumps, loads

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            data_dir = game_dir / "Data"
            data_dir.mkdir(parents=True)

            # Build mock Items.rvdata2 with <分類> + <図鑑特徴:...>
            item1 = RubyObject(cls=RubySymbol("RPG::Item"))
            item1.set("@id", 1)
            item1.set("@name", RubyString.from_utf8("【ファノの日記】"))
            item1.set("@description", RubyString.from_utf8("ファノの秘密の日記。"))
            item1.set(
                "@note",
                RubyString.from_utf8(
                    "<分類:通常アイテム>\r\n<図鑑特徴:ファノがつけている日記。>\r\n<図鑑特徴:通常は読むことができない。>"
                ),
            )
            (data_dir / "Items.rvdata2").write_bytes(dumps([None, item1]))

            # Build mock CommonEvents.rvdata2 with code=122 (valid + interpolation skip) & code=355/655 (var, notebook, engine key skip)
            def _cmd(code: int, params: list) -> RubyObject:
                c = RubyObject(cls=RubySymbol("RPG::EventCommand"))
                c.set("@code", code)
                c.set("@indent", 0)
                c.set("@parameters", params)
                return c

            ev1 = RubyObject(cls=RubySymbol("RPG::CommonEvent"))
            ev1.set("@id", 864)
            ev1.set("@name", RubyString.from_utf8("調教テスト"))
            ev1.set(
                "@list",
                [
                    _cmd(122, [1270, 1270, 0, 4, RubyString.from_utf8('"ここでは調教ができない。"')]),
                    _cmd(122, [299, 299, 0, 4, RubyString.from_utf8('"#{$game_variables[299]}"+"sb"')]),
                    _cmd(355, [RubyString.from_utf8('$game_variables[v1-8]="Ｈに慣れない"')]),
                    _cmd(355, [RubyString.from_utf8('$game_message.item_choice_category = "釣り1"')]),
                    _cmd(355, [RubyString.from_utf8('com = "迷宮への船旅"')]),
                    _cmd(655, [RubyString.from_utf8('text = "')]),
                    _cmd(655, [RubyString.from_utf8('　船倉でテイニィと出会った。\\|')]),
                    _cmd(655, [RubyString.from_utf8('探索を始める。"')]),
                    _cmd(655, [RubyString.from_utf8('$game_system.add_notebook_text(com, text)')]),
                    _cmd(0, []),
                ],
            )
            (data_dir / "CommonEvents.rvdata2").write_bytes(dumps([None, ev1]))

            ws = GameWorkspace(root / "ws")
            adapter = RpgMakerRgss3Adapter()
            docs = adapter.extract(game_dir, ws)
            doc_by_id = {d.doc_id: d for d in docs}

            self.assertIn("db_Items", doc_by_id)
            self.assertIn("script_CommonEvents_Vars", doc_by_id)
            self.assertIn("script_CommonEvents_Scripts", doc_by_id)

            # Verify code=122 extracted ONLY the pure JP string, NOT the `#{$game_variables}` interpolation
            var_doc = doc_by_id["script_CommonEvents_Vars"]
            self.assertEqual(len(var_doc.units), 1)
            self.assertEqual(var_doc.units[0].source, "ここでは調教ができない。")

            # Verify code=355/655 extracted H-title + quest_title + quest_text, NOT `item_choice_category = "釣り1"`
            scr_doc = doc_by_id["script_CommonEvents_Scripts"]
            sources = [u.source for u in scr_doc.units]
            self.assertEqual(len(sources), 3)
            self.assertIn("Ｈに慣れない", sources)
            self.assertIn("迷宮への船旅", sources)
            self.assertFalse(any("釣り1" in s for s in sources))

            # Inject translated values and verify deserialized rvdata2 AST!
            translated_docs = {
                "db_Items": {
                    "0001": "【法侬的日记】",
                    "0002": "法侬的秘密日记。",
                    "0003": "法侬正在写的日记。平时无法阅读。",
                },
                "script_CommonEvents_Vars": {
                    "0001": "这里无法进行调教。",
                },
                "script_CommonEvents_Scripts": {
                    "0001": "还不习惯H",
                    "0002": "前往迷宫的船旅",
                    "0003": "　在船舱偶遇了缇妮。\\|\n开始探索。",
                },
            }
            out_files = adapter.inject(ws, translated_docs)
            self.assertGreaterEqual(len(out_files), 2)

            items_out = loads((ws.patch_output_dir / "Data" / "Items.rvdata2").read_bytes())
            note_out = items_out[1].get("@note").text()
            self.assertIn("<分類:通常アイテム>", note_out)
            self.assertIn("<図鑑特徴:法侬正在写的日记。平时无法阅读。>", note_out)

            ce_out = loads((ws.patch_output_dir / "Data" / "CommonEvents.rvdata2").read_bytes())
            cmds_out = ce_out[1].get("@list")
            self.assertEqual(cmds_out[0].get("@parameters")[4].text(), '"这里无法进行调教。"')
            self.assertEqual(cmds_out[1].get("@parameters")[4].text(), '"#{$game_variables[299]}"+"sb"')
            self.assertEqual(cmds_out[2].get("@parameters")[0].text(), '$game_variables[v1-8]="还不习惯H"')
            self.assertEqual(cmds_out[3].get("@parameters")[0].text(), '$game_message.item_choice_category = "釣り1"')
            self.assertEqual(cmds_out[4].get("@parameters")[0].text(), 'com = "前往迷宮的船旅"'.replace("宮", "宫"))
            joined_nb = "\n".join(c.get("@parameters")[0].text() for c in cmds_out[4:9])
            self.assertIn("在船舱偶遇了缇妮。\\|", joined_nb)
            self.assertIn("开始探索。", joined_nb)

            # Also verify append_rgss3_extended_docs is idempotent (adds 0 when already present)
            res_dup = append_rgss3_extended_docs(ws)
            self.assertEqual(res_dup["total_added_units"], 0)


if __name__ == "__main__":
    unittest.main()
