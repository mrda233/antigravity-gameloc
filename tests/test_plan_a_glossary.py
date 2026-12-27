"""Unit tests for Stage 0 Plan A glossary table/list extraction and homograph filtering."""

from __future__ import annotations

import unittest

from pipeline.store import extract_markdown_glossary_tables


class TestPlanAGlossaryExtraction(unittest.TestCase):
    def test_section4_numbered_list_fallback_and_homograph_filter(self) -> None:
        md = """## 二、主要角色性格与口吻把控

### プリムラ（普莉姆拉 / 人工生命体少女）
沉默寡言。

## 三、核心称谓矩阵

- 稟 → 楓：直呼「枫」

## 四、高优先级叙事专名

1. **プリムラ** → 普莉姆拉（实验体少女）
2. シア -> 希亚：莉希安萨斯昵称
3. `リン` → 凛
4. 神界 → 神界（同形噪点，应被过滤）
5. 魔界 → 魔界
6. 楓 → 枫（汉字人名，简繁不同应保留）
"""
        cleaned, entries = extract_markdown_glossary_tables(md)
        by_src = {e["src"]: e for e in entries}

        self.assertIn("プリムラ", by_src)
        self.assertEqual(by_src["プリムラ"]["dst"], "普莉姆拉")
        self.assertEqual(by_src["プリムラ"]["info"], "实验体少女")

        self.assertIn("シア", by_src)
        self.assertEqual(by_src["シア"]["dst"], "希亚")
        self.assertEqual(by_src["シア"]["info"], "莉希安萨斯昵称")

        self.assertIn("リン", by_src)
        self.assertEqual(by_src["リン"]["dst"], "凛")

        self.assertIn("楓", by_src)
        self.assertEqual(by_src["楓"]["dst"], "枫")

        # Exact homographs dropped
        self.assertNotIn("神界", by_src)
        self.assertNotIn("魔界", by_src)

        # Section 3 honorific bullet untouched
        self.assertNotIn("稟", by_src)
        self.assertIn("直呼「枫」", cleaned)
        self.assertIn("已自动解析 4 条专名", cleaned)

    def test_markdown_table_drops_homographs(self) -> None:
        md = """## 四、高优先级叙事专名

| 日文 | 中文译名 | 备注 |
| --- | --- | --- |
| リシアンサス | 莉希安萨斯 | 神王之女 |
| 神界 | 神界 | 零歧义 |
| 魔界 | 魔界 | 零歧义 |
| 稟 | 禀 | 男主 |
"""
        cleaned, entries = extract_markdown_glossary_tables(md)
        srcs = [e["src"] for e in entries]
        self.assertEqual(srcs, ["リシアンサス", "稟"])
        self.assertIn("已自动解析 2 条专名", cleaned)

    def test_update_pilot_both_formats_and_speaker_preservation(self) -> None:
        import tempfile
        from pathlib import Path
        from core.workspace import GameWorkspace
        from mcp_app.mcp_server import GameLocMcpServer
        from pipeline.runner import save_pilot_exemplar

        with tempfile.TemporaryDirectory() as td:
            ws = GameWorkspace(Path(td) / "ws")
            ws.ensure_layout()
            save_pilot_exemplar(
                ws,
                {
                    "doc_id": "script_common_06",
                    "rel_txt_path": "scripts/common_06.txt",
                    "pilot_chunk_key": "script_common_06#0001",
                    "pairs": [
                        {"uid": "2164", "speaker": "魔王", "source": "「いや」", "target": "「没什么」"},
                        {"uid": "2165", "speaker": "ネリネ", "source": "「忘れ物？」", "target": "「落下的东西？」"},
                    ],
                    "exemplar_text": "old",
                    "pilot_target_block": "old",
                },
            )
            srv = GameLocMcpServer(Path(__file__).resolve().parent.parent, Path(td) / "data")

            # 1. Pure [#uid] format with translated speaker
            res1 = srv.tool_app_flywheel_matrix(
                {
                    "action": "update_pilot",
                    "workspace": str(ws.root),
                    "pilot_target_block": "[#2164] 【魔王】 「没什么，顺路送来」\n\n[#2165] 【奈莉奈】 「落下的东西吗？」",
                }
            )
            self.assertFalse(res1.get("isError"), res1)
            pe1 = res1["structuredContent"]["pilot_exemplar"]
            self.assertIn("译文：[#2165] 【奈莉奈】「落下的东西吗？」", pe1["exemplar_text"])
            self.assertIn("【奈莉奈】", pe1["pilot_target_block"])

            # 2. Copied 原文：/译文： paired format
            res2 = srv.tool_app_flywheel_matrix(
                {
                    "action": "update_pilot",
                    "workspace": str(ws.root),
                    "pilot_target_block": (
                        "原文：[#2164] 【魔王】「いや」\n"
                        "译文：[#2164] 【魔王】「没事，\n顺路罢了」\n\n"
                        "原文：[#2165] 【ネリネ】「忘れ物？」\n"
                        "译文：[#2165] 【奈莉奈】「忘带的东西吗？」"
                    ),
                }
            )
            self.assertFalse(res2.get("isError"), res2)
            pe2 = res2["structuredContent"]["pilot_exemplar"]
            self.assertIn("顺路罢了", pe2["exemplar_text"])
            self.assertIn("译文：[#2165] 【奈莉奈】「忘带的东西吗？」", pe2["exemplar_text"])

    def test_reset_pilot_clears_awaiting_pilot_approval(self) -> None:
        import tempfile
        from pathlib import Path
        from core.workspace import GameWorkspace
        from pipeline.runner import (
            load_pipeline_state,
            reset_workspace_translation,
            save_pilot_exemplar,
            save_pipeline_state,
        )

        with tempfile.TemporaryDirectory() as td:
            ws = GameWorkspace(Path(td) / "ws")
            ws.ensure_layout()
            save_pilot_exemplar(ws, {"exemplar_text": "sample", "approved": False})
            save_pipeline_state(
                ws,
                {
                    "state": "awaiting_pilot_approval",
                    "awaiting_pilot_approval": True,
                    "pilot_preview": {"exemplar_text": "sample"},
                    "message": "waiting",
                },
            )
            reset_workspace_translation(ws, "pilot")
            ps = load_pipeline_state(ws) or {}
            self.assertEqual(ps.get("state"), "idle")
            self.assertFalse(ps.get("awaiting_pilot_approval"))
            self.assertIsNone(ps.get("pilot_preview"))

    def test_validate_workspace_partial_mode(self) -> None:
        import tempfile
        from pathlib import Path
        from core.models import DocumentIR, ProjectManifest, TextUnit
        from core.validator import validate_workspace
        from core.workspace import GameWorkspace

        with tempfile.TemporaryDirectory() as td:
            ws = GameWorkspace(Path(td) / "ws")
            ws.ensure_layout()
            d1 = DocumentIR(
                doc_id="doc1",
                doc_kind="script",
                rel_txt_path="scripts/doc1.txt",
                source_file="doc1.bin",
                encoding="utf-8",
                token_profile="adv",
                units=[TextUnit(uid="0001", source="テスト1")],
            )
            d2 = DocumentIR(
                doc_id="doc2",
                doc_kind="script",
                rel_txt_path="scripts/doc2.txt",
                source_file="doc2.bin",
                encoding="utf-8",
                token_profile="adv",
                units=[TextUnit(uid="0001", source="テスト2")],
            )
            ws.save_document_map(d1)
            ws.save_document_map(d2)
            ws.save_manifest(
                ProjectManifest(
                    project_name="test",
                    game_dir=td,
                    adapter_name="eushully_sys4",
                    engine_family="adv",
                    engine_label="Eushully",
                    encoding="utf-8",
                    documents=[
                        {"doc_id": "doc1", "doc_kind": "script", "rel_txt_path": "scripts/doc1.txt", "unit_count": 1},
                        {"doc_id": "doc2", "doc_kind": "script", "rel_txt_path": "scripts/doc2.txt", "unit_count": 1},
                    ],
                )
            )

            # 0 translated files -> partial mode still errors with NO_TRANSLATED_FILES
            rep0, docs0 = validate_workspace(ws, partial=True)
            self.assertFalse(rep0.ok)
            self.assertEqual(rep0.errors[0].code, "NO_TRANSLATED_FILES")
            self.assertEqual(docs0, {})

            # 1 of 2 translated -> full mode errors (MISSING_FILE), partial mode passes
            t1 = ws.translated_path(d1)
            t1.parent.mkdir(parents=True, exist_ok=True)
            t1.write_text("[#0001] 测试1\n", encoding="utf-8")

            rep_full, _ = validate_workspace(ws, partial=False)
            self.assertFalse(rep_full.ok)
            self.assertTrue(any(i.code == "MISSING_FILE" for i in rep_full.errors))

            rep_part, docs_part = validate_workspace(ws, partial=True)
            self.assertTrue(rep_part.ok, rep_part.to_dict())
            self.assertEqual(list(docs_part.keys()), ["doc1"])
            self.assertEqual(docs_part["doc1"]["0001"], "测试1")


if __name__ == "__main__":
    unittest.main()
