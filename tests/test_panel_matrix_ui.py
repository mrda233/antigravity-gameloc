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
        m = re.search(r"(?m)^\.mx-pr-legend\s*\{([^}]*)\}", self.html)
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

    def test_large_view_mode_seg_defaults_all_and_controls_modes(self):
        self.assertIn('id="mx-view-mode-seg"', self.html)
        self.assertIn('class="seg-btn active" data-mode="all">全部</button>', self.html)
        self.assertIn('class="seg-btn" data-mode="split">分栏</button>', self.html)
        self.assertIn('class="seg-btn" data-mode="single">单文件</button>', self.html)
        self.assertIn('id="mx-single-doc-bar"', self.html)
        self.assertIn('id="btn-mx-doc-prev"', self.html)
        self.assertIn('id="btn-mx-doc-next"', self.html)
        self.assertIn('id="mx-doc-pos"', self.html)
        self.assertIn('localStorage.getItem("gameloc_mx_view_mode")', self.html)
        self.assertIn('return MX_VIEW_MODES.includes(saved) ? saved : "all";', self.html)
        self.assertIn('const effectiveMode = (mxViewMode === "split" && !canSplit) ? "all" : mxViewMode;', self.html)
        self.assertIn('if (effectiveMode === "split") {', self.html)
        self.assertNotIn("mx-split-toggle", self.html)
        self.assertNotIn("mx-show-all", self.html)
        self.assertNotIn("mx-single-controls", self.html)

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

    def test_matrix_three_state_filter_segs_and_chunk_manual_ui(self):
        for seg_id in (
            "mx-db-filter-seg",
            "mx-large-filter-seg",
            "mx-primary-filter-seg",
            "mx-maps-filter-seg",
            "mx-small-filter-seg",
        ):
            self.assertIn(f'id="{seg_id}"', self.html)
        for old_id in (
            "btn-mx-db-only-abn",
            "btn-mx-only-abn",
            "btn-mx-primary-only-abn",
            "btn-mx-maps-only-abn",
            "btn-mx-small-only-abn",
        ):
            self.assertNotIn(old_id, self.html)
        self.assertIn('id="modal-chunk-import-panel"', self.html)
        self.assertIn('id="btn-chunk-toggle-import"', self.html)
        self.assertIn('id="btn-chunk-copy-paired"', self.html)
        self.assertIn('id="btn-chunk-import-preview"', self.html)
        self.assertIn('id="btn-chunk-import-apply"', self.html)
        self.assertIn('id="modal-retrans-confirm"', self.html)
        self.assertIn('id="btn-retrans-preserve"', self.html)
        self.assertIn('id="btn-retrans-overwrite"', self.html)
        self.assertIn('id="btn-retrans-cancel"', self.html)


if __name__ == "__main__":
    unittest.main()
