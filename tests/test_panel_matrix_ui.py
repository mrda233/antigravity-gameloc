import os
import re
import unittest


class PanelMatrixUITests(unittest.TestCase):
    def setUp(self):
        panel_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "mcp_app",
            "panel.html",
        )
        with open(panel_path, "r", encoding="utf-8") as f:
            self.html = f.read()

    def test_proofread_legend_always_visible(self):
        # .mx-pr-legend should be visible by default rather than display: none
        m = re.search(r"\.mx-pr-legend\s*\{([^}]*)\}", self.html)
        self.assertIsNotNone(m)
        self.assertIn("display: inline-flex", m.group(1))
        self.assertNotIn("display: none", m.group(1))

        # updateProofreadLegend should always update counts and never toggle off on zero
        fn_match = re.search(
            r"function updateProofreadLegend\(prefix, counts\)\s*\{(.*?)\n  \}",
            self.html,
            re.S,
        )
        self.assertIsNotNone(fn_match)
        body = fn_match.group(1)
        self.assertNotIn('classList.toggle("show", hasPr)', body)
        self.assertIn('classList.add("show")', body)
        for suffix in ("pr-checking", "pr-flagged", "pr-reviewing", "pr-passed", "pr-fixed"):
            self.assertIn(suffix, body)

    def test_large_split_toggle_defaults_on_and_controls_split(self):
        self.assertIn('id="mx-split-toggle-wrap"', self.html)
        self.assertIn('id="mx-split-toggle" checked', self.html)
        self.assertIn('localStorage.getItem("gameloc_mx_split_enabled")', self.html)
        self.assertIn("return saved === null ? true : saved !== \"0\"", self.html)
        self.assertIn("const useSplit = !!(sp.enabled && mxSplitEnabled);", self.html)
        self.assertIn("if (useSplit) {", self.html)

    def test_font_card_order_and_dual_font_gate(self):
        ui_pos = self.html.find('主字体（UI）')
        body_pos = self.html.find('id="body-font-row"')
        self.assertGreater(ui_pos, -1)
        self.assertGreater(body_pos, ui_pos)
        self.assertIn('id="sel-body-font" style="flex:1;min-width:0;" disabled', self.html)
        self.assertIn('const DUAL_FONT_SUPPORTED_ADAPTERS = new Set(["eushully_sys4", "artemis_pfs"]);', self.html)
        self.assertIn('$("sel-body-font").disabled = !dualFontSupported;', self.html)

    def test_font_none_option_and_empty_interactivity_guard(self):
        self.assertEqual(self.html.count('<option value="none">不注入（保留游戏原字体）</option>'), 2)
        self.assertIn("function isFontSelectionEmpty()", self.html)
        self.assertIn("function syncFontActionInteractivity()", self.html)
        self.assertIn("if (chk) chk.disabled = actionsDisabled;", self.html)
        self.assertIn("if (btn) btn.disabled = actionsDisabled;", self.html)


if __name__ == "__main__":
    unittest.main()
