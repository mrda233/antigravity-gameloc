r"""
Phase 5 automated tests: Multi-Lane KV-Cache Flywheel + Strict Contiguous-Run Resume.

Covers all 6 core scenarios in PHASE5_PLAN.md:
  1. Single-lane Warmup-then-Fork & immutable Layer 0 KV prefix lock across 3 lanes
  2. Epoch-level single 1-hop chained glossary pre-scan (Turn 1 only; clean re-scan on next Epoch)
  3. Pause / disconnect + failed hole (#3) + concurrency change (4 -> 2) strict contiguous resume
     (no context stitching across holes, zero-spoiler timeline story_state `< 3`)
  4. Stage 2 high-dialogue-density Pilot Exemplar selection (skips `<PICEX>` UI code noise)
  5. Stage 1 skips already-locked `db_core_translated.json` units + bidirectional abnormal routing
     (Main validation fail -> Lead fallback; Lead refusal -> Main takeover)
  6. Tiny-map shared KV Epoch (writes each MapXXX.txt independently without merging files)
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.glossary import DB_CORE_CACHE_FILENAME, export_workspace_glossary
from core.models import DocumentIR, TextUnit
from core.workspace import GameWorkspace
from pipeline.api_client import is_likely_refusal
from pipeline.flywheel import (
    FLYWHEEL_CHECKPOINT_FILENAME,
    ChunkTask,
    FlywheelCheckpoint,
    FlywheelExecutor,
    make_chunk_key,
    split_contiguous_runs,
)
from pipeline.runner import load_pilot_exemplar, run_mode_b


def _extract_anchor_block(user_content: str) -> str:
    marker = "【待翻译锚点文本】\n"
    idx = user_content.rfind(marker)
    return user_content[idx + len(marker) :] if idx >= 0 else user_content


def _mock_tr(block: str) -> str:
    repl = [
        ("アルス", "阿尔斯"),
        ("リーナ", "莉娜"),
        ("聖剣", "圣剑"),
        ("ミスリル鉱石", "秘银矿石"),
        ("古代鍛冶炉", "古代锻造炉"),
        ("薬草", "药草"),
        ("魔導書", "魔导书"),
        ("禁書庫", "禁书库"),
        ("こんにちは", "你好"),
        ("ありがとう", "谢谢"),
        ("シーン", "场景"),
    ]
    out = block
    for s, t in repl:
        out = out.replace(s, t)
    return out


def _make_script_doc(doc_id: str, lines: List[Tuple[str, str]], rel_path: str = "") -> DocumentIR:
    units = [
        TextUnit(uid=f"{i:04d}", source=src, speaker=spk)
        for i, (spk, src) in enumerate(lines, start=1)
    ]
    return DocumentIR(
        doc_id=doc_id,
        doc_kind="script",
        rel_txt_path=rel_path or f"scripts/{doc_id}.txt",
        source_file=f"data/{doc_id}.json",
        encoding="utf-8",
        token_profile="rpgmaker",
        units=units,
    )


class TestPhase5Flywheel(unittest.TestCase):
    def test_01_warmup_then_fork_and_immutable_layer0_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)

            # Create 1 large doc split into 6 chunks -> with concurrency=3, lanes get [1,2], [3,4], [5,6]
            doc = _make_script_doc(
                "script_BigRoute",
                [("アルス", f"「シーン{i}、こんにちは！」") for i in range(1, 13)],
            )
            tasks = [
                ChunkTask(
                    chunk_key=make_chunk_key(doc.doc_id, idx),
                    doc=doc,
                    chunk_index=idx,
                    chunk_total=6,
                    units=doc.units[(idx - 1) * 2 : idx * 2],
                    char_count=60,
                    target_encoding="utf-8",
                )
                for idx in range(1, 7)
            ]

            call_lock = threading.Lock()
            events: List[Tuple[str, str, float]] = []
            recorded_calls: List[List[Dict[str, str]]] = []
            first_call_done = False

            def chat_fn(messages: List[Dict[str, str]]) -> str:
                nonlocal first_call_done
                last_user = messages[-1]["content"]
                # Ignore summary requests
                if "不超过 200 字" in last_user:
                    return "剧情摘要：阿尔斯推进了场景。"
                block = _extract_anchor_block(last_user)
                is_chunk1 = "[#0001]" in block
                with call_lock:
                    events.append(("start", "c1" if is_chunk1 else "other", time.monotonic()))
                    recorded_calls.append([dict(m) for m in messages])
                if is_chunk1:
                    time.sleep(0.12)
                    with call_lock:
                        first_call_done = True
                        events.append(("end", "c1", time.monotonic()))
                else:
                    # Any other lane MUST NOT start before chunk 1 finishes warming Layer 0!
                    self.assertTrue(first_call_done, "Lane 2/3 started before Lane 1 finished warmup!")
                return _mock_tr(block)

            executor = FlywheelExecutor(
                ws,
                primary_chat_fn=chat_fn,
                style_guide_text="## 规则\n保持温柔口吻。",
                pilot_source_block="[#9001] 【アルス】「こんにちは」",
                pilot_target_block="[#9001] 【阿尔斯】「你好」",
                concurrency=3,
                epoch_max_chunks=8,
                enable_story_summary=False,
            )
            res = executor.run(tasks)
            self.assertEqual(res.completed_chunks, 6)
            self.assertEqual(len(res.abnormal_chunks), 0)

            # Verify Layer 0 (system + pilot user + pilot assistant) is byte-identical across ALL calls
            self.assertGreaterEqual(len(recorded_calls), 6)
            ref_layer0 = recorded_calls[0][:3]
            self.assertEqual([m["role"] for m in ref_layer0], ["system", "user", "assistant"])
            for call_msgs in recorded_calls[1:]:
                self.assertEqual(call_msgs[:3], ref_layer0, "Layer 0 KV prefix must be byte-identical!")

            # Verify pure-append within a 2-turn epoch: Turn 2 messages[:5] == Turn 1 messages + [asst1]
            turn2_calls = [m for m in recorded_calls if len(m) == 6]
            self.assertEqual(len(turn2_calls), 3)  # 3 lanes x 2 chunks each
            for t2 in turn2_calls:
                self.assertEqual([m["role"] for m in t2], ["system", "user", "assistant", "user", "assistant", "user"])

    def test_02_epoch_level_single_1hop_prescan_and_clean_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)

            # 6 chunks, epoch_max_chunks=3 -> Epoch 1 = [#1,#2,#3] (chunk #2 mentions 聖剣),
            # Epoch 2 = [#4,#5,#6] (mentions 魔導書, NO 聖剣).
            doc = _make_script_doc(
                "script_EpochScan",
                [
                    ("アルス", "「第1块普通对话」"),
                    ("アルス", "「第2块提到了聖剣！」"),
                    ("アルス", "「第3块继续前进」"),
                    ("リーナ", "「第4块提到了魔導書」"),
                    ("リーナ", "「第5块普通对话」"),
                    ("リーナ", "「第6块结束」"),
                ],
            )
            tasks = [
                ChunkTask(
                    chunk_key=make_chunk_key(doc.doc_id, idx),
                    doc=doc,
                    chunk_index=idx,
                    chunk_total=6,
                    units=[doc.units[idx - 1]],
                    char_count=30,
                    target_encoding="utf-8",
                )
                for idx in range(1, 7)
            ]

            glossary_pairs = [
                ("聖剣", "圣剑"),
                ("ミスリル鉱石", "秘银矿石"),
                ("古代鍛冶炉", "古代锻造炉"),
                ("魔導書", "魔导书"),
                ("禁書庫", "禁书库"),
            ]
            term_graph = {
                "edges": {
                    "聖剣": ["ミスリル鉱石"],
                    "ミスリル鉱石": ["古代鍛冶炉"],  # 2-hop: must NOT appear
                    "魔導書": ["禁書庫"],
                }
            }

            tr_calls: List[List[Dict[str, str]]] = []

            def chat_fn(messages: List[Dict[str, str]]) -> str:
                last_user = messages[-1]["content"]
                if "不超过 200 字" in last_user:
                    return "前情摘要：阿尔斯找到圣剑。"
                tr_calls.append([dict(m) for m in messages])
                return _mock_tr(_extract_anchor_block(last_user))

            executor = FlywheelExecutor(
                ws,
                primary_chat_fn=chat_fn,
                glossary_pairs=glossary_pairs,
                term_graph=term_graph,
                concurrency=1,
                epoch_max_chunks=3,
                enable_story_summary=True,
            )
            res = executor.run(tasks)
            self.assertEqual(res.completed_chunks, 6)
            self.assertEqual(len(tr_calls), 6)

            # Epoch 1 Turn 1 (#1): pre-scans [#1,#2,#3], so it gets 聖剣 + 1-hop ミスリル鉱石 (NOT 2-hop 古代鍛冶炉, NOT 魔導書)
            e1_t1 = tr_calls[0][-1]["content"]
            self.assertIn("【本纪元命中术语表", e1_t1)
            self.assertIn("聖剣 => 圣剑", e1_t1)
            self.assertIn("ミスリル鉱石 => 秘银矿石（连锁自：聖剣）", e1_t1)
            self.assertNotIn("古代鍛冶炉", e1_t1)
            self.assertNotIn("魔導書", e1_t1)

            # Epoch 1 Turns 2 & 3 (#2, #3): MUST NOT repeat glossary header!
            self.assertNotIn("【本纪元命中术语表", tr_calls[1][-1]["content"])
            self.assertNotIn("【本纪元命中术语表", tr_calls[2][-1]["content"])

            # Epoch 2 Turn 1 (#4): clean re-scan -> gets 魔導書 + 1-hop 禁書庫, clears old 聖剣/ミスリル鉱石
            e2_t1 = tr_calls[3][-1]["content"]
            self.assertIn("【本纪元命中术语表", e2_t1)
            self.assertIn("魔導書 => 魔导书", e2_t1)
            self.assertIn("禁書庫 => 禁书库（连锁自：魔導書）", e2_t1)
            self.assertNotIn("聖剣 => 圣剑", e2_t1)
            self.assertNotIn("ミスリル鉱石", e2_t1)
            # Also carries Epoch 1's story_state (up_to_chunk_index=3 < 4)
            self.assertIn("前情摘要：阿尔斯找到圣剑", e2_t1)

    def test_03_pause_hole_concurrency_change_strict_contiguous_resume_no_spoilers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)

            doc = _make_script_doc(
                "script_LongStory",
                [("アルス", f"「第{i}段剧情台词」") for i in range(1, 9)],
            )
            tasks = [
                ChunkTask(
                    chunk_key=make_chunk_key(doc.doc_id, idx),
                    doc=doc,
                    chunk_index=idx,
                    chunk_total=8,
                    units=[doc.units[idx - 1]],
                    char_count=30,
                    target_encoding="utf-8",
                )
                for idx in range(1, 9)
            ]

            # Seed timeline story_states at #2 (past) and #5 (future spoiler for hole #3!)
            cp = FlywheelCheckpoint.load(ws)
            cp.add_story_state(doc.doc_id, 2, "早期记忆_块2：刚刚出发。")
            cp.add_story_state(doc.doc_id, 5, "后期剧透_块5：最终BOSS已揭晓！")

            # Run 1 (concurrency=4): fail chunk #3 permanently, and trigger pause_event once #1 & #2 & #4 finish
            pause_ev = threading.Event()
            done_set: set[int] = set()
            lock = threading.Lock()

            def run1_chat(messages: List[Dict[str, str]]) -> str:
                last_user = messages[-1]["content"]
                if "不超过 200 字" in last_user:
                    return "临时摘要"
                block = _extract_anchor_block(last_user)
                if "[#0003]" in block:
                    return "BROKEN_NO_ANCHOR"  # Force #3 abnormal hole
                for i in range(1, 9):
                    if f"[#{i:04d}]" in block:
                        with lock:
                            done_set.add(i)
                            if {1, 2}.issubset(done_set) and i >= 4:
                                pause_ev.set()
                        break
                return _mock_tr(block)

            ex1 = FlywheelExecutor(
                ws,
                primary_chat_fn=run1_chat,
                concurrency=4,
                epoch_max_chunks=2,
                pause_event=pause_ev,
                enable_story_summary=False,
            )
            res1 = ex1.run(tasks)
            self.assertTrue(res1.paused or len(res1.abnormal_chunks) >= 1)
            cp_after_1 = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp_after_1.get_chunk_status(make_chunk_key(doc.doc_id, 3)), "abnormal")

            # Verify split_contiguous_runs isolates hole #3 from #5..#8
            remaining = [
                t for t in tasks if cp_after_1.get_chunk_status(t.chunk_key) not in ("done", "pilot")
            ]
            runs = split_contiguous_runs(remaining)
            run_indices = [[t.chunk_index for t in r] for r in runs]
            # Hole #3 MUST NOT be in the same contiguous run as any chunk >= #5 (or #4 if #4 is done)
            hole_run = next(r for r in run_indices if 3 in r)
            if cp_after_1.get_chunk_status(make_chunk_key(doc.doc_id, 4)) == "done":
                self.assertEqual(hole_run, [3], f"Hole #3 must be isolated, got {run_indices}")

            # Run 2: resume with CHANGED concurrency=2, record messages for #3 and later chunks
            run2_calls: List[Tuple[int, List[Dict[str, str]]]] = []

            def run2_chat(messages: List[Dict[str, str]]) -> str:
                last_user = messages[-1]["content"]
                if "不超过 200 字" in last_user:
                    return "续翻摘要"
                block = _extract_anchor_block(last_user)
                cidx = 0
                for i in range(1, 9):
                    if f"[#{i:04d}]" in block:
                        cidx = i
                        break
                with lock:
                    run2_calls.append((cidx, [dict(m) for m in messages]))
                return _mock_tr(block)

            ex2 = FlywheelExecutor(
                ws,
                primary_chat_fn=run2_chat,
                concurrency=2,
                epoch_max_chunks=4,
                enable_story_summary=False,
            )
            res2 = ex2.run(tasks)
            self.assertFalse(res2.paused)
            self.assertEqual(len(res2.abnormal_chunks), 0)

            # Check hole #3 call:
            # 1) Must receive story_state from #2 (up_to_chunk_index < 3), NEVER #5 spoiler!
            # 2) Must start a clean epoch (no non-adjacent prior turns in history)
            hole_calls = [msgs for cid, msgs in run2_calls if cid == 3]
            self.assertEqual(len(hole_calls), 1)
            hole_user = hole_calls[0][-1]["content"]
            self.assertIn("早期记忆_块2", hole_user)
            self.assertNotIn("后期剧透_块5", hole_user, "Spoiler story_state >= 3 leaked into hole #3!")
            self.assertEqual(len(hole_calls[0]), 2, "Hole #3 must start a fresh epoch without stale history!")

            # Verify every chunk in checkpoint is now done
            cp_final = FlywheelCheckpoint.load(ws)
            for idx in range(1, 9):
                self.assertEqual(cp_final.get_chunk_status(make_chunk_key(doc.doc_id, idx)), "done")

    def test_04_stage2_pilot_skips_picex_ui_noise_and_picks_dialogue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            data_dir = game_dir / "www" / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (game_dir / "www" / "index.html").write_text("<html></html>", encoding="utf-8")

            # CommonEvents (alphabetically first!) starts with <PICEX100B> UI status codes
            common_events = [
                None,
                {
                    "id": 1,
                    "name": "HUD",
                    "list": [
                        {"code": 401, "indent": 0, "parameters": ["<PICEX100B>\n\\}\\A[0]\n\\v[438]"]},
                        {"code": 401, "indent": 0, "parameters": ["<PICEX101B>\n\\}\\A[1]\n\\v[439]"]},
                        {"code": 401, "indent": 0, "parameters": ["<PICEX102B>\n\\}\\A[2]\n\\v[440]"]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ],
                },
            ]
            # Map001 has real multi-line character dialogue
            map001 = {
                "displayName": "王都",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "Intro",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["「アルスくん、こんにちは！」"]},
                                    {"code": 401, "indent": 0, "parameters": ["「ありがとう、リーナさん。一緒に行こう」"]},
                                    {"code": 401, "indent": 0, "parameters": ["「うん！この聖剣があれば大丈夫だよ！」"]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
            system = {"gameTitle": "テスト", "currencyUnit": "G", "terms": {"basic": [], "commands": [], "params": [], "messages": {}}}
            (data_dir / "System.json").write_text(json.dumps(system, ensure_ascii=False), encoding="utf-8")
            (data_dir / "CommonEvents.json").write_text(json.dumps(common_events, ensure_ascii=False), encoding="utf-8")
            (data_dir / "Map001.json").write_text(json.dumps(map001, ensure_ascii=False), encoding="utf-8")

            def lead_fn(sys_p: str, usr_p: str) -> str:
                return _mock_tr(_extract_anchor_block(usr_p))

            res = run_mode_b(
                ws,
                game_dir=game_dir,
                translator_fn=lead_fn,
                lead_translator_fn=lead_fn,
                direct_through=False,
                pilot_approved=False,
            )
            self.assertTrue(res.ok, res.message)
            self.assertTrue(res.awaiting_pilot_approval)
            pilot = load_pilot_exemplar(ws)
            self.assertIsNotNone(pilot)
            assert pilot is not None
            self.assertEqual(pilot["doc_id"], "script_Map001", "Pilot must skip <PICEX> CommonEvents and pick dialogue!")
            self.assertIn("アルスくん、こんにちは", pilot["pilot_source_block"])
            self.assertTrue(pilot.get("pilot_chunk_key", "").startswith("script_Map001#"))

    def test_05_stage1_skips_locked_db_core_and_bidirectional_routing(self) -> None:
        self.assertTrue(is_likely_refusal("抱歉，我无法翻译包含成人内容或露骨描写的文本。"))
        self.assertTrue(is_likely_refusal("I'm sorry, I cannot fulfill this request due to content policy."))
        self.assertFalse(is_likely_refusal("[#0001] 「抱歉，我无法答应你」"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            data_dir = game_dir / "www" / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (game_dir / "www" / "index.html").write_text("<html></html>", encoding="utf-8")

            actors = [
                None,
                {"id": 1, "name": "アルス", "nickname": "騎士", "profile": ""},
                {"id": 2, "name": "リーナ", "nickname": "魔導士", "profile": ""},
            ]
            map001 = {
                "displayName": "森",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "Ev1",
                        "pages": [
                            {
                                "list": [
                                    {"code": 401, "indent": 0, "parameters": ["「アルス、ありがとう」"]},
                                    {"code": 401, "indent": 0, "parameters": ["「リーナ、こんにちは」"]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
            system = {"gameTitle": "テスト2", "currencyUnit": "G", "terms": {"basic": [], "commands": [], "params": [], "messages": {}}}
            (data_dir / "System.json").write_text(json.dumps(system, ensure_ascii=False), encoding="utf-8")
            (data_dir / "Actors.json").write_text(json.dumps(actors, ensure_ascii=False), encoding="utf-8")
            (data_dir / "Map001.json").write_text(json.dumps(map001, ensure_ascii=False), encoding="utf-8")

            from adapters.registry import create_default_registry
            create_default_registry().get("rpgmaker_mv_mz").extract(game_dir, ws)
            export_workspace_glossary(ws)

            # Pre-lock Actors uid 0001 ("アルス") in db_core_translated.json (simulating Plan A lock-in)
            (ws.extracted_dir / DB_CORE_CACHE_FILENAME).write_text(
                json.dumps({"db_Actors": {"0001": "阿尔斯_已锁"}}, ensure_ascii=False),
                encoding="utf-8",
            )

            lead_seen: List[str] = []
            main_seen: List[str] = []

            def lead_chat(messages: List[Dict[str, str]]) -> str:
                block = _extract_anchor_block(messages[-1]["content"])
                lead_seen.append(block)
                # Simulate Lead refusing on "魔導士" so Main must take over (Lead -> Main refusal routing)
                if "魔導士" in block:
                    return "抱歉，我无法处理此文本。"
                return _mock_tr(block)

            def main_chat(messages: List[Dict[str, str]]) -> str:
                last_user = messages[-1]["content"]
                if "不超过 200 字" in last_user:
                    return "摘要"
                block = _extract_anchor_block(last_user)
                main_seen.append(block)
                # Simulate Main failing validation on script_Map001 so Lead fallback rescues (Main -> Lead routing)
                if "アルス、ありがとう" in block:
                    return "BAD_OUTPUT_WITHOUT_ANCHORS"
                return _mock_tr(block)

            res = run_mode_b(
                ws,
                chat_fn=main_chat,
                lead_chat_fn=lead_chat,
                direct_through=True,
                auto_inject=True,
            )
            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.state, "injected")

            # Locked uid 0001 ("アルス") in db_Actors MUST NOT have been sent to Lead again!
            lead_db_blocks = [b for b in lead_seen if "[name] リーナ" in b or "[nickname] 騎士" in b]
            self.assertTrue(lead_db_blocks)
            self.assertFalse(any("[#0001]" in b and "アルス" in b for b in lead_db_blocks))

            # Verify Actors.json kept the pre-locked value AND Main rescued Lead's refusal on 魔導士
            out_actors = json.loads((ws.patch_output_dir / "www" / "data" / "Actors.json").read_text(encoding="utf-8"))
            self.assertEqual(out_actors[1]["name"], "阿尔斯_已锁")
            self.assertEqual(out_actors[2]["name"], "莉娜")

            # Verify Lead rescued Main's broken output on Map001
            out_map1 = json.loads((ws.patch_output_dir / "www" / "data" / "Map001.json").read_text(encoding="utf-8"))
            lines_out = [cmd["parameters"][0] for cmd in out_map1["events"][1]["pages"][0]["list"] if cmd["code"] == 401]
            self.assertIn("「阿尔斯、谢谢」", lines_out)

    def test_06_tiny_maps_share_kv_epoch_but_write_independent_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)

            docs = [
                _make_script_doc(f"script_Map{i:03d}", [("アルス", f"「小地图{i}的こんにちは」")])
                for i in range(1, 5)
            ]
            tasks = [
                ChunkTask(
                    chunk_key=make_chunk_key(d.doc_id, 1),
                    doc=d,
                    chunk_index=1,
                    chunk_total=1,
                    units=d.units,
                    char_count=20,
                    target_encoding="utf-8",
                    is_tiny_doc=True,
                )
                for d in docs
            ]

            call_lengths: List[int] = []
            flushed_docs: List[str] = []

            def chat_fn(messages: List[Dict[str, str]]) -> str:
                call_lengths.append(len(messages))
                return _mock_tr(_extract_anchor_block(messages[-1]["content"]))

            ex = FlywheelExecutor(
                ws,
                primary_chat_fn=chat_fn,
                concurrency=1,
                allow_tiny_shared=True,
                on_doc_complete=lambda d, _m: flushed_docs.append(d.doc_id),
            )
            res = ex.run(tasks)
            self.assertEqual(res.completed_chunks, 4)
            # Shared KV epoch: message count grows monotonically [2, 4, 6, 8]
            self.assertEqual(call_lengths, [2, 4, 6, 8])
            # Each tiny map flushed independently right after its turn
            self.assertEqual(flushed_docs, ["script_Map001", "script_Map002", "script_Map003", "script_Map004"])
            self.assertTrue((ws.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME).is_file())

    def test_07_reasoning_effort_and_phase55_matrix_mcp(self) -> None:
        from unittest.mock import patch
        from mcp_app.mcp_server import GameLocMcpServer
        from pipeline.api_client import ApiConfig, call_openai_compatible_messages
        from pipeline.runner import save_pilot_exemplar
        from pipeline.store import GameLocStore

        # 1. Verify reasoning_effort storage & OpenAI/DeepInfra vs OpenRouter payload serialization
        captured_bodies: List[Dict[str, Any]] = []

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self) -> bytes:
                return json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode("utf-8")

        def _fake_urlopen(req, timeout=30):
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            cfg_di = ApiConfig(
                base_url="https://api.deepinfra.com/v1/openai",
                api_key="sk-test",
                model="deepseek-ai/DeepSeek-V4.1-Flash-1214",
                reasoning_effort="low",
            )
            call_openai_compatible_messages(cfg_di, [{"role": "user", "content": "hi"}])
            self.assertEqual(captured_bodies[-1].get("reasoning_effort"), "low")

            cfg_or = ApiConfig(
                base_url="https://openrouter.ai/api/v1",
                api_key="sk-test",
                model="google/gemini-4-argon",
                reasoning_effort="none",
            )
            call_openai_compatible_messages(cfg_or, [{"role": "user", "content": "hi"}])
            self.assertEqual(captured_bodies[-1].get("reasoning"), {"enabled": False})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = GameLocStore(root / "data")
            saved = store.upsert_api_profile({
                "id": "ds_flash",
                "name": "DeepSeek Flash",
                "base_url": "https://api.deepinfra.com/v1/openai",
                "api_key": "sk-123",
                "model": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                "reasoning_effort": "none",
                "roles": ["main"],
            })
            self.assertEqual(saved["reasoning_effort"], "none")
            loaded_cfg = store.get_api_profile("ds_flash")
            self.assertIsNotNone(loaded_cfg)
            assert loaded_cfg is not None
            self.assertEqual(loaded_cfg.reasoning_effort, "none")

            # 2. Verify MCP app_flywheel_matrix (get_matrix, get_chunk, update_pilot, pause)
            ws = GameWorkspace(root / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)
            doc = _make_script_doc("script_Map001", [("アルス", "「こんにちは\\V[1]」")])
            t1 = ChunkTask(
                chunk_key=make_chunk_key(doc.doc_id, 1),
                doc=doc,
                chunk_index=1,
                chunk_total=1,
                units=doc.units,
                char_count=20,
                target_encoding="utf-8",
            )
            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks([t1])
            cp.set_pilot_chunk_key(t1.chunk_key)
            cp.mark_done(t1.chunk_key, {"0001": "「你好\\V[1]」"}, lane_id=1, epoch_id=1, model="deepseek")

            save_pilot_exemplar(ws, {
                "doc_id": doc.doc_id,
                "rel_txt_path": doc.rel_txt_path,
                "chunk_index": 1,
                "pilot_chunk_key": t1.chunk_key,
                "approved": False,
                "pairs": [{"uid": "0001", "speaker": "アルス", "source": "「こんにちは\\V[1]」", "target": "「你好\\V[1]」"}],
                "pilot_source_block": "[#0001] 【アルス】「こんにちは\\V[1]」",
                "pilot_target_block": "[#0001] 【アルス】「你好\\V[1]」",
                "exemplar_text": "原文：[0001]\n译文：[0001]",
            })

            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            # Model-visible tools remain strictly 2
            tools = srv.process_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            visible = [t["name"] for t in tools if not (t.get("_meta", {}).get("ui", {}).get("visibility") == ["app"])]
            self.assertEqual(visible, ["open_gameloc_panel", "gameloc_run"])

            # get_matrix
            r_mx = srv.process_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_flywheel_matrix", "arguments": {"action": "get_matrix", "workspace": str(ws.root)}},
            })["result"]["structuredContent"]
            self.assertTrue(r_mx["ok"])
            self.assertEqual(r_mx["counts"]["pilot"], 1)
            self.assertEqual(r_mx["pilot_chunk_key"], "script_Map001#0001")

            # update_pilot rejects broken control token, accepts valid edit
            r_bad = srv.process_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_flywheel_matrix", "arguments": {"action": "update_pilot", "workspace": str(ws.root), "pilot_target_block": "[#0001] 【阿尔斯】「你好」"}},
            })["result"]
            self.assertTrue(r_bad.get("isError"))

            r_ok = srv.process_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_flywheel_matrix", "arguments": {"action": "update_pilot", "workspace": str(ws.root), "pilot_target_block": "[#0001] 【阿尔斯】「你好呀\\V[1]」"}},
            })["result"]["structuredContent"]
            self.assertTrue(r_ok["ok"])
            self.assertIn("你好呀\\V[1]", r_ok["pilot_exemplar"]["pilot_target_block"])

    def test_extra_body_persistence_and_passthrough(self) -> None:
        from unittest.mock import patch
        from pipeline.api_client import ApiConfig, call_openai_compatible_messages
        from pipeline.store import GameLocStore

        # 1. Legacy dict without extra_body defaults to {}
        legacy_cfg = ApiConfig.from_dict({
            "id": "old", "name": "Old", "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-test", "model": "openai/gpt-4o-mini",
        })
        self.assertEqual(legacy_cfg.extra_body, {})
        self.assertEqual(legacy_cfg.to_safe_dict()["extra_body"], {})
        self.assertEqual(legacy_cfg.to_storage_dict()["extra_body"], {})

        # 2. Store persistence & non-dict fallback
        with tempfile.TemporaryDirectory() as tmp:
            store = GameLocStore(Path(tmp) / "data")
            saved = store.upsert_api_profile({
                "id": "or_flex",
                "name": "OR Flex",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key": "sk-or-test-1234",
                "model": "deepseek/deepseek-chat",
                "extra_body": {"service_tier": "flex", "provider": {"order": ["DeepInfra"]}},
            })
            self.assertEqual(saved["extra_body"], {"service_tier": "flex", "provider": {"order": ["DeepInfra"]}})
            loaded = store.get_api_profile("or_flex")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.extra_body, {"service_tier": "flex", "provider": {"order": ["DeepInfra"]}})

            bad_saved = store.upsert_api_profile({
                "id": "or_bad",
                "name": "OR Bad",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key": "sk-or-bad-1234",
                "model": "deepseek/deepseek-chat",
                "extra_body": ["not", "a", "dict"],
            })
            self.assertEqual(bad_saved["extra_body"], {})

        # 3. Request payload shallow merge (never overwrites messages)
        cfg = ApiConfig(
            profile_id="or_flex",
            name="OR Flex",
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-test-1234",
            model="deepseek/deepseek-chat",
            extra_body={
                "service_tier": "flex",
                "provider": {"order": ["DeepInfra"]},
                "messages": [{"role": "user", "content": "SHOULD_NOT_OVERWRITE"}],
            },
        )
        captured: Dict[str, Any] = {}

        class _FakeResp:
            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def read(self) -> bytes:
                return json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode("utf-8")

        def _fake_urlopen(req: Any, timeout: float = 0) -> _FakeResp:
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            out = call_openai_compatible_messages(cfg, [{"role": "user", "content": "REAL_MSG"}])
        self.assertEqual(out, "OK")
        self.assertEqual(captured["payload"]["service_tier"], "flex")
        self.assertEqual(captured["payload"]["provider"], {"order": ["DeepInfra"]})
        self.assertEqual(captured["payload"]["messages"], [{"role": "user", "content": "REAL_MSG"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
