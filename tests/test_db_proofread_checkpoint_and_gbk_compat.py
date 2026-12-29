"""Regression tests for:
1. GBK target-encoding compatibility sanitization in core.validator (CP932-only symbols like ∃ / ♪ / ♡).
2. Preserving database proofread_status across run_mode_b's pilot gate & story flywheel (shared checkpoint).
3. Halting before story translation if database proofread/review fails.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import List

from core.ir_codec import format_anchored_text
from core.models import DocumentIR, ProjectManifest, TextUnit
from core.validator import sanitize_for_target_encoding, validate_document
from core.workspace import GameWorkspace
from pipeline.flywheel import FlywheelCheckpoint
from pipeline.runner import run_mode_b


class TestDbProofreadCheckpointAndGbkCompat(unittest.TestCase):
    def _make_mini_workspace(self, root: Path) -> GameWorkspace:
        ws = GameWorkspace(root)
        ws.ensure_layout()

        db_doc = DocumentIR(
            doc_id="db_names",
            doc_kind="database",
            rel_txt_path="database/db_names.txt",
            source_file="archive.dat",
            encoding="gbk",
            token_profile="pjadv",
            units=[
                TextUnit(uid="0001", source="ハヤウェイ", field_name="name"),
                TextUnit(uid="0002", source="プリーシア", field_name="name"),
            ],
        )
        sc_doc = DocumentIR(
            doc_id="script_part_001",
            doc_kind="script",
            rel_txt_path="scripts/script_part_001.txt",
            source_file="archive.dat",
            encoding="gbk",
            token_profile="pjadv",
            units=[
                TextUnit(uid="0001", source="「おはよう！」", speaker="プリーシア"),
                TextUnit(uid="0002", source="「ああ、おはよう」", speaker="ハヤウェイ"),
            ],
        )
        for doc in (db_doc, sc_doc):
            ws.save_document_map(doc)
            ws.to_translate_path(doc).write_text(format_anchored_text(doc), encoding="utf-8")

        manifest = ProjectManifest(
            project_name="TestPJADV",
            game_dir=str(root / "game"),
            engine_family="pjadv",
            adapter_name="pjadv",
            engine_label="PJADV (Pajamas Soft)",
            encoding="gbk",
            state="extracted",
            documents=[
                {"doc_id": db_doc.doc_id, "doc_kind": "database", "rel_txt_path": db_doc.rel_txt_path, "unit_count": 2},
                {"doc_id": sc_doc.doc_id, "doc_kind": "script", "rel_txt_path": sc_doc.rel_txt_path, "unit_count": 2},
            ],
            stats={"database_documents": 1, "script_documents": 1},
        )
        ws.save_manifest(manifest)
        return ws

    def test_validate_document_sanitizes_cp932_symbols_for_gbk(self) -> None:
        doc = DocumentIR(
            doc_id="script_part_001",
            doc_kind="script",
            rel_txt_path="scripts/script_part_001.txt",
            source_file="archive.dat",
            encoding="gbk",
            token_profile="pjadv",
            units=[
                TextUnit(uid="0244", source="――Λ∃∃∃ΦΓΔΘεεεεεεεεεεεε――"),
                TextUnit(uid="0566", source="♪ワン、ツー♪♡♥・〜"),
            ],
        )
        translated = (
            "[#0244] ――Λ∃∃∃ΦΓΔΘεεεεεεεεεεεε――\n\n"
            "[#0566] ♪一、二♪♡♥・〜\n"
        )
        issues, cleaned_map = validate_document(doc, translated, target_encoding="gbk")
        errs = [i for i in issues if i.severity == "error"]
        self.assertEqual(errs, [], f"Unexpected errors: {errs}")
        self.assertEqual(cleaned_map["0244"], "――ΛΞΞΞΦΓΔΘεεεεεεεεεεεε――")
        self.assertEqual(cleaned_map["0566"], "☆一、二☆☆★·～")
        for txt in cleaned_map.values():
            txt.encode("gbk")

    def test_validate_document_still_rejects_llm_hallucinated_non_gbk_char(self) -> None:
        doc = DocumentIR(
            doc_id="script_part_001",
            doc_kind="script",
            rel_txt_path="scripts/script_part_001.txt",
            source_file="archive.dat",
            encoding="gbk",
            token_profile="pjadv",
            units=[TextUnit(uid="0001", source="こんにちは")],
        )
        issues, _ = validate_document(doc, "[#0001] 你好🔥\n", target_encoding="gbk")
        codes = [i.code for i in issues if i.severity == "error"]
        self.assertIn("ENCODING_INCOMPATIBLE", codes)

    def test_sanitize_source_passthrough_rare_symbol(self) -> None:
        out = sanitize_for_target_encoding("テスト\u2295", "gbk", source_text="テスト\u2295")
        out.encode("gbk")

    def test_run_mode_b_preserves_db_proofread_status_across_pilot_and_story(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_mini_workspace(Path(td) / "ws")
            events: List[str] = []

            def fake_translator(sys_prompt: str, user_prompt: str) -> str:
                if "ハヤウェイ" in user_prompt and "プリーシア" in user_prompt and "[#0001]" in user_prompt and "おはよう" not in user_prompt:
                    events.append("db_translate")
                    return "[#0001] [name] 哈雅威\n\n[#0002] [name] 普莉西亚\n"
                if "おはよう" in user_prompt:
                    events.append("script_translate")
                    return "[#0001] 【普莉西亚】 「早安！」\n\n[#0002] 【哈雅威】 「嗯，早安」\n"
                return "[]"

            def fake_critique(sys_prompt: str, user_prompt: str) -> str:
                events.append("db_critique")
                return "[]"

            def fake_review(sys_prompt: str, user_prompt: str) -> str:
                events.append("db_review")
                return "[]"

            res1 = run_mode_b(
                ws,
                translator_fn=fake_translator,
                lead_translator_fn=fake_translator,
                critique_translator_fn=fake_critique,
                review_translator_fn=fake_review,
                direct_through=False,
                pilot_approved=False,
                proofread_database=True,
                enable_proofread=False,
                auto_inject=False,
                concurrency=1,
            )
            self.assertTrue(res1.awaiting_pilot_approval)
            cp1 = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp1.get_proofread_status("db_names__core#0001"), "passed")

            res2 = run_mode_b(
                ws,
                translator_fn=fake_translator,
                lead_translator_fn=fake_translator,
                critique_translator_fn=fake_critique,
                review_translator_fn=fake_review,
                direct_through=False,
                pilot_approved=True,
                proofread_database=True,
                enable_proofread=False,
                auto_inject=False,
                concurrency=1,
            )
            self.assertTrue(res2.ok)
            cp2 = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp2.get_proofread_status("db_names__core#0001"), "passed")

    def test_run_mode_b_blocks_story_when_db_review_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_mini_workspace(Path(td) / "ws")
            story_called = False

            def fake_translator(sys_prompt: str, user_prompt: str) -> str:
                nonlocal story_called
                if "おはよう" in user_prompt:
                    story_called = True
                    return "[#0001] 【普莉西亚】 「早安！」\n\n[#0002] 【哈雅威】 「嗯，早安」\n"
                return "[#0001] [name] 哈雅威\n\n[#0002] [name] 普莉西亚\n"

            def fake_critique(sys_prompt: str, user_prompt: str) -> str:
                return json.dumps([{"uid": "0001", "issue": "译名测试", "suggested": "哈雅维"}], ensure_ascii=False)

            def failing_review(sys_prompt: str, user_prompt: str) -> str:
                raise RuntimeError("Review API timeout")

            res = run_mode_b(
                ws,
                translator_fn=fake_translator,
                lead_translator_fn=fake_translator,
                critique_translator_fn=fake_critique,
                review_translator_fn=failing_review,
                direct_through=True,
                pilot_approved=True,
                proofread_database=True,
                enable_proofread=False,
                auto_inject=False,
                concurrency=1,
            )
            self.assertFalse(res.ok)
            self.assertTrue(res.circuit_broken)
            self.assertFalse(story_called)

    def test_resume_retranslates_abnormal_chunk_instead_of_skipping_to_proofread(self) -> None:
        from pipeline.flywheel import ChunkTask, make_chunk_key
        from pipeline.runner import run_proofread

        with tempfile.TemporaryDirectory() as td:
            ws = self._make_mini_workspace(Path(td) / "ws")
            sc_doc = ws.load_document_map("script_part_001")
            # Simulate a prior run that wrote untranslated source fallback to 04_translated/
            # while leaving script_part_001#0001 marked abnormal in checkpoint.
            ws.translated_path(sc_doc).write_text(format_anchored_text(sc_doc), encoding="utf-8")
            cp = FlywheelCheckpoint.load(ws)
            ck = make_chunk_key(sc_doc.doc_id, 1)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=ck,
                        doc=sc_doc,
                        chunk_index=1,
                        chunk_total=1,
                        units=sc_doc.units,
                        char_count=20,
                        target_encoding="gbk",
                    )
                ]
            )
            cp.mark_abnormal(ck, "prior gbk error", lane_id=1, epoch_id=1)
            self.assertTrue(cp.has_incomplete_chunks(sc_doc.doc_id))

            # Direct run_proofread must skip abnormal chunks (0 chunks checked)
            critique_called = False

            def spy_critique(_s: str, _u: str) -> str:
                nonlocal critique_called
                critique_called = True
                return "[]"

            pr_res = run_proofread(
                ws,
                main_translator_fn=spy_critique,
                lead_translator_fn=spy_critique,
                selected_doc_ids=[sc_doc.doc_id],
                scope="script",
            )
            self.assertEqual(pr_res["total_chunks"], 0)
            self.assertFalse(critique_called)

            # Resuming run_mode_b must NOT skip script_part_001; it must re-translate the abnormal chunk first
            retranslated = False

            def fake_translator(_s: str, user_prompt: str) -> str:
                nonlocal retranslated
                if "おはよう" in user_prompt:
                    retranslated = True
                    return "[#0001] 【普莉西亚】 「早安！」\n\n[#0002] 【哈雅威】 「嗯，早安」\n"
                return "[#0001] [name] 哈雅威\n\n[#0002] [name] 普莉西亚\n"

            res = run_mode_b(
                ws,
                translator_fn=fake_translator,
                lead_translator_fn=fake_translator,
                critique_translator_fn=spy_critique,
                review_translator_fn=spy_critique,
                selected_doc_ids=[sc_doc.doc_id],
                direct_through=True,
                pilot_approved=True,
                proofread_database=False,
                enable_proofread=True,
                auto_inject=False,
                concurrency=1,
            )
            self.assertTrue(res.ok)
            self.assertTrue(retranslated)
            self.assertIn(FlywheelCheckpoint.load(ws).get_chunk_status(ck), ("done", "pilot"))


if __name__ == "__main__":
    unittest.main()
