from pathlib import Path
import tempfile
import time
import unittest

from core.deployer import deploy_patch, list_backups, rollback_patch
from core.models import ProjectManifest
from core.workspace import GameWorkspace
from mcp_app.mcp_server import GameLocMcpServer


class TestRollbackInitialAndPerSnapshot(unittest.TestCase):
    def _setup_ws_and_game(self, root: Path):
        game_dir = root / "game"
        game_dir.mkdir(parents=True, exist_ok=True)
        (game_dir / "a.bin").write_text("orig-a", encoding="utf-8")
        (game_dir / "b.bin").write_text("orig-b", encoding="utf-8")

        ws_dir = root / "ws"
        ws = GameWorkspace(ws_dir)
        ws.ensure_layout()
        ws.save_manifest(
            ProjectManifest(
                game_dir=str(game_dir),
                adapter_name="lucifen_lpk",
            )
        )
        return ws, game_dir

    def test_rollback_to_initial_unwinds_multi_deploy_chain_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws, game_dir = self._setup_ws_and_game(root)

            # Deploy #1: overwrites a.bin, adds f1.txt
            (ws.patch_output_dir / "a.bin").write_text("v1-a", encoding="utf-8")
            (ws.patch_output_dir / "f1.txt").write_text("added-1", encoding="utf-8")
            d1 = deploy_patch(ws)
            time.sleep(0.02)

            # Deploy #2: overwrites a.bin & b.bin, adds f2.txt
            (ws.patch_output_dir / "a.bin").write_text("v2-a", encoding="utf-8")
            (ws.patch_output_dir / "b.bin").write_text("v2-b", encoding="utf-8")
            (ws.patch_output_dir / "f2.txt").write_text("added-2", encoding="utf-8")
            d2 = deploy_patch(ws)

            self.assertEqual((game_dir / "a.bin").read_text(encoding="utf-8"), "v2-a")
            self.assertEqual((game_dir / "b.bin").read_text(encoding="utf-8"), "v2-b")
            self.assertTrue((game_dir / "f1.txt").is_file())
            self.assertTrue((game_dir / "f2.txt").is_file())

            # One-click restore to initial original game via MCP server
            plugin_root = Path(__file__).resolve().parents[1]
            srv = GameLocMcpServer(plugin_root=plugin_root, data_dir=root / "store")
            res = srv.tool_app_rollback_patch({"workspace": str(ws.root), "to_initial": True})
            self.assertFalse(res.get("isError", False))
            sc = res["structuredContent"]
            self.assertEqual(sc["backup_id"], d1.backup_id)
            self.assertEqual(sc["rolled_back_ids"], [d2.backup_id, d1.backup_id])
            self.assertTrue(sc["to_initial"])

            # Both a.bin and b.bin must be restored to original, and both added files removed
            self.assertEqual((game_dir / "a.bin").read_text(encoding="utf-8"), "orig-a")
            self.assertEqual((game_dir / "b.bin").read_text(encoding="utf-8"), "orig-b")
            self.assertFalse((game_dir / "f1.txt").exists())
            self.assertFalse((game_dir / "f2.txt").exists())

            backups = list_backups(ws)
            self.assertTrue(all(b.get("rolled_back") for b in backups))

    def test_rollback_specific_snapshot_unwinds_only_newer_deploys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws, game_dir = self._setup_ws_and_game(root)

            # Deploy #1
            (ws.patch_output_dir / "a.bin").write_text("v1-a", encoding="utf-8")
            d1 = deploy_patch(ws)
            time.sleep(0.02)

            # Deploy #2
            (ws.patch_output_dir / "a.bin").write_text("v2-a", encoding="utf-8")
            (ws.patch_output_dir / "f2.txt").write_text("added-2", encoding="utf-8")
            d2 = deploy_patch(ws)
            time.sleep(0.02)

            # Deploy #3
            (ws.patch_output_dir / "a.bin").write_text("v3-a", encoding="utf-8")
            (ws.patch_output_dir / "f3.txt").write_text("added-3", encoding="utf-8")
            d3 = deploy_patch(ws)

            # Roll back to d2 snapshot (state right before d2, i.e. after d1)
            rb = rollback_patch(ws, backup_id=d2.backup_id)
            self.assertEqual(rb["backup_id"], d2.backup_id)
            self.assertEqual(rb["rolled_back_ids"], [d3.backup_id, d2.backup_id])
            self.assertEqual((game_dir / "a.bin").read_text(encoding="utf-8"), "v1-a")
            self.assertFalse((game_dir / "f2.txt").exists())
            self.assertFalse((game_dir / "f3.txt").exists())

            # d1 should still NOT be marked rolled_back
            by_id = {b["backup_id"]: b for b in list_backups(ws)}
            self.assertFalse(by_id[d1.backup_id]["rolled_back"])
            self.assertTrue(by_id[d2.backup_id]["rolled_back"])
            self.assertTrue(by_id[d3.backup_id]["rolled_back"])

    def test_panel_html_has_rollback_initial_and_snapshot_buttons(self):
        panel_path = Path(__file__).resolve().parents[1] / "mcp_app" / "panel.html"
        html = panel_path.read_text(encoding="utf-8")
        self.assertIn('id="btn-rollback-initial"', html)
        self.assertIn("还原原版", html)
        self.assertIn("回滚上次", html)
        self.assertIn("backup-rollback-btn", html)
        self.assertIn("to_initial: true", html)


if __name__ == "__main__":
    unittest.main()
