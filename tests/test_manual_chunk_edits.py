import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.ir_codec import parse_anchored_text
from core.models import DocumentIR, ProjectManifest, TextUnit
from core.workspace import GameWorkspace
from mcp_app.mcp_server import GameLocMcpServer
from pipeline.flywheel import ChunkTask, FlywheelCheckpoint, make_chunk_key


def _make_sample_workspace(root: Path) -> tuple[GameWorkspace, DocumentIR, DocumentIR, DocumentIR]:
    ws = GameWorkspace(root)
    ws.ensure_layout()
    manifest = ProjectManifest(
        project_name="TestGame",
        game_dir=str(root / "game"),
        adapter_name="bgi_native",
        engine_family="adv",
        encoding="utf-8",
    )
    ws.save_manifest(manifest)

    doc_large = DocumentIR(
        doc_id="script_ch01",
        doc_kind="script",
        rel_txt_path="scripts/ch01.txt",
        source_file="ch01.ks",
        encoding="utf-8",
        token_profile="rpg",
        units=[
            TextUnit(uid="0001", source="おはよう[n1]勇者\\V[1]", speaker="アリス"),
            TextUnit(uid="0002", source="今日はいい天気だね。", speaker="アリス"),
            TextUnit(uid="0003", source="出発しよう！"),
        ],
    )
    doc_small = DocumentIR(
        doc_id="script_map001",
        doc_kind="script",
        rel_txt_path="scripts/map001.txt",
        source_file="map001.ks",
        encoding="utf-8",
        token_profile="adv",
        units=[TextUnit(uid="0101", source="小さな看板だ。")],
    )
    doc_db = DocumentIR(
        doc_id="db_items",
        doc_kind="database",
        rel_txt_path="database/items.txt",
        source_file="items.json",
        encoding="utf-8",
        token_profile="rpg",
        units=[TextUnit(uid="0201", source="回復薬", field_name="name")],
    )
    for d in (doc_large, doc_small, doc_db):
        ws.save_document_map(d)
    manifest.documents = [
        {"doc_id": d.doc_id, "doc_kind": d.doc_kind, "rel_txt_path": d.rel_txt_path, "unit_count": len(d.units)}
        for d in (doc_large, doc_small, doc_db)
    ]
    ws.save_manifest(manifest)
    return ws, doc_large, doc_small, doc_db


class ManualChunkEditsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws, self.doc_large, self.doc_small, self.doc_db = _make_sample_workspace(self.root)
        self.cp = FlywheelCheckpoint.load(self.ws)
        self.ck_large = make_chunk_key(self.doc_large.doc_id, 1)
        self.ck_small = make_chunk_key(self.doc_small.doc_id, 1)
        self.ck_db = make_chunk_key(self.doc_db.doc_id, 1)
        self.cp.register_chunks(
            [
                ChunkTask(
                    chunk_key=self.ck_large,
                    doc=self.doc_large,
                    chunk_index=1,
                    chunk_total=1,
                    units=self.doc_large.units,
                    char_count=1500,
                    target_encoding="utf-8",
                    pool="large",
                ),
                ChunkTask(
                    chunk_key=self.ck_small,
                    doc=self.doc_small,
                    chunk_index=1,
                    chunk_total=1,
                    units=self.doc_small.units,
                    char_count=80,
                    target_encoding="utf-8",
                    is_tiny_doc=True,
                    pool="small",
                ),
                ChunkTask(
                    chunk_key=self.ck_db,
                    doc=self.doc_db,
                    chunk_index=1,
                    chunk_total=1,
                    units=self.doc_db.units,
                    char_count=50,
                    target_encoding="utf-8",
                    pool="database",
                ),
            ]
        )
        self.cp.mark_done(
            self.ck_large,
            {
                "0001": "早安[n1]勇者\\V[1]",
                "0002": "今天天气真好呢。",
                "0003": "出发吧！",
            },
            lane_id=1,
            epoch_id=1,
            model="test-model",
        )
        self.cp.mark_done(
            self.ck_small,
            {"0101": "一块小木牌。"},
            lane_id=1,
            epoch_id=1,
            model="test-model",
        )
        self.cp.mark_done(
            self.ck_db,
            {"0201": "恢复药"},
            lane_id=1,
            epoch_id=1,
            model="test-model",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_apply_and_revert_manual_edits_and_flag_convergence(self):
        # Seed a proofread flag on 0002
        self.cp.mark_proofread_flagged(
            self.ck_large,
            flagged_items=[{"uid": "0002", "issue": "语气生硬", "suggested": "今天天气不错呀。"}],
        )
        self.assertEqual(self.cp.get_proofread_status(self.ck_large), "flagged")

        # No-op edit should be skipped
        res0 = self.cp.apply_manual_edits(self.ck_large, {"0002": "今天天气真好呢。"})
        self.assertEqual(res0["skipped"], ["0002"])
        self.assertEqual(res0["manual_fixes"], 0)
        self.assertEqual(self.cp.get_proofread_status(self.ck_large), "flagged")

        # Apply edit on 0002 -> clears flag and converges status to passed
        res1 = self.cp.apply_manual_edits(self.ck_large, {"0002": "今天天气真不错呀。"}, source="inline")
        self.assertEqual(res1["applied"], ["0002"])
        self.assertEqual(res1["cleared_flags"], ["0002"])
        self.assertEqual(res1["proofread_status"], "passed")
        self.assertEqual(res1["manual_fixes"], 1)

        # Second edit on 0002 preserves original `before`
        res2 = self.cp.apply_manual_edits(self.ck_large, {"0002": "今天真是好天气呢！"}, source="external_import")
        self.assertEqual(res2["applied"], ["0002"])
        ov = self.cp.get_manual_overrides(self.ck_large)["0002"]
        self.assertEqual(ov["before"], "今天天气真好呢。")
        self.assertEqual(ov["after"], "今天真是好天气呢！")
        self.assertEqual(ov["source"], "external_import")
        self.assertTrue(ov["locked"])

        # Editing back to original `before` auto-removes manual override
        res3 = self.cp.apply_manual_edits(self.ck_large, {"0002": "今天天气真好呢。"})
        self.assertEqual(res3["reverted"], ["0002"])
        self.assertEqual(res3["manual_fixes"], 0)
        self.assertEqual(self.cp.get_manual_overrides(self.ck_large), {})

        # Edit two UIDs then revert one, then revert all
        self.cp.apply_manual_edits(self.ck_large, {"0002": "改2", "0003": "改3"})
        self.assertEqual(self.cp.data["chunks"][self.ck_large]["manual_fixes"], 2)
        rv1 = self.cp.revert_manual_edit(self.ck_large, uid="0002")
        self.assertEqual(rv1["reverted"], ["0002"])
        self.assertEqual(rv1["manual_fixes"], 1)
        self.assertEqual(self.cp.get_chunk_translations(self.ck_large)["0002"], "今天天气真好呢。")

        rv_all = self.cp.revert_manual_edit(self.ck_large, uid=None)
        self.assertEqual(rv_all["reverted"], ["0003"])
        self.assertEqual(rv_all["manual_fixes"], 0)
        self.assertEqual(self.cp.get_chunk_translations(self.ck_large)["0003"], "出发吧！")

    def test_proofread_write_protection_for_locked_manual_uids(self):
        self.cp.apply_manual_edits(self.ck_large, {"0002": "人工锁定译文"})

        # Stage 1 single-chunk flag on locked UID only -> auto-converges to passed
        self.cp.mark_proofread_flagged(
            self.ck_large,
            flagged_items=[{"uid": "0002", "issue": "挑刺", "suggested": "AI建议"}],
        )
        self.assertEqual(self.cp.get_proofread_status(self.ck_large), "passed")
        self.assertEqual(self.cp.get_proofread_flags(self.ck_large), [])

        # Stage 1 batch settle with 1 locked + 1 unlocked -> only unlocked remains
        self.cp.mark_proofread_batch_settled(
            [
                {
                    "chunk_key": self.ck_large,
                    "status": "flagged",
                    "flagged_items": [
                        {"uid": "0002", "issue": "挑刺锁定", "suggested": "AI1"},
                        {"uid": "0003", "issue": "挑刺未锁", "suggested": "AI2"},
                    ],
                }
            ]
        )
        self.assertEqual(self.cp.get_proofread_status(self.ck_large), "flagged")
        self.assertEqual([f["uid"] for f in self.cp.get_proofread_flags(self.ck_large)], ["0003"])

        # Stage 2 mark_proofread_done tries to overwrite locked 0002 + unlocked 0003
        self.cp.mark_proofread_done(
            self.ck_large,
            fixes=2,
            changes=[
                {"uid": "0002", "before": "人工锁定译文", "after": "AI覆盖"},
                {"uid": "0003", "before": "出发吧！", "after": "我们出发吧！"},
            ],
            updated_translations={"0002": "AI覆盖", "0003": "我们出发吧！"},
        )
        tr = self.cp.get_chunk_translations(self.ck_large)
        self.assertEqual(tr["0002"], "人工锁定译文")
        self.assertEqual(tr["0003"], "我们出发吧！")
        entry = self.cp.data["chunks"][self.ck_large]
        self.assertEqual(entry["proofread_fixes"], 1)
        self.assertEqual([c["uid"] for c in entry["proofread_changes"]], ["0003"])

        # Stage 2 batch settle with ONLY locked UID -> skips and becomes passed (0 fixes)
        self.cp.mark_proofread_batch_settled(
            [
                {
                    "chunk_key": self.ck_large,
                    "status": "fixed",
                    "fixes": 1,
                    "changes": [{"uid": "0002", "before": "人工锁定译文", "after": "AI二次覆盖"}],
                    "updated_translations": {"0002": "AI二次覆盖"},
                }
            ]
        )
        self.assertEqual(self.cp.get_chunk_translations(self.ck_large)["0002"], "人工锁定译文")
        self.assertEqual(self.cp.get_proofread_status(self.ck_large), "passed")
        self.assertEqual(self.cp.data["chunks"][self.ck_large]["proofread_fixes"], 0)

    def test_mark_done_preserve_vs_overwrite_manual(self):
        self.cp.apply_manual_edits(self.ck_large, {"0002": "人工锁定句"})

        # preserve_manual=True keeps locked 0002 while updating 0001 and 0003
        self.cp.mark_done(
            self.ck_large,
            {"0001": "新1", "0002": "新2", "0003": "新3"},
            lane_id=1,
            epoch_id=2,
            preserve_manual=True,
        )
        tr = self.cp.get_chunk_translations(self.ck_large)
        self.assertEqual(tr["0001"], "新1")
        self.assertEqual(tr["0002"], "人工锁定句")
        self.assertEqual(tr["0003"], "新3")
        self.assertEqual(self.cp.data["chunks"][self.ck_large]["manual_fixes"], 1)

        # preserve_manual=False overwrites everything and clears manual_overrides
        self.cp.mark_done(
            self.ck_large,
            {"0001": "覆1", "0002": "覆2", "0003": "覆3"},
            lane_id=1,
            epoch_id=3,
            preserve_manual=False,
        )
        tr2 = self.cp.get_chunk_translations(self.ck_large)
        self.assertEqual(tr2["0002"], "覆2")
        self.assertEqual(self.cp.data["chunks"][self.ck_large]["manual_fixes"], 0)
        self.assertEqual(self.cp.get_manual_overrides(self.ck_large), {})

    def test_legacy_checkpoint_without_manual_fields_compatible(self):
        # Strip manual_overrides & manual_fixes from disk JSON to simulate old workspace
        raw = json.loads(self.cp.path.read_text(encoding="utf-8"))
        for entry in raw["chunks"].values():
            entry.pop("manual_overrides", None)
            entry.pop("manual_fixes", None)
        self.cp.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        srv = GameLocMcpServer(Path(__file__).resolve().parent.parent, self.root / "mcp_data")
        m_res = srv.tool_app_flywheel_matrix(
            {"action": "get_matrix", "workspace": str(self.ws.root), "show_all": True}
        )["structuredContent"]
        self.assertTrue(m_res["ok"])
        self.assertEqual(m_res["script_matrix"]["large_counts"]["manual"], 0)
        self.assertEqual(m_res["db_matrix"]["counts"]["manual"], 0)

        c_res = srv.tool_app_flywheel_matrix(
            {"action": "get_chunk", "workspace": str(self.ws.root), "chunk_key": self.ck_large}
        )["structuredContent"]
        self.assertTrue(c_res["ok"])
        self.assertEqual(c_res["chunk"]["manual_fixes"], 0)
        self.assertEqual(c_res["chunk"]["manual_changes"], [])
        self.assertIn("原文：[#0001]", c_res["chunk"]["export_paired_text"])
        self.assertIn("译文：[#0001]", c_res["chunk"]["export_paired_text"])
        self.assertFalse(c_res["pairs"][0]["manual_edited"])

    def test_mcp_save_revert_filter_and_import_chunk_text(self):
        srv = GameLocMcpServer(Path(__file__).resolve().parent.parent, self.root / "mcp_data")

        # 1) save_manual_edit flushes 04_translated/<doc>.txt
        sv = srv.tool_app_flywheel_matrix(
            {
                "action": "save_manual_edit",
                "workspace": str(self.ws.root),
                "chunk_key": self.ck_large,
                "uid": "0002",
                "target": "今天天气格外好呢。",
            }
        )["structuredContent"]
        self.assertTrue(sv["ok"])
        self.assertTrue(sv["flushed_translated"])
        self.assertEqual(sv["manual_fixes"], 1)
        t_path = self.ws.translated_path(self.doc_large)
        self.assertTrue(t_path.is_file())
        parsed_disk = parse_anchored_text(t_path.read_text(encoding="utf-8"))
        self.assertIn("今天天气格外好呢。", parsed_disk.entries["0002"])

        # 2) get_matrix mutually exclusive manual filter
        m_man = srv.tool_app_flywheel_matrix(
            {
                "action": "get_matrix",
                "workspace": str(self.ws.root),
                "show_all": True,
                "only_manual": True,
                "small_only_manual": True,
            }
        )["structuredContent"]
        self.assertEqual(m_man["script_matrix"]["large_counts"]["manual"], 1)
        self.assertEqual(len(m_man["script_matrix"]["large_chunks"]), 1)
        self.assertEqual(m_man["script_matrix"]["large_chunks"][0]["manual_fixes"], 1)
        self.assertEqual(m_man["script_matrix"]["small_counts"]["manual"], 0)
        self.assertEqual(len(m_man["script_matrix"]["small_chunks"]), 0)

        # 3) import_chunk_text dry_run with paired format + missing UID + control token warning
        paired_import = (
            "原文：[#0001] 【アリス】おはよう[n1]勇者\\V[1]\n"
            "译文：[#0001] 【アリス】早安勇者\n\n"
            "原文：[#0002] 【アリス】今日はいい天気だね。\n"
            "译文：[#0002] 【アリス】今天天气格外好呢。\n\n"
            "原文：[#9999] extra\n"
            "译文：[#9999] 多余条目"
        )
        dry = srv.tool_app_flywheel_matrix(
            {
                "action": "import_chunk_text",
                "workspace": str(self.ws.root),
                "chunk_key": self.ck_large,
                "raw_text": paired_import,
                "dry_run": True,
            }
        )["structuredContent"]
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        # 0002 unchanged -> only 0001 in diffs
        self.assertEqual(dry["changed_count"], 1)
        self.assertEqual(dry["diffs"][0]["uid"], "0001")
        self.assertTrue(len(dry["diffs"][0]["tag_warnings"]) >= 1)
        self.assertEqual(dry["missing_uids"], ["0003"])
        self.assertEqual(dry["extra_uids"], ["9999"])
        # Dry run did NOT modify checkpoint
        self.assertEqual(FlywheelCheckpoint.load(self.ws).data["chunks"][self.ck_large]["manual_fixes"], 1)

        # 4) import_chunk_text apply with pure [#uid] format
        pure_import = (
            "[#0001] 【アリス】早安[n1]勇者\\V[1]\n"
            "[#0002] 【アリス】今天天气格外好呢。\n"
            "[#0003] 马上出发吧！"
        )
        imp = srv.tool_app_flywheel_matrix(
            {
                "action": "import_chunk_text",
                "workspace": str(self.ws.root),
                "chunk_key": self.ck_large,
                "raw_text": pure_import,
                "dry_run": False,
            }
        )["structuredContent"]
        self.assertTrue(imp["ok"])
        self.assertEqual(imp["applied"], ["0003"])
        self.assertEqual(imp["manual_fixes"], 2)
        cp_reloaded = FlywheelCheckpoint.load(self.ws)
        self.assertEqual(cp_reloaded.get_manual_overrides(self.ck_large)["0003"]["source"], "external_import")
        parsed_disk2 = parse_anchored_text(t_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed_disk2.entries["0003"], "马上出发吧！")

        # 5) revert_manual_edit via MCP
        rv = srv.tool_app_flywheel_matrix(
            {
                "action": "revert_manual_edit",
                "workspace": str(self.ws.root),
                "chunk_key": self.ck_large,
                "uid": "0003",
            }
        )["structuredContent"]
        self.assertTrue(rv["ok"])
        self.assertEqual(rv["reverted"], ["0003"])
        self.assertEqual(rv["manual_fixes"], 1)

    def test_mcp_retranslate_chunk_manual_policy_preserve_and_overwrite(self):
        srv = GameLocMcpServer(Path(__file__).resolve().parent.parent, self.root / "mcp_data")
        srv.tool_app_flywheel_matrix(
            {
                "action": "save_manual_edit",
                "workspace": str(self.ws.root),
                "chunk_key": self.ck_large,
                "uid": "0002",
                "target": "手工锁定句子",
            }
        )
        fake_profile = SimpleNamespace(
            profile_id="fake-main",
            name="Fake",
            base_url="http://127.0.0.1:9999/v1",
            api_key="sk-test",
            model="fake-model",
            enabled=True,
            is_ready=True,
        )
        with mock.patch.object(srv.store, "get_api_profile", return_value=fake_profile), \
             mock.patch.object(srv, "_find_disabled_api_error", return_value=""), \
             mock.patch("mcp_app.mcp_server.make_api_translator", return_value=lambda s, u: ""), \
             mock.patch(
                 "mcp_app.mcp_server._translate_single_chunk",
                 return_value=(True, {"0001": "重翻1", "0002": "重翻2", "0003": "重翻3"}, ""),
             ):
            # Preserve policy keeps 0002 locked
            r1 = srv.tool_app_flywheel_matrix(
                {
                    "action": "retranslate_chunk",
                    "workspace": str(self.ws.root),
                    "chunk_key": self.ck_large,
                    "manual_policy": "preserve",
                }
            )["structuredContent"]
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["manual_policy"], "preserve")
            cp1 = FlywheelCheckpoint.load(self.ws)
            self.assertEqual(cp1.get_chunk_translations(self.ck_large)["0002"], "手工锁定句子")
            self.assertEqual(cp1.get_chunk_translations(self.ck_large)["0001"], "重翻1")
            self.assertEqual(cp1.data["chunks"][self.ck_large]["manual_fixes"], 1)

            # Overwrite policy replaces 0002 and clears manual_overrides
            r2 = srv.tool_app_flywheel_matrix(
                {
                    "action": "retranslate_chunk",
                    "workspace": str(self.ws.root),
                    "chunk_key": self.ck_large,
                    "manual_policy": "overwrite",
                }
            )["structuredContent"]
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["manual_policy"], "overwrite")
            cp2 = FlywheelCheckpoint.load(self.ws)
            self.assertEqual(cp2.get_chunk_translations(self.ck_large)["0002"], "重翻2")
            self.assertEqual(cp2.data["chunks"][self.ck_large]["manual_fixes"], 0)


if __name__ == "__main__":
    unittest.main()
