r"""
Phase 4 automated tests:
  1. Dual-quota smart sampling in `build_work_style_guide_prompts` / `extract_work_style_guide`
     (isolated database setting-anchor quota + high-dialogue-density scripts quota)
  2. `core/term_graph.py`: 1-hop chained term graph construction, strict 1-hop limit
     (A -> B allowed, A -> B -> C forbidden), stopword/length<2 filtering, 40+20 hard cap,
     and clean per-chunk re-scan without leakage
  3. End-to-end Mode B with tiered 100% full database translation (Lead locks core [name] ->
     Main batch-translates bulky [description] after pilot approval) + dynamic 1-hop chained
     terminology injection into scripts -> 0-error validation & auto-inject
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.glossary import export_workspace_glossary
from core.term_graph import (
    TERM_GRAPH_FILENAME,
    build_workspace_term_graph,
    format_matched_terms,
    is_valid_graph_term,
    match_terms_with_chain,
)
from core.workspace import GameWorkspace
from pipeline.runner import build_work_style_guide_prompts, run_mode_b


def _create_bulky_rpg_fixture(game_dir: Path) -> None:
    """
    Create an RPG Maker MV fixture with:
      - Actors (core DB)
      - Items (50 units > 40 split threshold):
          #1 聖剣 -> desc mentions ミスリル鉱石 + HP (stopword) + 炎 (len 1)
          #2 ミスリル鉱石 -> desc mentions 古代鍛冶炉 (2-hop from 聖剣!)
          #3 古代鍛冶炉 -> desc mentions nothing
          #4..#25 filler items with long descriptions
      - Map001: dialogue mentioning 聖剣 (should trigger direct 聖剣 + 1-hop ミスリル鉱石, NOT 古代鍛冶炉)
      - Map002: dialogue NOT mentioning 聖剣 (should NOT receive 聖剣 or ミスリル鉱石)
    """
    data_dir = game_dir / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "www" / "index.html").write_text("<html></html>", encoding="utf-8")

    actors = [
        None,
        {"id": 1, "name": "アルス", "nickname": "見習い騎士", "profile": "王都から来た青年。"},
        {"id": 2, "name": "リーナ", "nickname": "白魔導士", "profile": "回復魔法が得意な少女。"},
    ]

    items: list = [
        None,
        {
            "id": 1,
            "name": "聖剣",
            "description": "ミスリル鉱石で鍛えられた伝説の剣。HPを\\V[1]回復し炎を纏う。",
        },
        {
            "id": 2,
            "name": "ミスリル鉱石",
            "description": "古代鍛冶炉でのみ精錬できる希少な金属。",
        },
        {
            "id": 3,
            "name": "古代鍛冶炉",
            "description": "太古のドワーフが残した神聖な炉。",
        },
        {
            "id": 4,
            "name": "炎",
            "description": "単一文字テスト用アイテム。",
        },
    ]
    for idx in range(5, 26):
        items.append(
            {
                "id": idx,
                "name": f"薬草{idx:02d}",
                "description": f"これは{idx:02d}番目の回復用アイテムの長文説明テキストです。" * 3,
            }
        )

    system = {
        "gameTitle": "鎖の迷宮",
        "currencyUnit": "G",
        "terms": {
            "basic": ["レベル", "HP", "MP"],
            "commands": ["攻撃", "防御"],
            "params": ["最大HP"],
            "messages": {"actionFailure": "%1には効かなかった！"},
        },
    }
    map_infos = [
        None,
        {"id": 1, "name": "王都広場"},
        {"id": 2, "name": "静かな森"},
    ]
    map001 = {
        "displayName": "王都広場",
        "events": [
            None,
            {
                "id": 1,
                "name": "Heroine",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["「アルスくん、その聖剣はどこで見つけたの？」"]},
                            {"code": 401, "indent": 0, "parameters": ["「俺にもわからないんだ。でも\\V[1]本だけあったよ」"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    map002 = {
        "displayName": "静かな森",
        "events": [
            None,
            {
                "id": 1,
                "name": "Traveler",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["「今日はいい天気だね、リーナさん」"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }

    (data_dir / "Actors.json").write_text(json.dumps(actors, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Items.json").write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "System.json").write_text(json.dumps(system, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(json.dumps(map_infos, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Map001.json").write_text(json.dumps(map001, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Map002.json").write_text(json.dumps(map002, ensure_ascii=False, indent=2), encoding="utf-8")


def _extract_anchor_block(user_prompt: str) -> str:
    marker = "【待翻译锚点文本】\n"
    idx = user_prompt.find(marker)
    return user_prompt[idx + len(marker) :] if idx >= 0 else user_prompt


def _mock_translate_text(block: str) -> str:
    repl = [
        ("アルス", "阿尔斯"),
        ("リーナ", "莉娜"),
        ("見習い騎士", "见习骑士"),
        ("白魔導士", "白魔导士"),
        ("聖剣", "圣剑"),
        ("ミスリル鉱石", "秘银矿石"),
        ("古代鍛冶炉", "古代锻造炉"),
        ("王都広場", "王都广场"),
        ("静かな森", "宁静森林"),
        ("鎖の迷宮", "锁之迷宫"),
        ("薬草", "药草"),
    ]
    out = block
    for s, t in repl:
        out = out.replace(s, t)
    return out


class TestPhase4(unittest.TestCase):
    def test_01_dual_quota_sampling_isolates_db_and_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            _create_bulky_rpg_fixture(game_dir)

            from adapters.registry import create_default_registry
            create_default_registry().get("rpgmaker_mv_mz").extract(game_dir, ws)

            sys_p, user_p, stats = build_work_style_guide_prompts(
                ws, db_char_budget=1200, script_char_budget=2000
            )
            self.assertIn("設定锚点抽样" if False else "设定锚点抽样", sys_p)
            self.assertGreater(stats["db_chars"], 0)
            self.assertGreater(stats["script_chars"], 0)
            # Database quota must include core actor names and skip verbose filler descriptions
            self.assertIn("アルス", user_p)
            self.assertIn("リーナ", user_p)
            self.assertNotIn("長文説明テキストです", user_p)
            # Scripts quota must NOT be crowded out by database
            self.assertIn("「アルスくん、その聖剣はどこで見つけたの？」", user_p)
            self.assertIn("「今日はいい天気だね、リーナさん」", user_p)

    def test_02_term_graph_1hop_chain_and_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            _create_bulky_rpg_fixture(game_dir)

            from adapters.registry import create_default_registry
            create_default_registry().get("rpgmaker_mv_mz").extract(game_dir, ws)
            export_workspace_glossary(ws)
            g_path, graph = build_workspace_term_graph(ws)

            self.assertTrue(g_path.is_file())
            self.assertEqual(g_path.name, TERM_GRAPH_FILENAME)
            self.assertEqual(graph["max_hops"], 1)

            edges = graph["edges"]
            # A -> B and B -> C must exist
            self.assertIn("ミスリル鉱石", edges.get("聖剣", []))
            self.assertIn("古代鍛冶炉", edges.get("ミスリル鉱石", []))
            # Guardrail: stopwords (HP) and len<2 (炎) must NOT be in edges
            self.assertNotIn("HP", edges.get("聖剣", []))
            self.assertNotIn("炎", edges.get("聖剣", []))
            self.assertFalse(is_valid_graph_term("HP"))
            self.assertFalse(is_valid_graph_term("炎"))

            pairs: List[Tuple[str, str]] = [
                ("聖剣", "圣剑"),
                ("ミスリル鉱石", "秘银矿石"),
                ("古代鍛冶炉", "古代锻造炉"),
                ("HP", "HP"),
                ("炎", "炎"),
            ]

            # Query containing A: must return direct A + 1-hop B, NEVER 2-hop C
            matched = match_terms_with_chain("手に入れた聖剣を構えた！", pairs, graph)
            sources = [m["source"] for m in matched]
            self.assertIn("聖剣", sources)
            self.assertIn("ミスリル鉱石", sources)
            self.assertNotIn("古代鍛冶炉", sources, "2-hop term C must NOT be pulled in!")

            chained_entry = next(m for m in matched if m["source"] == "ミスリル鉱石")
            self.assertEqual(chained_entry["kind"], "chained")
            self.assertEqual(chained_entry["via"], "聖剣")
            formatted = "\n".join(format_matched_terms(matched))
            self.assertIn("ミスリル鉱石 => 秘银矿石（连锁自：聖剣）", formatted)

            # Next chunk without A: clean re-scan, no leaked chained terms
            matched_next = match_terms_with_chain("静かな森で休んだ。", pairs, graph)
            self.assertEqual(matched_next, [])

            # Hard cap guardrail: max_direct=40 + max_chained=20 (<= 60)
            many_pairs = [(f"道具{i:03d}", f"Item{i:03d}") for i in range(100)]
            big_edges = {
                f"道具{i:03d}": [f"道具{j:03d}" for j in range(60, 95)]
                for i in range(50)
            }
            big_text = " ".join(f"道具{i:03d}" for i in range(55))
            capped = match_terms_with_chain(
                big_text,
                many_pairs,
                {"edges": big_edges},
                max_direct=40,
                max_chained=20,
            )
            direct_cnt = sum(1 for m in capped if m["kind"] == "direct")
            chained_cnt = sum(1 for m in capped if m["kind"] == "chained")
            self.assertEqual(direct_cnt, 40)
            self.assertEqual(chained_cnt, 20)
            self.assertLessEqual(len(capped), 60)

    def test_03_tiered_full_database_and_chained_script_mode_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            _create_bulky_rpg_fixture(game_dir)

            lead_prompts: List[Tuple[str, str]] = []
            main_prompts: List[Tuple[str, str]] = []

            def lead_fn(sys_p: str, usr_p: str) -> str:
                lead_prompts.append((sys_p, usr_p))
                return _mock_translate_text(_extract_anchor_block(usr_p))

            def main_fn(sys_p: str, usr_p: str) -> str:
                main_prompts.append((sys_p, usr_p))
                return _mock_translate_text(_extract_anchor_block(usr_p))

            # Step A: default direct_through=False pauses after Lead locks core names + pilot
            res_pilot = run_mode_b(
                ws,
                game_dir=game_dir,
                translator_fn=main_fn,
                lead_translator_fn=lead_fn,
                concurrency=2,
                direct_through=False,
                pilot_approved=False,
                auto_inject=True,
            )
            self.assertTrue(res_pilot.ok, res_pilot.message)
            self.assertTrue(res_pilot.awaiting_pilot_approval)
            self.assertEqual(len(main_prompts), 0, "Main model must NOT run before pilot approval!")

            # Verify Lead translated Items [name] only, NOT bulky [description] in Stage 1
            lead_joined = "\n".join(u for _, u in lead_prompts)
            self.assertIn("[name] 聖剣", lead_joined)
            self.assertNotIn("長文説明テキストです", lead_joined)

            # term_graph.json must already be built after Stage 1
            self.assertTrue((ws.extracted_dir / TERM_GRAPH_FILENAME).is_file())

            # Step B: approve pilot -> Main translates 100% of bulky DB descriptions + scripts with 1-hop chain
            res_full = run_mode_b(
                ws,
                translator_fn=main_fn,
                lead_translator_fn=lead_fn,
                concurrency=2,
                direct_through=False,
                pilot_approved=True,
                auto_inject=True,
            )
            self.assertTrue(res_full.ok, res_full.message)
            self.assertEqual(res_full.state, "injected")
            self.assertEqual(res_full.validation_errors, 0)

            # Verify bulky Items.json was 100% translated (all 25 items names + descriptions)
            out_items = json.loads((ws.patch_output_dir / "www" / "data" / "Items.json").read_text(encoding="utf-8"))
            self.assertEqual(out_items[1]["name"], "圣剑")
            self.assertIn("秘银矿石", out_items[1]["description"])
            self.assertEqual(out_items[25]["name"], "药草25")

            # Verify Map001 Main prompt received 1-hop chained ミスリル鉱石, NOT 2-hop 古代鍛冶炉
            map1_calls = [u for _, u in main_prompts if "その聖剣はどこで見つけたの" in _extract_anchor_block(u)]
            self.assertEqual(len(map1_calls), 1)
            self.assertIn("ミスリル鉱石 => 秘银矿石（连锁自：聖剣）", map1_calls[0])
            self.assertNotIn("古代鍛冶炉", map1_calls[0])

            # Verify Map002 Main prompt (unrelated dialogue) did NOT leak 聖剣 or ミスリル鉱石 into its glossary section
            map2_calls = [u for _, u in main_prompts if "今日はいい天気だね" in _extract_anchor_block(u)]
            self.assertEqual(len(map2_calls), 1)
            map2_glossary_part = map2_calls[0].split("【本段命中术语表", 1)[1].split("【待翻译锚点文本】", 1)[0] if "【本段命中术语表" in map2_calls[0] else ""
            self.assertNotIn("聖剣", map2_glossary_part)
            self.assertNotIn("ミスリル鉱石", map2_glossary_part)

    def test_04_glossary_migration_pagination_inline_edit_and_batch_overwrite(self) -> None:
        from mcp_app.mcp_server import GameLocMcpServer
        from pipeline.store import GameLocStore, parse_glossary_text

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            _create_bulky_rpg_fixture(game_dir)

            from adapters.registry import create_default_registry
            create_default_registry().get("rpgmaker_mv_mz").extract(game_dir, ws)
            export_workspace_glossary(ws)

            # 1. Translate-helper glossary migration (both Global and Work glossaries)
            fake_th = root / "fake_th"
            (fake_th / "projects" / "ac1").mkdir(parents=True, exist_ok=True)
            (fake_th / "style_guides.json").write_text(
                json.dumps({
                    "style_guides": [{
                        "id": "g1",
                        "name": "全局Gal规范",
                        "content": "自然流畅",
                        "glossary": [{"src": "先輩", "dst": "前辈", "info": "通用"}],
                    }]
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (fake_th / "projects" / "ac1" / "style_guide.md").write_text("## 巧1规范", encoding="utf-8")
            (fake_th / "projects" / "ac1" / "glossary.json").write_text(
                json.dumps([
                    {"src": "柚希", "dst": "柚希", "info": "男主"},
                    {"src": "先輩", "dst": "打工前辈", "info": "作品覆盖全局"},
                ], ensure_ascii=False),
                encoding="utf-8",
            )

            store = GameLocStore(root / "gameloc_data")
            imp = store.import_from_translate_helper(
                import_guides=True, import_apis=False, source_dir_override=fake_th
            )
            self.assertEqual(imp["imported_glossary_terms"], 3)
            w_pairs, g_pairs = store.compose_glossary_pairs(
                global_guide_ids=["imp_g_g1"], work_guide_id="imp_w_ac1"
            )
            self.assertIn(("先輩", "打工前辈"), w_pairs)
            self.assertIn(("先輩", "前辈"), g_pairs)

            # 2. Batch parser (LinguaGacha JSON + simple dict + TSV)
            self.assertEqual(len(parse_glossary_text('[{"src":"A","dst":"甲","info":"x"}]')), 1)
            self.assertEqual(parse_glossary_text('{"聖剣":"王者圣剑"}')[0]["dst"], "王者圣剑")
            self.assertEqual(parse_glossary_text("ポーション\t治疗药水\t道具")[0]["dst"], "治疗药水")

            # 3. MCP app_workspace_glossary pagination (50/100/200), single edit, and batch overwrite
            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            res_list = srv.process_message({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "app_workspace_glossary",
                    "arguments": {"action": "list", "workspace": str(ws.root), "page": 1, "page_size": 50, "query": "聖剣"},
                },
            })
            sc = res_list["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(sc["filtered_total"], 1)
            self.assertEqual(sc["items"][0]["source"], "聖剣")

            # Single-entry edit writes back to glossary.json & db_core_translated.json
            res_upd = srv.process_message({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "app_workspace_glossary",
                    "arguments": {
                        "action": "update_entry",
                        "workspace": str(ws.root),
                        "source": "聖剣",
                        "target": "传世圣剑",
                        "category": "Items",
                    },
                },
            })
            self.assertTrue(res_upd["result"]["structuredContent"]["ok"])
            self.assertGreaterEqual(res_upd["result"]["structuredContent"]["synced_units"], 1)

            # Batch overwrite 2,000+ entries cleanly
            bulk_dict = {f"テスト語{i:04d}": f"测试词{i:04d}" for i in range(2000)}
            bulk_dict["ミスリル鉱石"] = "秘银原矿"
            res_batch = srv.process_message({
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "app_workspace_glossary",
                    "arguments": {
                        "action": "batch_import",
                        "workspace": str(ws.root),
                        "raw_text": json.dumps(bulk_dict, ensure_ascii=False),
                        "format": "auto",
                    },
                },
            })
            bsc = res_batch["result"]["structuredContent"]
            self.assertTrue(bsc["ok"])
            self.assertEqual(bsc["overwritten"], 1)
            self.assertEqual(bsc["added"], 2000)
            self.assertGreaterEqual(bsc["total"], 2000)

            # Verify page_size=200 pagination works on 2,000+ entries
            res_p2 = srv.process_message({
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "app_workspace_glossary",
                    "arguments": {"action": "list", "workspace": str(ws.root), "page": 2, "page_size": 200},
                },
            })
            p2 = res_p2["result"]["structuredContent"]
            self.assertEqual(len(p2["items"]), 200)
            self.assertGreaterEqual(p2["total_pages"], 10)

    def test_05_plan_a_markdown_split_raw_archive_and_prompt_decoupling(self) -> None:
        from core.glossary import load_workspace_glossary, split_and_apply_plan_a_glossary
        from mcp_app.mcp_server import GameLocMcpServer
        from pipeline.runner import _build_chunk_prompt
        from pipeline.store import extract_markdown_glossary_tables

        sample_raw = """## 一、作品背景
