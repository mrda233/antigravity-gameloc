"""Comprehensive round-trip tests for TyranoScript / Electron ASAR adapter."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from adapters.adv.tyrano_asar import (
    TyranoAsarAdapter,
    build_asar_from_files,
    extract_asar_files,
    read_asar_header,
    list_asar_files,
)
from core.models import InjectOptions
from core.validator import validate_workspace
from core.workspace import GameWorkspace


def _read_asar_entry(asar_path: Path, rel_path: str) -> bytes:
    tree, base = read_asar_header(asar_path)
    idx = {p: (off, sz, unp) for p, off, sz, unp in list_asar_files(tree)}
    off, sz, _ = idx[rel_path]
    with asar_path.open("rb") as f:
        f.seek(base + off)
        return f.read(sz)


class TestTyranoAsarAdapter(unittest.TestCase):
    def _make_sample_files(self) -> dict[str, bytes]:
        scene_ks = (
            "; comment\r\n"
            "*start\r\n"
            "[title name=\"無人島社員旅行記\"]\r\n"
            "[chara_new name=\"tkm\" jname=\"拓海\" storage=\"tkm.png\"]\r\n"
            "[ptext layer=\"1\" text=\"生存日数\" x=\"10\"]\r\n"
            "[ptext layer=\"1\" text=\"&sf.day_label\" x=\"20\"]\r\n"
            "[dialog type=\"confirm\" text=\"終了しますか？\" label_ok=\"&sf.yes_no[0]\"]\r\n"
            "[battle_log_show text=\"敵が現れた！\"]\r\n"
            "[p_notify text=\"アイテムを入手した\"]\r\n"
            "@glink text=\"森を探索する\" target=\"*forest\"\r\n"
            "#tkm\t\t「ここにいる4人全員でしましょう」[p]\r\n"
            "#\t\t波の音だけが静かに響いていた。[p]\r\n"
            "#ymn\r\n"
            "先輩、こっちです！[l][r]\r\n"
            "#\r\n"
            "通常のナレーション。[p]\r\n"
        ).encode("utf-8")

        system_text_ks = (
            "[iscript]\r\n"
            "// コメント内の「日本語」は無視\r\n"
            "/* ブロックコメント内の「日本語」も無視 */\r\n"
            "sf.text_ui = [\r\n"
            "  [0, \"日目\"],\r\n"
            "  [1, '満腹度がゼロになりました'],\r\n"
            "  [2, \"data/image/背景.png\"],\r\n"
            "  [3, \"効果音.ogg\"],\r\n"
            "];\r\n"
            "sf.obj = {\"キー名\": \"値のテキスト\", ok: (a ? \"はい\" : \"いいえ\")};\r\n"
            "[endscript]\r\n"
        ).encode("utf-8")

        untouched_ks = (
            "#ymn\r\n"
            "未翻訳シナリオのテキスト。[p]\r\n"
        ).encode("utf-8")

        lang_js = (
            "window.tyrano_lang = {\r\n"
            "    word: {\r\n"
            "        go_title: \"タイトルに戻ります。よろしいですか？\",\r\n"
            "        not_saved: \"NO DATA\",\r\n"
            "        line: \"{ line }行目\",\r\n"
            "        undefined_tag: \"タグ「{ name }」は存在しません。\",\r\n"
            "        preload_failure_sound: '音声ファイル「{ src }」が見つかりません。\\n./data/bgm/test.mp3',\r\n"
            "    },\r\n"
            "    novel: {\r\n"
            "        file_menu_button_save: \"menu_button_save.gif\",\r\n"
            "        error_occurred: \"error occurred\",\r\n"
            "    },\r\n"
            "};\r\n"
        ).encode("utf-8")

        return {
            "tyrano/tyrano.js": b"// tyrano marker\n",
            "tyrano/lang.js": lang_js,
            "data/scenario/scene1.ks": scene_ks,
            "data/scenario/system/text.ks": system_text_ks,
            "data/scenario/untouched.ks": untouched_ks,
        }

    def test_asar_full_roundtrip_all_5_enhancements(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            asar_path = game_dir / "resources" / "app.asar"
            asar_path.parent.mkdir(parents=True, exist_ok=True)
            asar_path.write_bytes(build_asar_from_files(self._make_sample_files()))

            adapter = TyranoAsarAdapter()
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            self.assertEqual(det.adapter_name, "tyrano_asar")

            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}

            # 1. Classification: system/text.ks & tyrano/lang.js are database; scene1 & untouched are script
            self.assertIn("ks_system_text", by_id)
            self.assertEqual(by_id["ks_system_text"].doc_kind, "database")
            self.assertEqual(by_id["ks_system_text"].rel_txt_path, "database/system/text.txt")

            self.assertIn("db_tyrano_lang", by_id)
            self.assertEqual(by_id["db_tyrano_lang"].doc_kind, "database")
            self.assertEqual(by_id["db_tyrano_lang"].rel_txt_path, "database/tyrano_lang.txt")

            self.assertIn("ks_scene1", by_id)
            self.assertEqual(by_id["ks_scene1"].doc_kind, "script")

            mf = ws.load_manifest()
            self.assertEqual(mf.stats["database_documents"], 2)
            self.assertEqual(mf.stats["script_documents"], 2)

            # 2. Check scene1 extractions: tag attrs, skipped '&' exprs, inline #speaker\t\t lines
            s1_units = by_id["ks_scene1"].units
            s1_sources = [u.source for u in s1_units]
            for expected in (
                "無人島社員旅行記",
                "拓海",
                "生存日数",
                "終了しますか？",
                "敵が現れた！",
                "アイテムを入手した",
                "森を探索する",
                "「ここにいる4人全員でしましょう」",
                "波の音だけが静かに響いていた。",
                "先輩、こっちです！",
                "通常のナレーション。",
            ):
                self.assertIn(expected, s1_sources)
            # &-prefixed JS expressions must be skipped
            self.assertNotIn("&sf.day_label", s1_sources)
            self.assertNotIn("&sf.yes_no[0]", s1_sources)
            # Verify speakers on inline #tkm\t\t and #\t\t lines
            tkm_unit = next(u for u in s1_units if u.source == "「ここにいる4人全員でしましょう」")
            self.assertEqual(tkm_unit.speaker, "tkm")
            nar_unit = next(u for u in s1_units if u.source == "波の音だけが静かに響いていた。")
            self.assertIsNone(nar_unit.speaker)

            # 3. Check [iscript] extraction: comments, resource paths, object keys excluded; ternary kept
            sys_sources = [u.source for u in by_id["ks_system_text"].units]
            self.assertEqual(sys_sources, ["日目", "満腹度がゼロになりました", "値のテキスト", "はい", "いいえ"])

            # 4. Check tyrano/lang.js extraction & placeholder tokens
            lang_units = by_id["db_tyrano_lang"].units
            lang_sources = [u.source for u in lang_units]
            self.assertIn("タイトルに戻ります。よろしいですか？", lang_sources)
            self.assertIn("{ line }行目", lang_sources)
            self.assertIn("タグ「{ name }」は存在しません。", lang_sources)
            self.assertNotIn("NO DATA", lang_sources)
            self.assertNotIn("menu_button_save.gif", lang_sources)
            tag_unit = next(u for u in lang_units if "{ name }" in u.source)
            self.assertIn("{ name }", tag_unit.tokens)
            src_unit = next(u for u in lang_units if "{ src }" in u.source)
            self.assertIn("{ src }", src_unit.tokens)

            # Translate (include quotes and newlines to test escaping)
            repl = {
                "無人島社員旅行記": '无人岛"团建"记',
                "拓海": "拓海",
                "生存日数": "生存天数",
                "終了しますか？": "确定要退出吗？",
                "敵が現れた！": "敌人出现了！",
                "アイテムを入手した": "获得了道具",
                "森を探索する": "探索森林",
                "「ここにいる4人全員でしましょう」": "「我们这里的4个人一起吧」",
                "波の音だけが静かに響いていた。": "只有海浪声静静回荡。",
                "先輩、こっちです！": "前辈，这边！",
                "通常のナレーション。": "普通旁白。",
                "日目": '第"X"天',
                "満腹度がゼロになりました": "饱食度归零了\n注意'体力'",
                "値のテキスト": "数值文本",
                "はい": "是",
                "いいえ": "否",
                "タイトルに戻ります。よろしいですか？": "确定返回标题吗？",
                "{ line }行目": "第{ line }行",
                "タグ「{ name }」は存在しません。": "标签「{ name }」不存在。",
                "音声ファイル「{ src }」が見つかりません。\n./data/bgm/test.mp3": "找不到音频「{ src }」\n'提示'",
                "未翻訳シナリオのテキスト。": "未翻剧本。",
            }
            for doc in docs:
                txt = ws.to_translate_path(doc).read_text(encoding="utf-8")
                for k, v in repl.items():
                    txt = txt.replace(k, v)
                dst = ws.translated_path(doc)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(txt, encoding="utf-8")

            report, parsed_docs = validate_workspace(ws)
            self.assertTrue(report.ok, report.issues)

            outputs = adapter.inject(ws, parsed_docs)
            # 5. In asar mode, ONLY 05_patch_output/resources/app.asar should be produced (no loose .ks)
            out_asar = ws.patch_output_dir / "resources" / "app.asar"
            self.assertEqual(outputs, [out_asar])
            self.assertTrue(out_asar.is_file())
            self.assertFalse((ws.patch_output_dir / "data").exists())
            self.assertFalse((ws.patch_output_dir / "tyrano").exists())

            # Re-parse repacked app.asar and verify contents
            out_scene = _read_asar_entry(out_asar, "data/scenario/scene1.ks").decode("utf-8")
            self.assertIn('[title name="无人岛”团建”记"]\r\n', out_scene)
            self.assertIn('[ptext layer="1" text="&sf.day_label" x="20"]\r\n', out_scene)
            self.assertIn('#tkm\t\t「我们这里的4个人一起吧」[p]\r\n', out_scene)
            self.assertIn('#\t\t只有海浪声静静回荡。[p]\r\n', out_scene)
            self.assertIn('@glink text="探索森林" target="*forest"\r\n', out_scene)

            out_sys = _read_asar_entry(out_asar, "data/scenario/system/text.ks").decode("utf-8")
            self.assertIn('[0, "第\\"X\\"天"]', out_sys)
            self.assertIn("[1, '饱食度归零了\\n注意\\'体力\\'']", out_sys)
            self.assertIn('{"キー名": "数值文本", ok: (a ? "是" : "否")}', out_sys)
            self.assertIn('"data/image/背景.png"', out_sys)

            out_lang = _read_asar_entry(out_asar, "tyrano/lang.js").decode("utf-8")
            self.assertIn('go_title: "确定返回标题吗？"', out_lang)
            self.assertIn('line: "第{ line }行"', out_lang)
            self.assertIn("preload_failure_sound: '找不到音频「{ src }」\\n\\'提示\\''", out_lang)
            self.assertIn('file_menu_button_save: "menu_button_save.gif"', out_lang)

    def test_partial_preview_patch_and_loose_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Partial preview patch in ASAR mode
            game_dir = root / "game_asar"
            ws_dir = root / "ws_asar"
            asar_path = game_dir / "resources" / "app.asar"
            asar_path.parent.mkdir(parents=True, exist_ok=True)
            asar_path.write_bytes(build_asar_from_files(self._make_sample_files()))

            adapter = TyranoAsarAdapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}

            # Only provide translations for db_tyrano_lang; omit ks_scene1/ks_system_text/ks_untouched
            only_lang = {
                "db_tyrano_lang": {u.uid: u.source.replace("タイトル", "标题") for u in by_id["db_tyrano_lang"].units}
            }
            with self.assertRaises(RuntimeError):
                adapter.inject(ws, only_lang)

            outputs = adapter.inject(ws, only_lang, InjectOptions(extra={"partial": True}))
            out_asar = ws.patch_output_dir / "resources" / "app.asar"
            self.assertEqual(outputs, [out_asar])
            self.assertIn("标题に戻ります", _read_asar_entry(out_asar, "tyrano/lang.js").decode("utf-8"))
            # Untouched script remains byte-for-byte identical
            self.assertEqual(
                _read_asar_entry(out_asar, "data/scenario/untouched.ks"),
                self._make_sample_files()["data/scenario/untouched.ks"],
            )

            # 2. Loose mode still writes loose files
            loose_dir = root / "game_loose"
            ws_loose = GameWorkspace(root / "ws_loose")
            for rel, raw in self._make_sample_files().items():
                fp = loose_dir / Path(rel)
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(raw)
            docs_l = adapter.extract(loose_dir, ws_loose)
            by_id_l = {d.doc_id: d for d in docs_l}
            only_lang_l = {
                "db_tyrano_lang": {u.uid: u.source for u in by_id_l["db_tyrano_lang"].units}
            }
            outs_l = adapter.inject(ws_loose, only_lang_l, InjectOptions(extra={"partial": True}))
            self.assertEqual(outs_l, [ws_loose.patch_output_dir / "tyrano" / "lang.js"])
            self.assertTrue((ws_loose.patch_output_dir / "tyrano" / "lang.js").is_file())

    def test_quote_aware_bracket_tags_and_lang_header_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"

            tricky_ks = (
                '[ptext name="header" layer="0" text="&f.day + sf.text_home_ui[0][1]" x="-14" y="3" size="25" width="200" align="center"]\r\n'
                '[if exp="f.item[0]==null"]\r\n'
                "[image storage=\"&'icon/' + f.item[0][1] + '.png'\" x=\"472\" y=\"659\"]\r\n"
                '[endif]\r\n'
                '#hnt\t\t「こんにちは、[ruby text="ひなた" x="11"]陽向です」[p]\r\n'
                '[r]「ありがとう」[p]\r\n'
            ).encode("utf-8")

            files = self._make_sample_files()
            files["data/scenario/tricky.ks"] = tricky_ks
            asar_path = game_dir / "resources" / "app.asar"
            asar_path.parent.mkdir(parents=True, exist_ok=True)
            asar_path.write_bytes(build_asar_from_files(files))

            adapter = TyranoAsarAdapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}

            tricky_units = by_id["ks_tricky"].units
            self.assertEqual(
                [u.source for u in tricky_units],
                [
                    '「こんにちは、[ruby text="ひなた" x="11"]陽向です」',
                    "「ありがとう」",
                ],
            )
            self.assertEqual(tricky_units[0].speaker, "hnt")

            # Verify no code fragments leaked
            for u in tricky_units:
                self.assertNotIn("==null", u.source)
                self.assertNotIn('x="-14"', u.source)
                self.assertNotIn("icon/", u.source)

            # Verify tyrano_lang.txt emits ### tyrano_lang.word only once
            lang_txt = ws.to_translate_path(by_id["db_tyrano_lang"]).read_text(encoding="utf-8")
            self.assertEqual(lang_txt.count("### tyrano_lang.word"), 1)


if __name__ == "__main__":
    unittest.main()
