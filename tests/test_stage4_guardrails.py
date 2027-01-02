"""Unit tests for Stage 4 proofread writeback sanitization and deterministic validator hardening."""

from __future__ import annotations

import unittest

from core.ir_codec import format_anchored_text
from core.models import DocumentIR, TextUnit
from core.validator import validate_document
from pipeline.runner import (
    _script_deterministic_hard_checks,
    _validate_and_normalize_proofread_revision,
)


class Stage4GuardrailsTests(unittest.TestCase):
    def _make_adv_doc(self, units=None) -> DocumentIR:
        return DocumentIR(
            doc_id="script_yak00020",
            doc_kind="script",
            rel_txt_path="scripts/yak00020.txt",
            source_file="data01000.arc/yak00020",
            encoding="gbk",
            token_profile="adv",
            units=units or [],
        )

    def test_strip_duplicate_speaker_prefix_in_proofread_revision(self) -> None:
        doc = self._make_adv_doc()
        unit = TextUnit(uid="0398", source="「そうするか」", speaker="達哉")

        ok, norm, err = _validate_and_normalize_proofread_revision(
            unit, doc, "「那就如吧」", "【達哉】「那就这样吧」", reason="修正错字"
        )
        self.assertTrue(ok, err)
        self.assertEqual(norm, "「那就这样吧」")

        # Double 【speaker】 prefix is also stripped cleanly
        ok2, norm2, err2 = _validate_and_normalize_proofread_revision(
            unit, doc, "「那就如吧」", "【達哉】 【達哉】「那就这样吧」", reason="修正错字"
        )
        self.assertTrue(ok2, err2)
        self.assertEqual(norm2, "「那就这样吧」")

        # Serializing back with format_anchored_text produces single 【達哉】
        out_doc = self._make_adv_doc([TextUnit(uid="0398", source=norm, speaker="達哉")])
        txt = format_anchored_text(out_doc, include_header=False)
        self.assertIn("[#0398] 【達哉】 「那就这样吧」", txt)
        self.assertNotIn("【達哉】 【達哉】", txt)

    def test_multiline_and_japanese_source_leak_guard(self) -> None:
        doc = self._make_adv_doc()

        # 1) Narration: leaked Japanese source line + Chinese line -> auto-strip JP line
        u_nar = TextUnit(uid="0345", source="……お役御免となった俺たちは、昇降口へ向かった。")
        ok, norm, err = _validate_and_normalize_proofread_revision(
            u_nar,
            doc,
            "……打扫完的我们，朝鞋柜走去。",
            "……お役御免となった俺たちは、昇降口へ向かった。\n……打扫完的我们，朝出入口走去。",
            reason="修正昇降口",
        )
        self.assertTrue(ok, err)
        self.assertEqual(norm, "……打扫完的我们，朝出入口走去。")
        self.assertNotIn("\n", norm)

        # 2) Dialogue with speaker: leaked JP line + repeated 【speaker】 -> strip both
        u_spk = TextUnit(uid="0060", source="「うんっ」", speaker="翠")
        ok2, norm2, err2 = _validate_and_normalize_proofread_revision(
            u_spk,
            doc,
            "「嗯っ」",
            "【翠】「うんっ」\n【翠】「嗯」",
            reason="清除促音",
        )
        self.assertTrue(ok2, err2)
        self.assertEqual(norm2, "「嗯」")
        self.assertNotIn("\n", norm2)

        # 3) Duplicate two-line symbol (♪～\n♪～) -> collapse to single line
        u_sym = TextUnit(uid="0062", source="♪～")
        ok3, norm3, err3 = _validate_and_normalize_proofread_revision(
            u_sym, doc, "☆～", "♪～\n♪～", reason="恢复音符"
        )
        self.assertTrue(ok3, err3)
        self.assertEqual(norm3, "♪～")

        # 4) Unrecoverable arbitrary multiline on single-line source -> hard-reject
        ok4, _, err4 = _validate_and_normalize_proofread_revision(
            u_nar,
            doc,
            "……打扫完的我们，朝鞋柜走去。",
            "第一行中文。\n第二行中文。\n第三行中文。",
            reason="改写",
        )
        self.assertFalse(ok4)
        self.assertEqual(err4, "unexpected_multiline")

    def test_markdown_and_url_hallucination_rejected(self) -> None:
        unit = TextUnit(uid="0024", source="ミアが目を回して両手をばたばたさせる。")
        doc = self._make_adv_doc([unit])

        # 1) validate_document flags Markdown image + URL as hard error
        tr_md = "[#0024] 米娅眼睛直打转。![image](https://fastly.picsum.photos/id/626/200/300.jpg)\n"
        issues, _ = validate_document(doc, tr_md, target_encoding="gbk")
        err_codes = [i.code for i in issues if i.severity == "error"]
        self.assertIn("MARKDOWN_URL_POLLUTION", err_codes)

        # 2) Bare http:// URL also flagged as hard error
        tr_url = "[#0024] 请访问 http://example.com 查看详情。\n"
        issues2, _ = validate_document(doc, tr_url, target_encoding="gbk")
        self.assertIn("MARKDOWN_URL_POLLUTION", [i.code for i in issues2 if i.severity == "error"])

        # 3) Normal brackets like [GEM] are NOT false positives
        u_tag = TextUnit(uid="0001", source="[GEM] 紅玉")
        doc_tag = self._make_adv_doc([u_tag])
        issues_tag, _ = validate_document(doc_tag, "[#0001] [GEM] 红玉\n", target_encoding="gbk")
        self.assertEqual([i for i in issues_tag if i.code == "MARKDOWN_URL_POLLUTION"], [])

        # 4) Stage 4 proofread guardrail also rejects Markdown/URL hallucination
        ok, _, err = _validate_and_normalize_proofread_revision(
            unit,
            doc,
            "米娅眼睛直打转。",
            "米娅眼睛直打转。![img](https://example.com/a.png)",
            reason="润色",
        )
        self.assertFalse(ok)
        self.assertEqual(err, "markdown_url_pollution")

    def test_residual_kana_warning_and_script_hard_checks(self) -> None:
        u1 = TextUnit(uid="0003", source="「今日のおかずは回鍋肉だよー」", speaker="麻衣")
        u2 = TextUnit(uid="0004", source="「……っ」", speaker="ミア")
        u3 = TextUnit(uid="0005", source="「本当ね」", speaker="フィーナ")
        doc = self._make_adv_doc([u1, u2, u3])

        translated = (
            "[#0003] 【麻衣】 「今天的菜是回锅肉哦ー」\n\n"
            "[#0004] 【ミア】 「……っ」\n\n"
            "[#0005] 【フィーナ】 「真的呢」\n"
        )
        issues, cleaned_map = validate_document(doc, translated, target_encoding="gbk")
        warn_uids = [i.uid for i in issues if i.severity == "warning" and i.code == "RESIDUAL_KANA"]
        self.assertIn("0003", warn_uids)
        self.assertIn("0004", warn_uids)
        # Legal 【フィーナ】 speaker prefix must NOT trigger RESIDUAL_KANA warning
        self.assertNotIn("0005", warn_uids)

        # Layer 1 deterministic script hard checks in Stage 4 proofread
        det_flags = _script_deterministic_hard_checks([u1, u2, u3], cleaned_map)
        flagged_uids = {f["uid"] for f in det_flags}
        self.assertEqual(flagged_uids, {"0003", "0004"})


if __name__ == "__main__":
    unittest.main()
