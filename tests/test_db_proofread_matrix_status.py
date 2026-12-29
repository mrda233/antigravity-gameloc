"""Regression tests ensuring database proofread writes status onto __core# and bulk checkpoint chunks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.glossary import GLOSSARY_FIELD_NAMES, export_workspace_glossary
from core.ir_codec import format_anchored_text
from core.models import DocumentIR, ProjectManifest, TextUnit
from core.workspace import GameWorkspace
from pipeline.flywheel import ChunkTask, FlywheelCheckpoint, make_chunk_key
from pipeline.runner import (
    _build_proofread_chunks_for_doc,
    _is_full_lead_database_doc,
    _partition_database_units,
    run_mode_b,
    run_proofread,
)


class TestDbProofreadMatrixStatus(unittest.TestCase):
    def _setup_workspace(self, root: Path) -> tuple[GameWorkspace, DocumentIR, DocumentIR]:
        ws = GameWorkspace(root)
        ws.ensure_layout()

        doc_sys = DocumentIR(
            doc_id="db_System",
            doc_kind="database",
            rel_txt_path="database/System.txt",
            source_file="System.json",
            token_profile="rpg",
            encoding="utf-8",
            units=[
                TextUnit(uid="0001", source="テストゲーム", field_name="gameTitle"),
                TextUnit(uid="0002", source="ゴールド", field_name="currencyUnit"),
            ],
        )
        doc_items = DocumentIR(
            doc_id="db_Items",
            doc_kind="database",
            rel_txt_path="database/Items.txt",
            source_file="Items.json",
            token_profile="rpg",
            encoding="utf-8",
            units=[
                TextUnit(uid="0001", source="薬草", field_name="name"),
                TextUnit(uid="0002", source="HPを回復する", field_name="description"),
            ],
        )

        for doc, tr_units in (
            (
                doc_sys,
                [
                    TextUnit(uid="0001", source="测试游戏", field_name="gameTitle"),
                    TextUnit(uid="0002", source="金币", field_name="currencyUnit"),
                ],
            ),
            (
                doc_items,
                [
                    TextUnit(uid="0001", source="药草", field_name="name"),
                    TextUnit(uid="0002", source="恢复HP", field_name="description"),
                ],
            ),
        ):
            ws.save_document_map(doc)
            ws.to_translate_path(doc).write_text(format_anchored_text(doc), encoding="utf-8")
            tr_doc = DocumentIR(
                doc_id=doc.doc_id,
                doc_kind=doc.doc_kind,
                rel_txt_path=doc.rel_txt_path,
                source_file=doc.source_file,
                token_profile=doc.token_profile,
                encoding=doc.encoding,
                units=tr_units,
            )
            ws.translated_path(doc).write_text(format_anchored_text(tr_doc), encoding="utf-8")

        manifest = ProjectManifest(
            project_name="MockDB",
            game_dir=str(root / "game"),
            engine_family="rpg",
            adapter_name="rpgmaker_mv_mz",
            engine_label="RPG Maker MZ (JSON)",
            encoding="utf-8",
            state="extracted",
            documents=[
                {"doc_id": doc_sys.doc_id, "doc_kind": "database", "rel_txt_path": doc_sys.rel_txt_path, "unit_count": 2},
                {"doc_id": doc_items.doc_id, "doc_kind": "database", "rel_txt_path": doc_items.rel_txt_path, "unit_count": 2},
            ],
        )
        ws.save_manifest(manifest, new_state="extracted")

        cp = FlywheelCheckpoint.load(ws)
        cp.register_chunks(
            [
                ChunkTask(
                    chunk_key=make_chunk_key("db_System__core", 1),
                    doc=doc_sys,
                    chunk_index=1,
                    chunk_total=1,
                    units=doc_sys.units,
                    char_count=10,
                    target_encoding="utf-8",
                ),
                ChunkTask(
                    chunk_key=make_chunk_key("db_Items__core", 1),
                    doc=doc_items,
                    chunk_index=1,
                    chunk_total=1,
                    units=[doc_items.units[0]],
                    char_count=2,
                    target_encoding="utf-8",
                ),
                ChunkTask(
                    chunk_key=make_chunk_key("db_Items", 1),
                    doc=doc_items,
                    chunk_index=1,
                    chunk_total=1,
                    units=[doc_items.units[1]],
                    char_count=6,
                    target_encoding="utf-8",
                ),
            ]
        )
        return ws, doc_sys, doc_items

    def test_db_proofread_updates_core_and_bulk_checkpoint_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws, doc_sys, doc_items = self._setup_workspace(Path(tmp))
            cp = FlywheelCheckpoint.load(ws)

            sys_chunks = _build_proofread_chunks_for_doc(doc_sys, cp)
            self.assertEqual([ck for ck, _ in sys_chunks], ["db_System__core#0001"])

            item_chunks = _build_proofread_chunks_for_doc(doc_items, cp)
            self.assertEqual([ck for ck, _ in item_chunks], ["db_Items__core#0001", "db_Items#0001"])

            def fake_critique(_sys: str, user_prompt: str) -> str:
                if "db_Items" in user_prompt and "0002" in user_prompt:
                    return json.dumps(
                        [{"uid": "db_Items#0002", "issue": "润色", "suggested": "回复HP"}],
                        ensure_ascii=False,
                    )
                return "[]"

            def fake_review(_sys: str, _user_prompt: str) -> str:
                return json.dumps(
                    [{"uid": "0002", "decision": "accept", "final_text": "回复HP", "reason": "ok"}],
                    ensure_ascii=False,
                )

            run_proofread(
                ws,
                main_translator_fn=fake_critique,
                lead_translator_fn=fake_review,
                scope="database",
                concurrency=1,
                resume=False,
            )

            cp_after = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp_after.get_proofread_status("db_System__core#0001"), "passed")
            self.assertEqual(cp_after.get_proofread_status("db_Items__core#0001"), "passed")
            self.assertIn(cp_after.get_proofread_status("db_Items#0001"), ("passed", "fixed"))

    def test_db_names_speaker_name_in_core_and_glossary(self) -> None:
        self.assertIn("speaker_name", GLOSSARY_FIELD_NAMES)
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp))
            ws.ensure_layout()
            units = [
                TextUnit(uid=f"{i:04d}", source=f"キャラ{i}", field_name="speaker_name")
                for i in range(1, 51)
            ]
            doc = DocumentIR(
                doc_id="db_names",
                doc_kind="database",
                rel_txt_path="database/names.txt",
                source_file="game.pfs",
                token_profile="adv",
                encoding="utf-8",
                units=units,
            )
            self.assertTrue(_is_full_lead_database_doc(doc))
            core_u, bulk_u = _partition_database_units(doc)
            self.assertEqual(len(core_u), 50)
            self.assertEqual(len(bulk_u), 0)

            ws.save_document_map(doc)
            ws.to_translate_path(doc).write_text(format_anchored_text(doc), encoding="utf-8")
            tr_doc = DocumentIR(
                doc_id=doc.doc_id,
                doc_kind=doc.doc_kind,
                rel_txt_path=doc.rel_txt_path,
                source_file=doc.source_file,
                token_profile=doc.token_profile,
                encoding=doc.encoding,
                units=[
                    TextUnit(uid=u.uid, source=f"角色{idx}", field_name="speaker_name")
                    for idx, u in enumerate(units, start=1)
                ],
            )
            ws.translated_path(doc).write_text(format_anchored_text(tr_doc), encoding="utf-8")
            ws.save_manifest(
                ProjectManifest(
                    project_name="MockNames",
                    game_dir=str(Path(tmp) / "game"),
                    engine_family="adv",
                    adapter_name="artemis_pfs",
                    engine_label="Artemis Engine",
                    encoding="utf-8",
                    state="extracted",
                    documents=[
                        {"doc_id": doc.doc_id, "doc_kind": "database", "rel_txt_path": doc.rel_txt_path, "unit_count": len(units)}
                    ],
                ),
                new_state="extracted",
            )
            _, _, count = export_workspace_glossary(ws)
            self.assertEqual(count, 50)

    def test_mode_b_bulk_db_proofread_runs_before_scripts(self) -> None:
        import re

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()

            item_units = [TextUnit(uid="0001", source="薬草", field_name="name")]
            for i in range(2, 46):
                item_units.append(
                    TextUnit(uid=f"{i:04d}", source=f"効果説明テスト{i}", field_name="description")
                )
            doc_items = DocumentIR(
                doc_id="db_Items",
                doc_kind="database",
                rel_txt_path="database/Items.txt",
                source_file="Items.json",
                token_profile="rpg",
                encoding="utf-8",
                units=item_units,
            )
            doc_script = DocumentIR(
                doc_id="script_01",
                doc_kind="script",
                rel_txt_path="scripts/script_01.txt",
                source_file="Map001.json",
                token_profile="rpg",
                encoding="utf-8",
                units=[
                    TextUnit(uid="0001", source="「おはよう！」", speaker="勇者"),
                    TextUnit(uid="0002", source="「出発しよう。」", speaker="勇者"),
                ],
            )
            for d in (doc_items, doc_script):
                ws.save_document_map(d)
                ws.to_translate_path(d).write_text(format_anchored_text(d), encoding="utf-8")

            ws.save_manifest(
                ProjectManifest(
                    project_name="BulkOrderTest",
                    game_dir=str(root / "game"),
                    engine_family="rpg",
                    adapter_name="rpgmaker_mv_mz",
                    engine_label="RPG Maker MZ (JSON)",
                    encoding="utf-8",
                    state="extracted",
                    documents=[
                        {"doc_id": doc_items.doc_id, "doc_kind": "database", "rel_txt_path": doc_items.rel_txt_path, "unit_count": len(doc_items.units)},
                        {"doc_id": doc_script.doc_id, "doc_kind": "script", "rel_txt_path": doc_script.rel_txt_path, "unit_count": len(doc_script.units)},
                    ],
                    stats={"total_documents": 2, "database_documents": 1, "script_documents": 1},
                ),
                new_state="extracted",
            )

            events: list[str] = []
            anchor_re = re.compile(r"^(\[#(\d+)\])\s*(.*)$")

            def _echo_translate(user_prompt: str) -> str:
                by_tag: dict[str, str] = {}
                for line in user_prompt.splitlines():
                    m = anchor_re.match(line.strip())
                    if not m:
                        continue
                    tag, uid, rest = m.group(1), m.group(2), m.group(3)
                    if "薬草" in rest:
                        by_tag[tag] = f"{tag} 药草"
                    elif "効果説明テスト" in rest:
                        by_tag[tag] = f"{tag} 恢复效果说明{int(uid)}"
                    elif "おはよう" in rest:
                        by_tag[tag] = f"{tag} 「早安！」"
                    elif "出発" in rest:
                        by_tag[tag] = f"{tag} 「出发吧。」"
                    else:
                        by_tag[tag] = f"{tag} 译文{uid}"
                return "\n".join(by_tag.values())

            def fake_lead_translator(_sys: str, user_prompt: str) -> str:
                return _echo_translate(user_prompt)

            def fake_main_translator(_sys: str, user_prompt: str) -> str:
                if "効果説明テスト" in user_prompt:
                    events.append("bulk_db_translate")
                elif "おはよう" in user_prompt or "出発" in user_prompt:
                    events.append("script_translate")
                return _echo_translate(user_prompt)

            def fake_critique(_sys: str, user_prompt: str) -> str:
                if "db_Items" in user_prompt or "効果説明テスト" in user_prompt or "恢复效果说明" in user_prompt:
                    events.append("db_proofread")
                return "[]"

            def fake_review(_sys: str, _user_prompt: str) -> str:
                return "[]"

            res = run_mode_b(
                ws,
                translator_fn=fake_main_translator,
                lead_translator_fn=fake_lead_translator,
                critique_translator_fn=fake_critique,
                review_translator_fn=fake_review,
                direct_through=True,
                proofread_database=True,
                enable_proofread=False,
                auto_inject=False,
                concurrency=1,
            )
            self.assertTrue(res.ok, res.message)
            self.assertIn("bulk_db_translate", events)
            self.assertIn("db_proofread", events)
            self.assertIn("script_translate", events)

            last_bulk = max(i for i, e in enumerate(events) if e == "bulk_db_translate")
            first_script = min(i for i, e in enumerate(events) if e == "script_translate")
            db_pr_indices = [i for i, e in enumerate(events) if e == "db_proofread"]
            self.assertTrue(
                any(last_bulk < idx < first_script for idx in db_pr_indices),
                f"Expected db_proofread between bulk_db_translate and script_translate, got: {events}",
            )

    def test_panel_html_db_proofread_checked_by_default(self) -> None:
        panel_path = Path(__file__).resolve().parents[1] / "mcp_app" / "panel.html"
        html = panel_path.read_text(encoding="utf-8")
        self.assertIn('id="chk-proofread-db" checked', html)

    def test_db_partial_core_cache_preserves_chunk_key_and_marks_passed(self) -> None:
        """When db_core_translated.json pre-locked some units, __core#0001 only lists the remaining unlocked uids."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()

            units = [
                TextUnit(uid="0001", source="悠", field_name="speaker_name"),
                TextUnit(uid="0002", source="瑞乃", field_name="speaker_name"),
                TextUnit(uid="0003", source="冬花", field_name="speaker_name"),
                TextUnit(uid="0004", source="桜", field_name="speaker_name"),
            ]
            doc = DocumentIR(
                doc_id="db_names",
                doc_kind="database",
                rel_txt_path="database/names.txt",
                source_file="LoveDeath555.exe",
                token_profile="adv",
                encoding="gbk",
                units=units,
            )
            tr_doc = DocumentIR(
                doc_id="db_names",
                doc_kind="database",
                rel_txt_path="database/names.txt",
                source_file="LoveDeath555.exe",
                token_profile="adv",
                encoding="gbk",
                units=[
                    TextUnit(uid="0001", source="悠", field_name="speaker_name"),
                    TextUnit(uid="0002", source="瑞乃", field_name="speaker_name"),
                    TextUnit(uid="0003", source="冬花", field_name="speaker_name"),
                    TextUnit(uid="0004", source="樱", field_name="speaker_name"),
                ],
            )
            ws.save_document_map(doc)
            ws.to_translate_path(doc).write_text(format_anchored_text(doc), encoding="utf-8")
            ws.translated_path(doc).write_text(format_anchored_text(tr_doc), encoding="utf-8")
            ws.save_manifest(
                ProjectManifest(
                    project_name="MockPartialCore",
                    game_dir=str(root / "game"),
                    engine_family="adv",
                    adapter_name="teatime_lovedeath",
                    engine_label="TEATIME 3D ADV",
                    encoding="gbk",
                    state="extracted",
                    documents=[
                        {"doc_id": doc.doc_id, "doc_kind": "database", "rel_txt_path": doc.rel_txt_path, "unit_count": 4}
                    ],
                ),
                new_state="extracted",
            )

            cp = FlywheelCheckpoint.load(ws)
            cp.register_chunks(
                [
                    ChunkTask(
                        chunk_key=make_chunk_key("db_names__core", 1),
                        doc=doc,
                        chunk_index=1,
                        chunk_total=1,
                        units=[units[0], units[3]],
                        char_count=2,
                        target_encoding="gbk",
                    )
                ]
            )
            cp.mark_done(
                make_chunk_key("db_names__core", 1),
                {"0001": "悠", "0004": "樱"},
                lane_id=0,
                epoch_id=0,
                model="lead",
            )

            aligned = _build_proofread_chunks_for_doc(doc, cp)
            self.assertEqual([ck for ck, _ in aligned], ["db_names__core#0001"])
            self.assertEqual([u.uid for u in aligned[0][1]], ["0001", "0002", "0003", "0004"])

            run_proofread(
                ws,
                main_translator_fn=lambda _s, _u: "[]",
                lead_translator_fn=lambda _s, _u: "[]",
                scope="database",
                concurrency=1,
                resume=False,
            )

            cp_after = FlywheelCheckpoint.load(ws)
            self.assertEqual(cp_after.get_proofread_status("db_names__core#0001"), "passed")


if __name__ == "__main__":
    unittest.main()
