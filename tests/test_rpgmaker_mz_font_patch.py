import json
import tempfile
import unittest
from pathlib import Path

from adapters.rpg.rpgmaker_mv_mz import RpgMakerMvMzAdapter, patch_mv_mz_workspace_font
from core.models import InjectOptions
from core.workspace import GameWorkspace


class TestRpgMakerMzFontPatch(unittest.TestCase):
    def _build_mz_workspace(self, root: Path):
        game_dir = root / "game"
        (game_dir / "data").mkdir(parents=True)
        (game_dir / "css").mkdir(parents=True)
        (game_dir / "js").mkdir(parents=True)
        (game_dir / "js" / "rmmz_core.js").write_text("// mz", encoding="utf-8")
        (game_dir / "css" / "game.css").write_text("body { margin: 0; }\n", encoding="utf-8")

        sys_obj = {
            "gameTitle": "シスターズコンパス",
            "advanced": {
                "mainFontFilename": "pandabakery.woff",
                "numberFontFilename": "pandabakery.woff",
                "fallbackFonts": "Verdana, sans-serif",
            },
            "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
        }
        (game_dir / "data" / "System.json").write_text(
            json.dumps(sys_obj, ensure_ascii=False), encoding="utf-8"
        )

        ws = GameWorkspace(str(root / "ws"))
        adapter = RpgMakerMvMzAdapter()
        adapter.extract(game_dir, ws)
        return game_dir, ws, adapter

    def test_mz_font_patch_enable_preserves_translation_and_disable_restores(self):
        with tempfile.TemporaryDirectory() as td:
            _, ws, _ = self._build_mz_workspace(Path(td))

            # Simulate an already translated System.json in patch output
            out_sys = ws.patch_output_dir / "data" / "System.json"
            out_sys.parent.mkdir(parents=True, exist_ok=True)
            translated_sys = json.loads((ws.unpacked_dir / "data" / "System.json").read_text(encoding="utf-8"))
            translated_sys["gameTitle"] = "姐妹罗盘"
            out_sys.write_text(json.dumps(translated_sys, ensure_ascii=False), encoding="utf-8")

            res = patch_mv_mz_workspace_font(ws, enabled=True, font_preset="ms_yahei")
            self.assertTrue(res["ok"])
            self.assertTrue(res["is_mz"])
            self.assertIn("css/game.css", res["output_files"])
            self.assertIn("data/System.json", res["output_files"])

            css_text = (ws.patch_output_dir / "css" / "game.css").read_text(encoding="utf-8")
            self.assertIn("font-family: rmmz-mainfont;", css_text)
            self.assertIn("font-family: rmmz-numberfont;", css_text)
            self.assertIn('local("Microsoft YaHei")', css_text)

            patched_sys = json.loads(out_sys.read_text(encoding="utf-8"))
            self.assertEqual(patched_sys["gameTitle"], "姐妹罗盘")
            self.assertEqual(patched_sys["advanced"]["mainFontFilename"], "")
            self.assertEqual(patched_sys["advanced"]["numberFontFilename"], "")
            self.assertIn('"Microsoft YaHei"', patched_sys["advanced"]["fallbackFonts"])

            # Disable should restore original font filenames while preserving translated gameTitle
            res_off = patch_mv_mz_workspace_font(ws, enabled=False, font_preset="ms_yahei")
            self.assertTrue(res_off["ok"])
            css_off = (ws.patch_output_dir / "css" / "game.css").read_text(encoding="utf-8")
            self.assertNotIn("GameLoc Chinese Font Patch Start", css_off)
            restored_sys = json.loads(out_sys.read_text(encoding="utf-8"))
            self.assertEqual(restored_sys["gameTitle"], "姐妹罗盘")
            self.assertEqual(restored_sys["advanced"]["mainFontFilename"], "pandabakery.woff")
            self.assertEqual(restored_sys["advanced"]["fallbackFonts"], "Verdana, sans-serif")

    def test_mz_inject_reapplies_saved_font_patch(self):
        with tempfile.TemporaryDirectory() as td:
            _, ws, adapter = self._build_mz_workspace(Path(td))
            manifest = ws.load_manifest()
            manifest.adapter_meta["rpg_font"] = {
                "enabled": True,
                "preset": "ms_yahei",
                "custom": "",
            }
            ws.save_manifest(manifest)

            docs = ws.load_all_document_maps()
            translated = {
                d.doc_id: {u.uid: "姐妹罗盘" if u.source == "シスターズコンパス" else u.source for u in d.units}
                for d in docs
            }
            outputs = adapter.inject(ws, translated, InjectOptions(extra={"partial": True}))
            rel_outs = {p.relative_to(ws.patch_output_dir).as_posix() for p in outputs}
            self.assertIn("css/game.css", rel_outs)
            self.assertIn("data/System.json", rel_outs)

            out_sys = json.loads((ws.patch_output_dir / "data" / "System.json").read_text(encoding="utf-8"))
            self.assertEqual(out_sys["gameTitle"], "姐妹罗盘")
            self.assertEqual(out_sys["advanced"]["mainFontFilename"], "")
            self.assertIn('"Microsoft YaHei"', out_sys["advanced"]["fallbackFonts"])

    def test_mz_font_patch_autocloses_unclosed_css_brace(self):
        with tempfile.TemporaryDirectory() as td:
            game_dir, ws, _ = self._build_mz_workspace(Path(td))
            broken_css = "#_111_submit{\n  background: rgba(0,0,0,0.5);\n"
            (game_dir / "css" / "game.css").write_text(broken_css, encoding="utf-8")

            res = patch_mv_mz_workspace_font(ws, enabled=True, font_preset="ms_yahei")
            self.assertTrue(res["ok"])
            css_text = (ws.patch_output_dir / "css" / "game.css").read_text(encoding="utf-8")
            marker = "/* GameLoc Chinese Font Patch Start */"
            self.assertIn(marker, css_text)
            before_patch = css_text.split(marker, 1)[0]
            self.assertEqual(before_patch.count("{"), before_patch.count("}"))


if __name__ == "__main__":
    unittest.main()