奇幻迷宫探索。

## 三、核心称谓矩阵（多列表应保留）
| 说话人 \\ 称呼对象 | アルス | リーナ | 圣骑士 |
|---|---|---|---|
| アルス | 我 | 莉娜 | 圣骑士 |

## 四、高频专名
| 日文 | 中文译名 | 备注 |
|---|---|---|
| 聖剣 | 圣剑 | 传说武器 |
| ミスリル鉱石 | 秘银矿石 | 稀有金属 |
| 冒険者ギルド | 冒险者公会 | 剧情组织（不在DB） |
| 帝国首都 | 帝都 | 剧情地名（不在DB） |
| 薬草05 | 药草05 | 消耗品 |
| 薬草06 | 药草06 | 消耗品 |
"""
        clean_md, terms = extract_markdown_glossary_tables(sample_raw)
        self.assertEqual(len(terms), 6)
        # Multi-column honorific matrix MUST be preserved untouched
        self.assertIn("说话人 \\ 称呼对象", clean_md)
        # Bilingual table MUST be folded into a concise note
        self.assertIn("已自动解析 6 条专名", clean_md)
        self.assertNotIn("| ミスリル鉱石 | 秘银矿石 |", clean_md)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "rpg"
            ws = GameWorkspace(root / "ws")
            _create_bulky_rpg_fixture(game_dir)

            from adapters.registry import create_default_registry
            create_default_registry().get("rpgmaker_mv_mz").extract(game_dir, ws)
            export_workspace_glossary(ws)

            # Plan A split: DB-matched terms -> workspace glossary.json; non-DB -> guide_entries
            split_res = split_and_apply_plan_a_glossary(ws, terms)
            self.assertEqual(split_res["db_updated"], 4)  # 聖剣, ミスリル鉱石, 薬草05, 薬草06
            self.assertEqual(split_res["guide_count"], 2)  # 冒険者ギルド, 帝国首都
            guide_srcs = {x["src"] for x in split_res["guide_entries"]}
            self.assertEqual(guide_srcs, {"冒険者ギルド", "帝国首都"})

            ws_gl = {x["source"]: x["target"] for x in load_workspace_glossary(ws)}
            self.assertEqual(ws_gl["聖剣"], "圣剑")
            self.assertEqual(ws_gl["ミスリル鉱石"], "秘银矿石")
            self.assertNotIn("冒険者ギルド", ws_gl)

            # Raw archive read via MCP app_style_guides(action="read_raw_archive")
            raw_file = ws.extracted_dir / "lead_guide_raw.md"
            raw_file.write_text(sample_raw, encoding="utf-8")
            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            srv.store.upsert_guide({
                "id": "work_test_raw",
                "name": "Test Raw",
                "scope": "work",
                "content": clean_md,
                "glossary": split_res["guide_entries"],
                "raw_archive_path": str(raw_file),
            })
            rr = srv.process_message({
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "app_style_guides", "arguments": {"action": "read_raw_archive", "id": "work_test_raw", "scope": "work"}},
            })
            rsc = rr["result"]["structuredContent"]
            self.assertTrue(rsc["ok"])
            self.assertEqual(rsc["path"], str(raw_file))
            self.assertIn("| ミスリル鉱石 | 秘银矿石 |", rsc["content"])

            # Runtime prompt decoupling: large static table folded + supreme authority rule present
            doc = ws.load_all_document_maps()[-1]
            sys_p, _ = _build_chunk_prompt(
                doc, doc.units, "简体中文", [("聖剣", "王者圣剑")], style_guide_text=sample_raw
            )
            self.assertNotIn("| ミスリル鉱石 | 秘银矿石 |", sys_p)
            self.assertIn("说话人 \\ 称呼对象", sys_p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
