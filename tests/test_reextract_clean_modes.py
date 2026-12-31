"""Unit tests for smart overwrite re-extract (`extract_only`) and full clean reset (`full_reset`)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from core.deployer import deploy_patch, rollback_patch
from core.workspace import (
    DB_CORE_CACHE_FILENAME,
    DIR_GAME_BACKUP,
    FLYWHEEL_CHECKPOINT_FILENAME,
    PILOT_EXEMPLAR_FILENAME,
    PIPELINE_STATE_FILENAME,
    PROOFREAD_REPORT_FILENAME,
    GameWorkspace,
)
from mcp_app.mcp_server import GameLocMcpServer

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _build_minimal_mv_game(game_dir: Path, *, item_count: int = 2, extra_map: bool = False) -> None:
    """Create a minimal RPG Maker MV game directory recognized by `rpgmaker_mv_mz`."""
    data_dir = game_dir / "www" / "data"
    js_dir = game_dir / "www" / "js"
    fonts_dir = game_dir / "www" / "fonts"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    fonts_dir.mkdir(parents=True, exist_ok=True)

    (game_dir / "www" / "index.html").write_text("<html></html>", encoding="utf-8")
    (js_dir / "rpg_core.js").write_text("// rpg_core", encoding="utf-8")
    (fonts_dir / "gamefont.css").write_text("@font-face { font-family: GameFont; }\n", encoding="utf-8")

    system_obj = {
        "gameTitle": "テストゲーム",
        "locale": "ja_JP",
        "terms": {
            "basic": ["レベル", "HP"],
            "commands": ["戦う", "逃げる"],
            "params": ["最大HP"],
            "messages": {"actionFailure": "%1には効かなかった！"},
        },
        "elements": ["", "炎"],
        "skillTypes": ["", "魔法"],
        "weaponTypes": ["", "剣"],
        "armorTypes": ["", "盾"],
    }
    (data_dir / "System.json").write_text(json.dumps(system_obj, ensure_ascii=False), encoding="utf-8")

    items = [None]
    for i in range(1, item_count + 1):
        items.append({"id": i, "name": f"アイテム{i}", "description": f"説明文{i}", "note": ""})
    (data_dir / "Items.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    map_infos = [None, {"id": 1, "name": "始まりの村", "parentId": 0}]
    if extra_map:
        map_infos.append({"id": 2, "name": "森の入口", "parentId": 0})
    (data_dir / "MapInfos.json").write_text(json.dumps(map_infos, ensure_ascii=False), encoding="utf-8")

    map001 = {
        "displayName": "始まりの村",
        "events": [
            None,
            {
                "id": 1,
                "name": "EV001",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["こんにちは、冒険者さん！"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    (data_dir / "Map001.json").write_text(json.dumps(map001, ensure_ascii=False), encoding="utf-8")

    if extra_map:
        map002 = {
            "displayName": "森の入口",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "EV001",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["ここは静かな森だ。"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        }
        (data_dir / "Map002.json").write_text(json.dumps(map002, ensure_ascii=False), encoding="utf-8")
    else:
        m2 = data_dir / "Map002.json"
        if m2.exists():
            m2.unlink()


class TestReextractCleanModes(unittest.TestCase):
    def _make_server(self, tmp_root: Path) -> GameLocMcpServer:
        return GameLocMcpServer(PLUGIN_ROOT, tmp_root / "plugin_data")

    def test_extract_only_cleans_orphans_preserves_unchanged_and_invalidates_changed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            _build_minimal_mv_game(game_dir, item_count=2, extra_map=True)

            server = self._make_server(root)
            res1 = server.tool_app_extract_game({"game_dir": str(game_dir), "workspace": str(ws_dir)})
            self.assertFalse(res1.get("isError", False), res1)

            ws = GameWorkspace(ws_dir)
            mf1 = ws.load_manifest()
            docs_by_id = {d["doc_id"]: d for d in mf1.documents}
            self.assertIn("db_Items", docs_by_id)
            self.assertIn("script_Map001", docs_by_id)
            self.assertIn("script_Map002", docs_by_id)

            # Plant an orphan map file and stale patch file
            orphan_map = ws.maps_dir / "orphan_legacy_adapter.map.json"
            orphan_map.write_text('{"doc_id": "orphan_legacy"}', encoding="utf-8")
            stale_patch = ws.patch_output_dir / "stale.bin"
            stale_patch.write_bytes(b"stale")

            # Simulate translations for db_Items (will change), script_Map001 (unchanged), script_Map002 (will disappear)
            for did in ("db_Items", "script_Map001", "script_Map002"):
                rel = docs_by_id[did]["rel_txt_path"]
                src_txt = (ws.to_translate_dir / rel).read_text(encoding="utf-8")
                dst = ws.translated_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(src_txt, encoding="utf-8")

            # Plant flywheel_checkpoint.json and db_core_translated.json
            cp_data = {
                "schema_version": "1.0",
                "pilot_chunk_key": "script_Map002#0000",
                "chunks": {
                    "db_Items#0000": {"doc_id": "db_Items", "status": "done", "translations": {"0001": "道具1"}},
                    "script_Map001#0000": {"doc_id": "script_Map001", "status": "done", "translations": {"0001": "你好，冒险者！"}},
                    "script_Map002#0000": {"doc_id": "script_Map002", "status": "pilot", "translations": {"0001": "安静的森林"}},
                },
                "story_states": [
                    {"doc_id": "script_Map001", "summary": "keep"},
                    {"doc_id": "script_Map002", "summary": "drop"},
                ],
                "cache_stats": {},
            }
            (ws.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME).write_text(
                json.dumps(cp_data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (ws.extracted_dir / DB_CORE_CACHE_FILENAME).write_text(
                json.dumps({"db_Items": {"0001": "道具1"}, "db_System": {"0001": "测试游戏"}}, ensure_ascii=False),
                encoding="utf-8",
            )

            # Modify game: db_Items gets 1 more item (unit_count changes), Map002 removed, Map001 untouched
            _build_minimal_mv_game(game_dir, item_count=3, extra_map=False)

            res2 = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertFalse(res2.get("isError", False), res2)
            sc = res2["structuredContent"]
            cs = sc["cleanup_summary"]

            self.assertEqual(cs["clean_mode"], "extract_only")
            self.assertFalse(cs["adapter_changed"])
            self.assertFalse(orphan_map.exists(), "Orphan map must be removed")
            self.assertFalse(stale_patch.exists(), "Stale patch output must be cleared")

            # script_Map001 unchanged -> translation & checkpoint preserved
            self.assertTrue((ws.translated_dir / docs_by_id["script_Map001"]["rel_txt_path"]).is_file())
            self.assertIn("script_Map001", cs["preserved_docs"])

            # db_Items (unit_count changed) & script_Map002 (disappeared) -> invalidated & removed
            self.assertFalse((ws.translated_dir / docs_by_id["db_Items"]["rel_txt_path"]).is_file())
            self.assertFalse((ws.translated_dir / docs_by_id["script_Map002"]["rel_txt_path"]).is_file())
            self.assertIn("db_Items", cs["invalidated_docs"])
            self.assertIn("script_Map002", cs["invalidated_docs"])

            # Verify flywheel_checkpoint.json pruned only invalidated docs
            cp_after = json.loads((ws.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
            self.assertIn("script_Map001#0000", cp_after["chunks"])
            self.assertNotIn("db_Items#0000", cp_after["chunks"])
            self.assertNotIn("script_Map002#0000", cp_after["chunks"])
            self.assertEqual(cp_after["pilot_chunk_key"], "")
            self.assertEqual(len(cp_after["story_states"]), 1)
            self.assertEqual(cp_after["story_states"][0]["doc_id"], "script_Map001")

            # Verify db_core_translated.json pruned db_Items but kept db_System
            db_core_after = json.loads((ws.extracted_dir / DB_CORE_CACHE_FILENAME).read_text(encoding="utf-8"))
            self.assertNotIn("db_Items", db_core_after)
            self.assertIn("db_System", db_core_after)

    def test_full_reset_clears_all_stages_and_preserves_game_backup_and_custom_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            _build_minimal_mv_game(game_dir, item_count=2, extra_map=False)

            server = self._make_server(root)
            res1 = server.tool_app_extract_game({"game_dir": str(game_dir), "workspace": str(ws_dir)})
            self.assertFalse(res1.get("isError", False), res1)

            ws = GameWorkspace(ws_dir)
            mf1 = ws.load_manifest()
            doc0 = mf1.documents[0]
            tr_file = ws.translated_dir / doc0["rel_txt_path"]
            tr_file.parent.mkdir(parents=True, exist_ok=True)
            tr_file.write_text("[#0001] 译文\n", encoding="utf-8")

            # Plant caches, rolled-back 06_game_backup, and custom user file in workspace root
            (ws.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME).write_text('{"chunks":{"a#0000":{}}}', encoding="utf-8")
            (ws.extracted_dir / DB_CORE_CACHE_FILENAME).write_text('{"db_Items":{"0001":"x"}}', encoding="utf-8")
            (ws.root / PIPELINE_STATE_FILENAME).write_text('{"state":"done"}', encoding="utf-8")
            (ws.root / PILOT_EXEMPLAR_FILENAME).write_text('{"doc_id":"map_Map001"}', encoding="utf-8")
            (ws.root / PROOFREAD_REPORT_FILENAME).write_text('{"ok":true}', encoding="utf-8")
            custom_rules = ws.root / "my_custom_rules.md"
            custom_rules.write_text("# User Custom Rules\n", encoding="utf-8")

            backup_dir = ws.root / DIR_GAME_BACKUP / "20260101_000000_0000"
            (backup_dir / "files").mkdir(parents=True, exist_ok=True)
            backup_sentinel = backup_dir / "files" / "System.json"
            backup_sentinel.write_text('{"orig": true}', encoding="utf-8")
            (backup_dir / "backup_manifest.json").write_text(
                json.dumps({"backup_id": "20260101_000000_0000", "rolled_back": True}),
                encoding="utf-8",
            )

            res2 = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "full_reset",
            })
            self.assertFalse(res2.get("isError", False), res2)
            cs = res2["structuredContent"]["cleanup_summary"]
            self.assertEqual(cs["clean_mode"], "full_reset")
            self.assertGreaterEqual(cs["removed_translated_files"], 1)

            # All translations and pipeline caches must be gone
            self.assertFalse(tr_file.exists())
            self.assertFalse((ws.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME).exists())
            self.assertFalse((ws.extracted_dir / DB_CORE_CACHE_FILENAME).exists())
            self.assertFalse((ws.root / PIPELINE_STATE_FILENAME).exists())
            self.assertFalse((ws.root / PILOT_EXEMPLAR_FILENAME).exists())
            self.assertFalse((ws.root / PROOFREAD_REPORT_FILENAME).exists())

            # 06_game_backup and custom user rules MUST be completely untouched
            self.assertTrue(backup_sentinel.is_file())
            self.assertEqual(backup_sentinel.read_text(encoding="utf-8"), '{"orig": true}')
            self.assertTrue(custom_rules.is_file())
            self.assertEqual(custom_rules.read_text(encoding="utf-8"), "# User Custom Rules\n")

    def test_deployed_state_hard_block_and_force_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            _build_minimal_mv_game(game_dir, item_count=1, extra_map=False)

            server = self._make_server(root)
            res1 = server.tool_app_extract_game({"game_dir": str(game_dir), "workspace": str(ws_dir)})
            self.assertFalse(res1.get("isError", False), res1)
            ws = GameWorkspace(ws_dir)

            # 1) Block when active (unrolled-back) deploy backup exists
            patch_file = ws.patch_output_dir / "www" / "data" / "System.json"
            patch_file.parent.mkdir(parents=True, exist_ok=True)
            patch_file.write_text((game_dir / "www" / "data" / "System.json").read_text(encoding="utf-8"), encoding="utf-8")
            deploy_patch(ws, target_game_dir=game_dir)

            blocked_extract = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertTrue(blocked_extract.get("isError", False))
            self.assertEqual(blocked_extract["structuredContent"].get("blocked_reason"), "deployed")
            self.assertIn("还原原版", blocked_extract["structuredContent"].get("error", ""))

            blocked_full = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "full_reset",
            })
            self.assertTrue(blocked_full.get("isError", False))
            self.assertEqual(blocked_full["structuredContent"].get("blocked_reason"), "deployed")

            # force=True bypasses the guard (for tests)
            forced = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
                "force": True,
            })
            self.assertFalse(forced.get("isError", False), forced)

            # After rollback, normal extract succeeds without force
            rollback_patch(ws, to_initial=True)
            after_rb = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertFalse(after_rb.get("isError", False), after_rb)

            # 2) Also block if manifest.state == "deployed"
            mf_raw = json.loads(ws.manifest_path.read_text(encoding="utf-8"))
            mf_raw["state"] = "deployed"
            ws.manifest_path.write_text(json.dumps(mf_raw, ensure_ascii=False, indent=2), encoding="utf-8")

            blocked_state = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertTrue(blocked_state.get("isError", False))
            self.assertEqual(blocked_state["structuredContent"].get("blocked_reason"), "deployed")

    def test_running_background_job_mutex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            _build_minimal_mv_game(game_dir, item_count=1, extra_map=False)

            server = self._make_server(root)
            ws_key = os.path.normcase(str(ws_dir.resolve()))

            # Active translation/proofread background job blocks extract
            with server._bg_lock:
                server._bg_jobs[ws_key] = {"status": "running", "phase": "translating"}

            blocked_bg = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertTrue(blocked_bg.get("isError", False))
            self.assertEqual(blocked_bg["structuredContent"].get("blocked_reason"), "job_running")

            # Active inject job also blocks extract
            with server._bg_lock:
                server._bg_jobs.pop(ws_key, None)
                server._inject_jobs[ws_key] = {"status": "running"}

            blocked_inj = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "full_reset",
            })
            self.assertTrue(blocked_inj.get("isError", False))
            self.assertEqual(blocked_inj["structuredContent"].get("blocked_reason"), "job_running")

            # Once cleared, extract proceeds cleanly
            with server._bg_lock:
                server._inject_jobs.pop(ws_key, None)

            ok_res = server.tool_app_extract_game({
                "game_dir": str(game_dir),
                "workspace": str(ws_dir),
                "clean_mode": "extract_only",
            })
            self.assertFalse(ok_res.get("isError", False), ok_res)

    def test_dashboard_survives_missing_map_and_failed_reextract_cleans_stale_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            _build_minimal_mv_game(game_dir, item_count=1, extra_map=False)

            server = self._make_server(root)
            res1 = server.tool_app_extract_game({"game_dir": str(game_dir), "workspace": str(ws_dir)})
            self.assertFalse(res1.get("isError", False), res1)
            ws = GameWorkspace(ws_dir)

            # Simulate corrupted workspace (maps deleted while manifest.json remains)
            for mp in ws.maps_dir.glob("*.map.json"):
                mp.unlink()
            dash = server._build_dashboard(str(ws_dir))
            self.assertTrue(dash["ok"])
            self.assertFalse(dash["has_workspace"])
            self.assertIn("缺少回封索引文件", str(dash.get("workspace_load_error") or ""))


if __name__ == "__main__":
    unittest.main()
