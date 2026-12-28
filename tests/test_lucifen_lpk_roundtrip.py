"""Unit tests for pure-Python Lucifen LPK1/SOB0 adapter."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.lucifen_lpk import (
    LucifenLpkAdapter,
    Sob0Script,
    _extract_sob0_items,
    _sob_group_key,
    build_lpk_archive,
    decrypt_lpk_content,
    encrypt_lpk_content,
    parse_lpk_archive,
    parse_sob0,
    patch_ll_app_inf_gbk,
    patch_lucifen_exe_gbk,
    rebuild_sob0_with_translations,
    repack_lpk_archive,
    serialize_sob0,
)
from adapters.registry import create_default_registry
from core.models import InjectOptions
from core.workspace import GameWorkspace


def _make_synthetic_sob0() -> bytes:
    """Build a minimal valid SOB0 script with 1 title + 3 dialogue messages."""
    code = bytearray(0x40)
    data = bytearray()

    def _add_plain(s: str) -> int:
        off = len(code) + len(data)
        data.extend(s.encode("cp932") + b"\x00")
        return off

    def _add_msg(msg_id: int, s: str) -> int:
        off = len(code) + len(data)
        data.append(0)
        data.extend(struct.pack("<H", msg_id))
        data.extend(s.encode("cp932") + b"\x00")
        return off

    off_title = _add_plain("前奏　～テスト～")
    off_m0 = _add_msg(0, "#樹\\ITU0000$&「テスト台詞です」$")
    off_m1 = _add_msg(1, "#稟$&<8>\\「びっくりした！\\\u3000二行目です」$")
    off_m2 = _add_msg(2, "\u3000ナレーション文章です。$")

    subtables = [
        [],
        [],
        [],
        [],
        [
            (0x04, off_title),
            (0x10, off_m0),
            (0x1C, off_m1),
            (0x28, off_m2),
        ],
    ]
    sob = Sob0Script(subtables=subtables, code_size=len(code), body=bytes(code) + bytes(data))
    return serialize_sob0(sob)


class TestLucifenLpkRoundtrip(unittest.TestCase):
    def test_content_crypto_involution(self) -> None:
        sample = bytes(range(256)) + b"SOB0_EXTRA_TAIL_BYTES"
        key = 0x12345678
        enc = encrypt_lpk_content(bytearray(sample), is_enc=1, flag_enc2=1, content_key=key)
        self.assertNotEqual(bytes(enc), sample)
        dec = decrypt_lpk_content(bytearray(enc), is_enc=1, flag_enc2=1, content_key=key)
        self.assertEqual(bytes(dec), sample)

    def test_lpk_archive_build_parse_repack(self) -> None:
        sob_a = _make_synthetic_sob0()
        raw_bin = b"DUMMY_CONFIG_DATA_1234567890"
        lpk_bytes = build_lpk_archive(
            [("0613_00.sob", sob_a), ("config.dat", raw_bin)],
            base_name="SCRIPT",
        )
        arc = parse_lpk_archive(lpk_bytes, base_name="SCRIPT")
        self.assertEqual(len(arc.entries), 2)
        self.assertEqual(arc.read_by_name("0613_00.sob"), sob_a)
        self.assertEqual(arc.read_by_name("config.dat"), raw_bin)

        repacked = repack_lpk_archive(arc, {"0613_00.sob": sob_a + b"\x00"})
        arc2 = parse_lpk_archive(repacked, base_name="SCRIPT")
        self.assertEqual(arc2.read_by_name("0613_00.sob"), sob_a + b"\x00")
        self.assertEqual(arc2.read_by_name("config.dat"), raw_bin)

    def test_adapter_extract_and_inject_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()

            sob_bytes = _make_synthetic_sob0()
            lpk_bytes = build_lpk_archive([("0613_00.sob", sob_bytes)], base_name="SCRIPT")
            (game_dir / "SCRIPT.LPK").write_bytes(lpk_bytes)

            # Registry detection
            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best[0].name, "lucifen_lpk")

            adapter = LucifenLpkAdapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)

            doc_ids = {d.doc_id for d in docs}
            self.assertIn("db_names", doc_ids)
            self.assertIn("script_common_06", doc_ids)

            db_doc = next(d for d in docs if d.doc_id == "db_names")
            self.assertEqual([u.source for u in db_doc.units], ["樹", "稟"])

            sc_doc = next(d for d in docs if d.doc_id == "script_common_06")
            self.assertEqual(len(sc_doc.units), 4)
            self.assertEqual(sc_doc.units[0].source, "前奏　～テスト～")
            self.assertEqual(sc_doc.units[1].speaker, "樹")
            self.assertEqual(sc_doc.units[2].source, "「びっくりした！\n　二行目です」")

            translated_docs = {
                "db_names": {"0001": "树", "0002": "禀"},
                "script_common_06": {
                    "0001": "前奏　～测试标题～",
                    "0002": "「这是测试台词」",
                    "0003": "「吓我一跳！\n　这是第二行」",
                    "0004": "　这是旁白句子。",
                },
            }
            outputs = adapter.inject(ws, translated_docs)
            self.assertEqual(len(outputs), 1)
            self.assertEqual(outputs[0].name, "SCRIPT.LPK")

            # Verify injected SOB0 decodes cleanly with GBK translations & restored control tags
            out_arc = parse_lpk_archive(outputs[0].read_bytes(), base_name="SCRIPT")
            out_sob = parse_sob0(out_arc.read_by_name("0613_00.sob"))
            relocs = dict(out_sob.subtables[4])

            def _read_str(off: int, is_msg: bool) -> str:
                start = off + 3 if is_msg else off
                end = out_sob.body.find(b"\x00", start)
                return out_sob.body[start:end].decode("gbk")

            self.assertEqual(_read_str(relocs[0x04], False), "前奏　～测试标题～")
            self.assertEqual(_read_str(relocs[0x10], True), "#树\\ITU0000$&「这是测试台词」$")
            self.assertEqual(_read_str(relocs[0x1C], True), "#禀$&<8>\\「吓我一跳！\\　这是第二行」$")
            self.assertEqual(_read_str(relocs[0x28], True), "　这是旁白句子。$")

    def test_patch_lucifen_exe_gbk(self) -> None:
        fake_exe = (
            b"\x90" * 16
            + b"\x6A\x00\x6A\x00\x6A\x00\x6A\x00\x68\x80\x00\x00\x00\x6A\x00\x6A\x00\x6A\x00\x6A\x00"
            + b"\xC7\x42\x1C\x90\x01\x00\x00\xC6\x42\x23\x80"
            + b"\x3C\x81\x72\x04\x3C\x9F\x76\x08\x3C\xE0\x72\x10\x3C\xFC\x77\x0C"
            + b"\x80\xF9\x81\x72\x05\x80\xF9\x9F\x76\x0A\x80\xF9\xE0\x72\x0C\x80\xF9\xFC\x77\x07"
            + "ＭＳ ゴシック".encode("cp932") + b"\x00"
        )
        patched, stats = patch_lucifen_exe_gbk(fake_exe)
        self.assertEqual(stats["createfont_patched"], 1)
        self.assertEqual(stats["logfont_patched"], 1)
        self.assertEqual(stats["sjis_checks_patched"], 2)
        self.assertEqual(stats["fonts_patched"], 1)
        self.assertEqual(len(patched), len(fake_exe))
        self.assertIn(b"\x68\x86\x00\x00\x00", patched)
        self.assertIn(b"\xC6\x42\x23\x86", patched)
        self.assertIn(b"\x3C\xFE", patched)
        self.assertIn("黑体".encode("gbk") + b"\x00", patched)

    def test_sob2_binary_filter_and_ll_app_inf(self) -> None:
        # 1. SOB2 magic preservation + binary blob & font name filtering
        code = bytearray(0x20)
        data = bytearray()
        off_ok = len(code) + len(data)
        data.extend("ゲームを終了します。\nよろしいですか？".encode("cp932") + b"\x00")
        off_font = len(code) + len(data)
        data.extend("ＭＳ ゴシック".encode("cp932") + b"\x00")
        off_bin = len(code) + len(data)
        data.extend(b"\x82\xA0\xFF\xFE\x01\x02\x00")  # invalid cp932 + control chars

        sob2 = Sob0Script(
            subtables=[[], [], [], [], [(0x04, off_ok), (0x08, off_font), (0x0C, off_bin)]],
            code_size=len(code),
            body=bytes(code) + bytes(data),
            magic=b"SOB2",
        )
        raw2 = serialize_sob0(sob2)
        self.assertTrue(raw2.startswith(b"SOB2"))
        parsed2 = parse_sob0(raw2)
        self.assertEqual(parsed2.magic, b"SOB2")
        items = _extract_sob0_items(parsed2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "ゲームを終了します。\nよろしいですか？")

        rebuilt2 = rebuild_sob0_with_translations(
            parsed2,
            {off_ok: {"kind": "plain", "translated": "确定要退出游戏吗？"}},
            {},
        )
        raw2_out = serialize_sob0(rebuilt2)
        self.assertTrue(raw2_out.startswith(b"SOB2"))
        parsed2_out = parse_sob0(raw2_out)
        new_off = dict(parsed2_out.subtables[4])[0x04]
        end = parsed2_out.body.find(b"\x00", new_off)
        self.assertEqual(parsed2_out.body[new_off:end].decode("gbk"), "确定要退出游戏吗？")

        # 2. ll_app.inf equal-length GBK punctuation conversion
        orig_inf = (
            b"\x01\x00\x00"
            + b"\x13SHUFFLE\x81IEssence\x81{\x00"
            + b"\x13SHUFFLE\x81IEssence\x81{\x00"
            + b"\x19Copyright (C) 2009 Navel\x00\x00"
        )
        patched_inf, cnt = patch_ll_app_inf_gbk(orig_inf)
        self.assertEqual(cnt, 2)
        self.assertEqual(len(patched_inf), len(orig_inf))
        self.assertIn("SHUFFLE！Essence＋".encode("gbk") + b"\x00", patched_inf)

    def test_incremental_inject_preserves_untouched_sob(self) -> None:
        sob_a = _make_synthetic_sob0()
        sob_b = _make_synthetic_sob0()
        lpk_bytes = build_lpk_archive(
            [("0613_00.sob", sob_a), ("0701_00.sob", sob_b)],
            base_name="SCRIPT",
        )
        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "game"
            ws_dir = Path(td) / "ws"
            game_dir.mkdir()
            (game_dir / "SCRIPT.LPK").write_bytes(lpk_bytes)

            adapter = LucifenLpkAdapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)

            # Only translate 0613_00 (script_common_06); keep db_names & script_common_07 untouched
            translated = {}
            for doc in docs:
                if doc.doc_id == "script_common_06":
                    translated[doc.doc_id] = {
                        u.uid: ("修改后的第一条" if u.uid == "0001" else u.source)
                        for u in doc.units
                    }
                else:
                    translated[doc.doc_id] = {u.uid: u.source for u in doc.units}

            outputs = adapter.inject(ws, translated)
            self.assertEqual(len(outputs), 1)
            out_arc = parse_lpk_archive(outputs[0].read_bytes(), base_name="SCRIPT")
            # Untouched 0701_00.sob must remain byte-for-byte identical
            self.assertEqual(out_arc.read_by_name("0701_00.sob"), sob_b)
            # Modified 0613_00.sob must differ and contain GBK translation
            self.assertNotEqual(out_arc.read_by_name("0613_00.sob"), sob_a)
            self.assertIn("修改后的第一条".encode("gbk"), out_arc.read_by_name("0613_00.sob"))

    def test_chapter_grouping_and_partial_preview_inject(self) -> None:
        self.assertEqual(_sob_group_key("s00_00.sob"), "chapter_s00")
        self.assertEqual(_sob_group_key("s01_01a.sob"), "chapter_s01")
        self.assertEqual(_sob_group_key("s03c_01a.sob"), "chapter_s03c")
        self.assertEqual(_sob_group_key("s04_02b.sob"), "chapter_s04")
        self.assertEqual(_sob_group_key("title.sob"), "misc")

        sob_s00 = _make_synthetic_sob0()
        sob_s01 = _make_synthetic_sob0()
        lpk_bytes = build_lpk_archive(
            [("s00_00.sob", sob_s00), ("s01_01a.sob", sob_s01)],
            base_name="SCRIPT",
        )
        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "game"
            ws_dir = Path(td) / "ws"
            game_dir.mkdir()
            (game_dir / "SCRIPT.LPK").write_bytes(lpk_bytes)

            adapter = LucifenLpkAdapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            doc_ids = {d.doc_id for d in docs}
            self.assertIn("script_chapter_s00", doc_ids)
            self.assertIn("script_chapter_s01", doc_ids)

            names_doc = next(d for d in docs if d.doc_id == "db_names")
            only_names = {
                "db_names": {u.uid: "测试角色名" for u in names_doc.units}
            }
            with self.assertRaises(RuntimeError):
                adapter.inject(ws, only_names)

            outputs = adapter.inject(ws, only_names, InjectOptions(extra={"partial": True}))
            self.assertEqual(len(outputs), 1)
            out_arc = parse_lpk_archive(outputs[0].read_bytes(), base_name="SCRIPT")
            self.assertIn("测试角色名".encode("gbk"), out_arc.read_by_name("s00_00.sob"))


if __name__ == "__main__":
    unittest.main()
