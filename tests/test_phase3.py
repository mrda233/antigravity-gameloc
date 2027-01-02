r"""
Phase 3 & 3.5 automated tests:
  1. plugin.json / mcp_config.json / assets/logo.svg / skills/gameloc/SKILL.md manifest hygiene
  2. GameLocStore: multi-API profiles (default 120s timeout), Global+Work style guides,
     and selective read-only import from translate-helper (guides-only vs guides+API)
  3. Dual-model Mode B anti-burnout Pilot gate (default direct_through=False pauses before Main),
     followed by pilot_approved=True + concurrency=2 (every lane receives exemplar + rules) +
     dual-model Proofread (Main critiques -> Lead reviews with context -> validated write-back) +
     06_game_backup deploy & rollback
  4. Selective route/doc translation (selected_doc_ids)
  5. Mode B circuit breaker on corrupted control tokens
  6. MCP Server SEP-1865 protocol, 2-tool model visibility discipline, and new app-only tools
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.deployer import deploy_patch, list_backups, rollback_patch
from core.workspace import GameWorkspace
from mcp_app.mcp_server import APP_URI, GameLocMcpServer
from pipeline.api_client import DEFAULT_TIMEOUT_SEC
from pipeline.runner import load_pipeline_state, run_mode_b, run_proofread
from pipeline.store import GameLocStore


def _create_mock_mv_game(game_dir: Path) -> None:
    """Create a minimal valid RPG Maker MV game fixture with database + 2 map scripts."""
    data_dir = game_dir / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "www" / "index.html").write_text("<html></html>", encoding="utf-8")

    system_json = {
        "gameTitle": "テストRPG",
        "currencyUnit": "G",
        "terms": {
            "basic": ["レベル", "Lv"],
            "commands": ["戦う", "逃げる"],
            "params": ["最大HP"],
            "messages": {"actionFailure": "%1には効かなかった！"},
        },
    }
    items_json = [
        None,
        {"id": 1, "name": "ポーション", "description": "HPを\\V[1]回復する。"},
    ]
    map_infos = [
        None,
        {"id": 1, "name": "始まりの村"},
        {"id": 2, "name": "森の入口"},
    ]
    map001 = {
        "displayName": "始まりの村",
        "events": [
            None,
            {
                "id": 1,
                "name": "Villager",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["ポーションを\\V[1]個あげるよ！"]},
                            {"code": 102, "indent": 0, "parameters": [["もらう", "断る"], 1, 0, 2, 0]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    map002 = {
        "displayName": "森の入口",
        "events": [
            None,
            {
                "id": 1,
                "name": "Guard",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["この先は危険だぞ！"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }

    (data_dir / "System.json").write_text(json.dumps(system_json, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Items.json").write_text(json.dumps(items_json, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(json.dumps(map_infos, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Map001.json").write_text(json.dumps(map001, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_dir / "Map002.json").write_text(json.dumps(map002, ensure_ascii=False, indent=2), encoding="utf-8")


def _extract_anchor_block(user_prompt: str) -> str:
    marker = "【待翻译锚点文本】\n"
    idx = user_prompt.find(marker)
    return user_prompt[idx + len(marker):] if idx >= 0 else user_prompt


def _simple_translate(block: str) -> str:
    out = block.replace("ポーションを", "治疗药水").replace("ポーション", "治疗药水")
    out = out.replace("始まりの村", "初始之村")
    out = out.replace("森の入口", "森林入口")
    out = out.replace("HPを", "HP").replace("回復する。", "点恢复。")
    out = out.replace("個あげるよ！", "个给你！")
    out = out.replace("この先は危険だぞ！", "前面很危险哦！")
    out = out.replace("もらう", "收下").replace("断る", "拒绝")
    out = out.replace("テストRPG", "测试RPG")
    return out


class TestPhase3(unittest.TestCase):
    def test_01_plugin_manifest_and_assets_hygiene(self) -> None:
        pj = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed_keys = {
            "name", "displayName", "version", "logo", "description",
            "suggestedPrompts", "author", "homepage", "repository", "disabled",
        }
        self.assertTrue(set(pj.keys()).issubset(allowed_keys))
        self.assertEqual(pj["name"], "antigravity-gameloc")
        self.assertTrue((PLUGIN_ROOT / pj["logo"]).is_file())
        self.assertTrue((PLUGIN_ROOT / "skills" / "gameloc" / "SKILL.md").is_file())
        self.assertTrue((PLUGIN_ROOT / "scripts" / "run_python.cmd").is_file())
        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("gameloc", mcp_cfg.get("mcpServers", {}))

    def test_02_store_multi_api_guides_and_selective_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = GameLocStore(root / "gameloc_data")

            # Multi-API profile with default 120s timeout
            p1 = store.upsert_api_profile({
                "name": "Lead Pro",
                "base_url": "https://example.com/v1",
                "model": "gemini-2.5-pro",
                "api_key": "sk-lead-secret-1234",
                "set_default_lead": True,
            })
            self.assertEqual(p1["timeout_sec"], DEFAULT_TIMEOUT_SEC)
            self.assertEqual(DEFAULT_TIMEOUT_SEC, 120.0)

            # Create fake sibling translate-helper PLUGIN_DATA
            fake_th = root / "fake_th"
            (fake_th / "projects" / "ac2").mkdir(parents=True, exist_ok=True)
            (fake_th / "config.json").write_text(
                json.dumps({
                    "external_apis": [
                        {"id": "th1", "name": "TH API", "base_url": "https://th.example/v1", "model": "deepseek-chat", "api_key": "sk-th-secret"}
                    ]
                }),
                encoding="utf-8",
            )
            (fake_th / "style_guides.json").write_text(
                json.dumps({"style_guides": [{"id": "g1", "name": "全局Gal规范", "content": "禁止翻译腔"}]}),
                encoding="utf-8",
            )
            (fake_th / "projects" / "ac2" / "style_guide.md").write_text("## 巧克甜恋2规范\n安全词统一译为酱油团子", encoding="utf-8")

            # Selective import: guides ONLY, do NOT copy API keys
            imp1 = store.import_from_translate_helper(
                import_guides=True, import_apis=False, source_dir_override=fake_th
            )
            self.assertEqual(imp1["imported_apis"], 0)
            self.assertEqual(imp1["imported_global_guides"], 1)
            self.assertEqual(imp1["imported_work_guides"], 1)
            self.assertEqual(len(store.list_api_profiles()["profiles"]), 1)

            # Now import API explicitly
            imp2 = store.import_from_translate_helper(
                import_guides=False, import_apis=True, source_dir_override=fake_th
            )
            self.assertEqual(imp2["imported_apis"], 1)
            self.assertEqual(len(store.list_api_profiles()["profiles"]), 2)

            composed = store.compose_style_guide(
                global_guide_ids=["imp_g_g1"], work_guide_id="imp_w_ac2", supplementary="补充测试"
            )
            self.assertIn("全局Gal规范", composed)
            self.assertIn("酱油团子", composed)
            self.assertIn("补充测试", composed)

    def test_03_dual_model_pilot_gate_concurrency_proofread_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "mv_game"
            ws_dir = root / "ws"
            _create_mock_mv_game(game_dir)
            orig_items_bytes = (game_dir / "www" / "data" / "Items.json").read_bytes()

            lead_calls = []
            main_calls = []

            def lead_fn(sys_prompt: str, user_prompt: str) -> str:
                lead_calls.append((sys_prompt, user_prompt))
                if "领航审校官" in sys_prompt:
                    # Verify Lead received surrounding context
                    self.assertIn("上下文对照", user_prompt)
                    return json.dumps([
                        {
                            "uid": "0002",
                            "decision": "revise",
                            "final_text": "前面非常危险，千万小心！",
                            "reason": "增强警卫语气",
                        }
                    ], ensure_ascii=False)
                return _simple_translate(_extract_anchor_block(user_prompt))

            def main_fn(sys_prompt: str, user_prompt: str) -> str:
                main_calls.append((sys_prompt, user_prompt))
                if "质检员" in sys_prompt:
                    if "前面很危险哦！" in user_prompt:
                        return json.dumps([
                            {"uid": "0002", "issue": "警卫语气偏软", "suggested": "前面很危险，小心点！"}
                        ], ensure_ascii=False)
                    return "[]"
                return _simple_translate(_extract_anchor_block(user_prompt))

            ws = GameWorkspace(ws_dir)

            # Step A: Default direct_through=False MUST pause after Lead pilot (0 Main calls!)
            res_pilot = run_mode_b(
                ws,
                game_dir=game_dir,
                translator_fn=main_fn,
                lead_translator_fn=lead_fn,
                style_guide_text="## 作品规范\n警卫口吻严肃",
                concurrency=2,
                direct_through=False,
                pilot_approved=False,
                enable_proofread=True,
                auto_inject=True,
            )
            self.assertTrue(res_pilot.ok)
            self.assertTrue(res_pilot.awaiting_pilot_approval)
            self.assertEqual(res_pilot.state, "awaiting_pilot_approval")
            self.assertIsNotNone(res_pilot.pilot_preview)
            self.assertEqual(len(main_calls), 0, "Main model must NOT run before pilot approval!")

            # Step B: Approve pilot -> run Main concurrently (concurrency=2) + Dual-model Proofread -> Auto-inject
            res_full = run_mode_b(
                ws,
                translator_fn=main_fn,
                lead_translator_fn=lead_fn,
                style_guide_text="## 作品规范\n警卫口吻严肃",
                concurrency=2,
                direct_through=False,
                pilot_approved=True,
                enable_proofread=True,
                auto_inject=True,
            )
            self.assertTrue(res_full.ok, res_full.message)
            self.assertEqual(res_full.state, "injected")
            self.assertGreater(len(res_full.outputs), 0)

            # Verify every Main translation lane received Lead exemplar + style guide
            batch_main_calls = [c for c in main_calls if "质检员" not in c[0]]
            self.assertGreaterEqual(len(batch_main_calls), 2)
            for sys_p, usr_p in batch_main_calls:
                self.assertIn("警卫口吻严肃", sys_p)
                self.assertIn("领航模型标杆译文范例", usr_p)

            # Verify Proofread applied Lead's contextual revision into Map002
            self.assertIsNotNone(res_full.proofread_summary)
            self.assertEqual(res_full.proofread_summary["total_flagged"], 1)
            self.assertEqual(res_full.proofread_summary["total_applied"], 1)
            map002_out = json.loads((ws.patch_output_dir / "www" / "data" / "Map002.json").read_text(encoding="utf-8"))
            self.assertEqual(
                map002_out["events"][1]["pages"][0]["list"][1]["parameters"][0],
                "前面非常危险，千万小心！",
            )

            # Deploy & Rollback verification
            dep = deploy_patch(ws, target_game_dir=game_dir, dry_run=False)
            self.assertTrue(dep.ok)
            self.assertIn("治疗药水", (game_dir / "www" / "data" / "Items.json").read_text(encoding="utf-8"))
            rb = rollback_patch(ws)
            self.assertTrue(rb["ok"])
            self.assertEqual((game_dir / "www" / "data" / "Items.json").read_bytes(), orig_items_bytes)

    def test_04_selective_route_translation_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "mv_game"
            ws_dir = root / "ws_partial"
            _create_mock_mv_game(game_dir)

            ws = GameWorkspace(ws_dir)
            # First extract to inspect exact doc_id, then translate ONLY Map002
            from adapters.registry import create_default_registry
            adapter = create_default_registry().get("rpgmaker_mv_mz")
            extracted_docs = adapter.extract(game_dir, ws)
            map2_doc = next(d for d in extracted_docs if "Map002" in d.doc_id)
            map1_doc = next(d for d in extracted_docs if "Map001" in d.doc_id)

            res_part = run_mode_b(
                ws,
                translator_fn=lambda _s, u: _simple_translate(_extract_anchor_block(u)),
                selected_doc_ids=[map2_doc.doc_id],
                direct_through=True,
                auto_inject=True,
            )
            self.assertTrue(res_part.ok, res_part.message)
            self.assertEqual(res_part.translated_docs, 1)
            self.assertTrue(ws.translated_path(map2_doc).is_file())
            self.assertFalse(ws.translated_path(map1_doc).exists())

            # Circuit breaker on corrupted \V[1]
            ws_broken = GameWorkspace(root / "ws_broken")
            res_brk = run_mode_b(
                ws_broken,
                game_dir=game_dir,
                translator_fn=lambda _s, u: re.sub(r"\\V\[\d+\]", "", _extract_anchor_block(u)),
                direct_through=True,
                auto_inject=True,
            )
            self.assertFalse(res_brk.ok)
            self.assertTrue(res_brk.circuit_broken)
            self.assertEqual(res_brk.outputs, [])
            self.assertTrue(load_pipeline_state(ws_broken)["circuit_broken"])

    def test_05_mcp_server_protocol_and_new_app_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "mv_game"
            ws_dir = root / "ws_mcp"
            data_dir = root / "plugin_data"
            _create_mock_mv_game(game_dir)

            srv = GameLocMcpServer(PLUGIN_ROOT, data_dir)

            # Visibility discipline: still ONLY 2 model-visible tools
            t_list = srv.process_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            tools = t_list["result"]["tools"]
            model_visible = [
                t["name"]
                for t in tools
                if not (t.get("_meta", {}).get("ui", {}).get("visibility") == ["app"])
            ]
            self.assertEqual(model_visible, ["open_gameloc_panel", "gameloc_run"])
            app_names = {t["name"] for t in tools}
            for expected in ("app_pick_folder", "app_api_profiles", "app_style_guides", "app_import_translate_helper", "app_run_proofread"):
                self.assertIn(expected, app_names)

            # Resource HTML contains folder picker & 4 tabs
            r_read = srv.process_message({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": APP_URI}})
            html = r_read["result"]["contents"][0]["text"]
            self.assertIn("btn-pick-game", html)
            self.assertIn("chk-direct-through", html)
            self.assertIn("chk-proofread", html)
            self.assertIn("chk-imp-apis", html)

            # API profile upsert via app tool
            up = srv.process_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "app_api_profiles",
                    "arguments": {
                        "action": "upsert",
                        "profile": {"name": "Main", "base_url": "https://api.test/v1", "model": "m1", "api_key": "sk-1"},
                    },
                },
            })
            self.assertTrue(up["result"]["structuredContent"]["ok"])
            self.assertEqual(up["result"]["structuredContent"]["profile"]["timeout_sec"], 120.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
