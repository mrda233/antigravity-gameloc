"""Unit tests for pure-Python Eushully AGE / SYS4 adapter."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.eushully_sys4 import (
    EushullySys4Adapter,
    Sys4BinScript,
    extract_sys4_bin_items,
    lzss_decompress_eushully,
    parse_s4_index_file,
    parse_sys4_bin,
    patch_eushully_exe_gbk,
    rebuild_sys4_bin_with_translations,
    serialize_sys4_bin,
)
from adapters.registry import create_default_registry
from core.workspace import GameWorkspace


def _lzss_store_literals(data: bytes) -> bytes:
    """Emit valid Eushully LZSS stream using literal-only blocks (flag=0xFF)."""
    out = bytearray()
    for i in range(0, len(data), 8):
        chunk = data[i : i + 8]
        out.append(0xFF)
        out.extend(chunk)
    return bytes(out)


def _encode_cp932_not_padded(text: str) -> bytes:
    raw = text.encode("cp932")
    inv = bytearray(b ^ 0xFF for b in raw)
    inv.append(0xFF)
    while len(inv) % 4 != 0:
        inv.append(0xFF)
    return bytes(inv)


def _make_synthetic_sys4_bin(kind: str = "scenario") -> bytes:
    """Build a minimal valid SYS4482 .BIN with 110+406+110 ruby chain and 402 database string."""
    strings = bytearray()
    code_words: list[int] = []

    if kind == "scenario":
        # Reserve 26 words of code:
        # [0..4]   110, 0, 0, 2, w_part1   ('「相変わらず')
        # [5..11]  406, 0, 0, 2, w_kanji, 2, w_ruby  ('鋭', 'するど')
        # [12..16] 110, 0, 0, 2, w_part2   ('いわ」')
        # [17..19] 114, 0, 0
        # [20..24] 402, 14, 0, 2, w_choice ('キャンセル')
        # [25]     0
        base_w = 26

        def add_str(s: str) -> int:
            w = base_w + (len(strings) // 4)
            strings.extend(_encode_cp932_not_padded(s))
            return w

        w_p1 = add_str("「相変わらず")
        w_kanji = add_str("鋭")
        w_ruby = add_str("するど")
        w_p2 = add_str("いわ」")
        w_choice = add_str("キャンセル")
        code_words = [
            110, 0, 0, 2, w_p1,
            406, 0, 0, 2, w_kanji, 2, w_ruby,
            110, 0, 0, 2, w_p2,
            114, 0, 0,
            402, 14, 0, 2, w_choice,
            0,
        ]
        assert len(code_words) == base_w
    else:
        base_w = 10

        def add_str(s: str) -> int:
            w = base_w + (len(strings) // 4)
            strings.extend(_encode_cp932_not_padded(s))
            return w

        w_item = add_str("治癒の水・小")
        w_desc = add_str("体力を回復する聖水")
        code_words = [
            402, 5, 1001, 2, w_item,
            402, 5, 1002, 2, w_desc,
        ]
        assert len(code_words) == base_w

    code_and_strings = struct.pack(f"<{len(code_words)}I", *code_words) + bytes(strings)
    t1_off = len(code_and_strings) // 4
    trailing = struct.pack("<3I", 10, 20, 30)  # 1 word in t1, 2 words in t3
    script = Sys4BinScript(
        magic=b"SYS4482 ",
        hdr_prefix=(1, 1, 1, 1, 1, 1, 28),
        tbl1_cnt=1,
        tbl1_off=t1_off,
        tbl2_cnt=0,
        tbl2_off=t1_off + 1,
        tbl3_cnt=2,
        tbl3_off=t1_off + 1,
        code_and_strings=code_and_strings,
        trailing_tables=trailing,
    )
    return serialize_sys4_bin(script)


def _make_synthetic_s4ic(arc_name: str, files: list[tuple[str, int, int]]) -> bytes:
    """Build a valid SYS4INI.BIN (S4IC482 ) with LZSS-packed index."""
    dec = bytearray()
    dec.extend(struct.pack("<I", 1))
    dec.extend(arc_name.encode("cp932").ljust(256, b"\x00"))
    dec.extend(struct.pack("<I", len(files)))
    for idx, (fname, off, sz) in enumerate(files):
        dec.extend(fname.encode("cp932").ljust(64, b"\x00"))
        dec.extend(struct.pack("<4I", 0, idx, off, sz))
    packed = _lzss_store_literals(bytes(dec))
    hdr = bytearray(0x12C)
    hdr[:8] = b"S4IC482 "
    return bytes(hdr) + struct.pack("<3I", len(dec), len(dec), len(packed)) + packed


class TestEushullySys4Roundtrip(unittest.TestCase):
    def test_lzss_and_s4ic_index_parse(self) -> None:
        raw_s4ic = _make_synthetic_s4ic("DATA1.ALF", [("SC1500.BIN", 0, 128), ("ITINIT.BIN", 128, 64)])
        arcs, entries = parse_s4_index_file(raw_s4ic)
        self.assertEqual(arcs, ["DATA1.ALF"])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].name, "SC1500.BIN")
        self.assertEqual((entries[1].name, entries[1].offset, entries[1].size), ("ITINIT.BIN", 128, 64))

    def test_ruby_merge_and_lossless_tail_append_rebuild(self) -> None:
        raw = _make_synthetic_sys4_bin("scenario")
        sc = parse_sys4_bin(raw)
        items = extract_sys4_bin_items(sc)
        # 110 + 406 + 110 MUST be merged into a single coherent dialogue item
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["text"], "「相変わらず鋭いわ」")
        self.assertEqual(items[0]["kind"], "dialogue")
        self.assertEqual(len(items[0]["clear_code_idxs"]), 3)
        self.assertEqual(items[1]["text"], "キャンセル")

        rebuilt = rebuild_sys4_bin_with_translations(
            sc,
            [
                {
                    "primary_code_idx": items[0]["primary_code_idx"],
                    "clear_code_idxs": items[0]["clear_code_idxs"],
                    "translated": "「还是一如既往地敏锐呢」",
                },
                {
                    "primary_code_idx": items[1]["primary_code_idx"],
                    "clear_code_idxs": [],
                    "translated": "取消",
                },
            ],
        )
        out_bytes = serialize_sys4_bin(rebuilt)
        parsed = parse_sys4_bin(out_bytes)
        self.assertEqual(parsed.trailing_tables, sc.trailing_tables)
        self.assertGreater(parsed.tbl1_off, sc.tbl1_off)

        # Verify GBK strings at new word offsets & cleared ruby/continuation operands
        def read_gbk_at(code_idx: int) -> str:
            w = struct.unpack_from("<I", parsed.code_and_strings, code_idx * 4)[0]
            bo = w * 4
            end = parsed.code_and_strings.find(b"\xFF", bo)
            return bytes(b ^ 0xFF for b in parsed.code_and_strings[bo:end]).decode("gbk")

        self.assertEqual(read_gbk_at(items[0]["primary_code_idx"]), "「还是一如既往地敏锐呢」")
        for cidx in items[0]["clear_code_idxs"]:
            self.assertEqual(read_gbk_at(cidx), "")
        self.assertEqual(read_gbk_at(items[1]["primary_code_idx"]), "取消")

    def test_adapter_detect_extract_and_incremental_inject(self) -> None:
        sc_bin = _make_synthetic_sys4_bin("scenario")
        it_bin = _make_synthetic_sys4_bin("db")
        data1 = sc_bin + it_bin
        s4ic = _make_synthetic_s4ic(
            "DATA1.ALF",
            [("SC1500.BIN", 0, len(sc_bin)), ("ITINIT.BIN", len(sc_bin), len(it_bin))],
        )

        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "game"
            ws_dir = Path(td) / "ws"
            game_dir.mkdir()
            (game_dir / "SYS4INI.BIN").write_bytes(s4ic)
            (game_dir / "DATA1.ALF").write_bytes(data1)

            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best[0].name, "eushully_sys4")

            adapter = EushullySys4Adapter()
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            doc_ids = [d.doc_id for d in docs]
            self.assertIn("db_items", doc_ids)
            self.assertIn("script_sc_ch1", doc_ids)

            # Translate db_items; keep script_sc_ch1 text identical -> both ITINIT.BIN and SC1500.BIN
            # are emitted because even identical CJK text must be re-encoded from CP932 to GBK.
            translated = {}
            for d in docs:
                if d.doc_id == "db_items":
                    translated[d.doc_id] = {
                        u.uid: ("治愈之水·小" if u.uid == "0001" else "恢复体力的圣水")
                        for u in d.units
                    }
                else:
                    translated[d.doc_id] = {u.uid: u.source for u in d.units}

            outputs = adapter.inject(ws, translated)
            self.assertEqual([p.name for p in outputs], ["ITINIT.BIN", "SC1500.BIN"])
            re_parsed = parse_sys4_bin(outputs[0].read_bytes())
            self.assertIn(bytes(b ^ 0xFF for b in "治愈之水·小".encode("gbk")), re_parsed.code_and_strings)

    def test_patch_eushully_exe_gbk_and_laa(self) -> None:
        # Minimal synthetic PE header (2 sections: code + rdata) + LOGFONTA + CreateWindowExA + JP font names
        pe = bytearray(0x400)
        pe[:2] = b"MZ"
        struct.pack_into("<I", pe, 0x3C, 0x80)
        pe[0x80:0x84] = b"PE\x00\x00"
        struct.pack_into("<H", pe, 0x80 + 6, 2)  # 2 sections
        struct.pack_into("<H", pe, 0x80 + 20, 0x20)  # opt header size
        struct.pack_into("<H", pe, 0x80 + 22, 0x0102)  # chars without LAA
        struct.pack_into("<I", pe, 0x80 + 24 + 28, 0x00400000)  # ImageBase
        # Section 0 (.text) at 0xB8: VA=0x1000, RSize=0x100, RPtr=0x200, chars=0x60000020
        struct.pack_into("<IIII", pe, 0xB8 + 8, 0x100, 0x1000, 0x100, 0x200)
        struct.pack_into("<I", pe, 0xB8 + 36, 0x60000020)
        # Section 1 (.rdata) at 0xE0: VA=0x2000, RSize=0x100, RPtr=0x300, chars=0x40000040
        struct.pack_into("<IIII", pe, 0xE0 + 8, 0x100, 0x2000, 0x100, 0x300)
        struct.pack_into("<I", pe, 0xE0 + 36, 0x40000040)
        code = (
            b"\xC7\x45\xC4\x00\x00\x00\x01\xC7\x45\xC8\x00\x00\x00\x00"
            b"\x8D\x85\xFC\xFC\xFF\xFF\x50\xB8\x08\x00\x00\x00\x68\xA4\x60\x66\x00\x0F\x45\xC1\x50\xFF\x15\xB8\x05\x67\x00"
        )
        pe[0x200 : 0x200 + len(code)] = code
        rdata_prefix = "ＭＳ ゴシック".encode("cp932") + b"\x00" + b"MS UI Gothic\x00"
        pe[0x300 : 0x300 + len(rdata_prefix)] = rdata_prefix

        patched, stats = patch_eushully_exe_gbk(bytes(pe), enable_laa=True, window_title="天冥的征服者")
        self.assertEqual(stats["laa_patched"], 1)
        self.assertEqual(stats["logfont_patched"], 1)
        self.assertEqual(stats["fonts_patched"], 2)
        self.assertEqual(stats["title_patched"], 1)
        self.assertEqual(struct.unpack_from("<H", patched, 0x80 + 22)[0], 0x0122)
        self.assertIn(b"\xC7\x45\xC4\x00\x00\x00\x86", patched)
        self.assertIn("黑体".encode("gbk") + b"\x00", patched)
        self.assertIn(b"SimHei\x00", patched)
        self.assertIn("天冥的征服者".encode("gbk") + b"\x00", patched)

    def test_skip_opcode85_immediate2_followed_by_opcode402(self) -> None:
        # Reproduce GSINIT.BIN / LAINIT.BIN collision:
        # [85, 3, var_id, 0, 2] immediately followed by [402, 5, var_id, 2, str_off]
        # where word 402 in the file happens to decode as valid CP932 Japanese text.
        code_words = [
            85, 3, 1140643, 0, 2,
            402, 5, 24017, 2, 0,  # placeholder str_off at idx 9
        ]
        # Pad code area up to word 402 so word 402 lands at the start of the string pool
        while len(code_words) < 402:
            code_words.append(0)
        code_words[9] = 402

        body = bytearray(struct.pack(f"<{len(code_words)}I", *code_words))
        body.extend(_encode_cp932_not_padded("空"))
        total_words = len(body) // 4
        hdr = struct.pack("<13I", 1, 1, 1, 1, 1, 1, 28, 0, total_words, 0, total_words, 0, total_words)
        raw = b"SYS4482 " + hdr + bytes(body)

        sc = parse_sys4_bin(raw)
        items = extract_sys4_bin_items(sc)
        # Must extract ONLY the real string at idx 9, NOT the opcode 402 at idx 5
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["primary_code_idx"], 9)

        # Even if a legacy map tries to patch idx 5 (opcode 402), rebuild must refuse to overwrite it
        rebuilt = rebuild_sys4_bin_with_translations(
            sc,
            [
                {"primary_code_idx": 5, "clear_code_idxs": [], "translated": "错误覆写"},
                {"primary_code_idx": 9, "clear_code_idxs": [], "translated": "天空"},
            ],
        )
        re_words = struct.unpack_from(f"<{len(rebuilt.code_and_strings)//4}I", rebuilt.code_and_strings, 0)
        self.assertEqual(re_words[5], 402)
        self.assertGreaterEqual(re_words[9], total_words)


if __name__ == "__main__":
    unittest.main()
