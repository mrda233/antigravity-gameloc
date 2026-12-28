from pathlib import Path
import tempfile
import unittest

from mcp_app.mcp_server import GameLocMcpServer
from pipeline.store import GameLocStore


class TestApiRoleFilterAndDisabledGuard(unittest.TestCase):
    def test_store_review_role_default_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = GameLocStore(Path(tmp))
            res = store.upsert_api_profile(
                {
                    "id": "api_rev",
                    "name": "终审专用节点",
                    "model": "deepseek-v4.1-flash",
                    "base_url": "https://example.com/v1",
                    "api_key": "sk-test",
                    "roles": ["critique", "review"],
                    "set_default_review": True,
                }
            )
            self.assertEqual(res["roles"], ["critique", "review"])
            self.assertEqual(store.list_api_profiles()["default_review_id"], "api_rev")
            self.assertEqual(store.get_api_profile_status("api_rev"), (True, "终审专用节点"))

            store.toggle_api_profile("api_rev", False)
            self.assertEqual(store.get_api_profile_status("api_rev"), (False, "终审专用节点"))
            self.assertEqual(store.get_api_profile_status("non_existent"), (True, ""))

            listed = store.set_default_roles(review_id="")
            self.assertEqual(listed["default_review_id"], "")

            store.set_default_roles(review_id="api_rev")
            self.assertEqual(store.list_api_profiles()["default_review_id"], "api_rev")
            after_del = store.delete_api_profile("api_rev")
            self.assertEqual(after_del["default_review_id"], "")

    def test_mcp_server_blocks_disabled_models_in_pipeline_and_proofread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_dir = root / "ws"
            ws_dir.mkdir(parents=True, exist_ok=True)

            plugin_root = Path(__file__).resolve().parents[1]
            srv = GameLocMcpServer(plugin_root=plugin_root, data_dir=root / "store")
            srv.store.upsert_api_profile(
                {
                    "id": "api_main",
                    "name": "主力节点",
                    "model": "main-model",
                    "base_url": "https://example.com/v1",
                    "api_key": "sk-main",
                    "roles": ["main"],
                    "set_default_main": True,
                }
            )
            srv.store.upsert_api_profile(
                {
                    "id": "api_rev_off",
                    "name": "昂贵审核节点",
                    "model": "ds-v4-pro",
                    "base_url": "https://example.com/v1",
                    "api_key": "sk-rev",
                    "roles": ["review"],
                    "set_default_review": True,
                }
            )
            srv.store.toggle_api_profile("api_rev_off", False)

            # set_defaults supports default_review_id
            r_def = srv.tool_app_api_profiles({"action": "set_defaults", "default_review_id": "api_rev_off"})
            self.assertFalse(r_def.get("isError", False))
            self.assertEqual(r_def["structuredContent"]["api_profiles"]["default_review_id"], "api_rev_off")

            # Pipeline B with proofread enabled must block disabled review model
            r_pipe = srv.tool_app_run_pipeline_b(
                {
                    "workspace": str(ws_dir),
                    "main_api_id": "api_main",
                    "review_api_id": "api_rev_off",
                    "enable_proofread": True,
                }
            )
            self.assertTrue(r_pipe.get("isError"))
            self.assertIn("模型已禁用", r_pipe["structuredContent"]["error"])
            self.assertIn("昂贵审核节点", r_pipe["structuredContent"]["error"])

            # Proofread endpoint must block disabled review model
            r_pr = srv.tool_app_run_proofread(
                {
                    "workspace": str(ws_dir),
                    "critique_api_id": "api_main",
                    "review_api_id": "api_rev_off",
                }
            )
            self.assertTrue(r_pr.get("isError"))
            self.assertIn("模型已禁用", r_pr["structuredContent"]["error"])
            self.assertIn("校对审核", r_pr["structuredContent"]["error"])

            # Disabling main model blocks pipeline B even when proofread is off
            srv.store.toggle_api_profile("api_main", False)
            r_main_off = srv.tool_app_run_pipeline_b(
                {
                    "workspace": str(ws_dir),
                    "main_api_id": "api_main",
                    "enable_proofread": False,
                }
            )
            self.assertTrue(r_main_off.get("isError"))
            self.assertIn("模型已禁用", r_main_off["structuredContent"]["error"])
            self.assertIn("主力模型", r_main_off["structuredContent"]["error"])

    def test_panel_html_has_review_role_filter_and_disabled_guard(self):
        panel_path = Path(__file__).resolve().parents[1] / "mcp_app" / "panel.html"
        html = panel_path.read_text(encoding="utf-8")
        self.assertIn('id="ed-role-review"', html)
        self.assertIn('id="ed-def-review"', html)
        self.assertIn("默认校对审核", html)
        self.assertIn("set_default_review", html)
        self.assertIn("default_review_id", html)
        self.assertIn('fillStageSelect(selReview, curReview, "（跟随领航）", "review")', html)
        self.assertIn("if (!hasRole(p, roleFilter)) return false;", html)
        self.assertIn("function validateSelectedModelsEnabled(rolesToCheck)", html)
        self.assertIn("模型已禁用（", html)


if __name__ == "__main__":
    unittest.main()
