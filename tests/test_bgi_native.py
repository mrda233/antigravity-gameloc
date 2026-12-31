from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.bgi_arc import (
    DSC_MAGIC,
    Arc20Entry,
    decompress_dsc,
    is_arc20_file,
    parse_arc20,
    read_arc20_directory,
    serialize_arc20,
)
from adapters.adv.bgi_bsi import (
    BGI_MAGIC,
    OP_CALL_FUNC,
    OP_DISPLAY_TEXT,
    OP_PUSH_INT,
    OP_PUSH_STR,
    parse_bgi_events,
    serialize_bsi,
)
from adapters.adv.bgi_native import (
    DEFAULT_BGI_FONT_NAME,
    BgiNativeAdapter,
    _detect_bp_string_table_start,
    _find_iat_call_sites,
    _parse_pe_layout,
    _select_font_bytes_for_slot,
    _truncate_gbk_bytes,
    patch_bgi_exe_gbk,
    patch_bgi_script_tail_append,
    patch_bp_fullwidth_digits,
    patch_bp_sjis_punctuation,
    patch_bp_strings_inplace,
)
from adapters.registry import create_default_registry
from core.models import ExtractOptions, InjectOptions
from core.workspace import GameWorkspace


def _build_synthetic_bgi_script(
    dialogues: list[tuple[str | None, str]],
    choices: list[str] | None = None,
) -> bytes:
    """Build a valid minimal BurikoCompiledScriptVer1.00 binary for unit testing."""
    hdr_extra = 4
    cs = 28 + hdr_extra
    header = BGI_MAGIC + struct.pack("<I", hdr_extra)

    code = bytearray()
    str_refs: list[tuple[int, bytes]] = []  # (operand_offset_in_code, cp932_bytes_with_nul)

    def emit_u32(val: int) -> None:
        code.extend(struct.pack("<I", val))

    def emit_push_str(text: str) -> None:
        emit_u32(OP_PUSH_STR)
        op_off = len(code)
        emit_u32(0)  # patched once string table start is known
        str_refs.append((op_off, text.encode("cp932") + b"\x00"))

    for speaker, text in dialogues:
        if speaker is not None:
            emit_push_str(speaker)
        else:
            emit_u32(0)
            emit_u32(0)
        emit_push_str(text)
        emit_u32(OP_DISPLAY_TEXT)

    if choices:
        # Layout expected by _extract_select_choices_with_offsets:
        # For k-th choice from the end (k = len-1 .. 0), OP_PUSH_STR sits at
        # select_op_off - (6 + 11 * k) * 4.
        n = len(choices)
        for idx, ch_text in enumerate(choices):
            emit_push_str(ch_text)
            # Pad 9 dwords between consecutive choice OP_PUSH_STRs (total stride = 11 dwords),
            # or 4 dwords after the last choice (2 + 4 = 6 dwords before _SelectEx OP_PUSH_STR).
            pad_dwords = 9 if idx < n - 1 else 4
            for _ in range(pad_dwords):
                emit_u32(OP_PUSH_INT)
        emit_push_str("_SelectEx")
        emit_u32(OP_CALL_FUNC)

    # Trailing NOP/ret dword
    emit_u32(0)

    str_table_rel = len(code)
    str_table = bytearray()
    dedup: dict[bytes, int] = {}
    for op_off, raw_s in str_refs:
        rel = dedup.get(raw_s)
        if rel is None:
            rel = str_table_rel + len(str_table)
            str_table.extend(raw_s)
            dedup[raw_s] = rel
        struct.pack_into("<I", code, op_off, rel)

    return header + bytes(code) + bytes(str_table)


def _build_synthetic_pe32() -> tuple[bytes, dict[str, int]]:
    """Build a minimal valid PE32 image with .text and .rdata containing BGI API patterns."""
    image_base = 0x00400000
    text_va = 0x1000
    text_raw = 0x0200
    text_size = 0x0200
    rdata_va = 0x2000
    rdata_raw = 0x0400
    rdata_size = 0x0400
    total_size = rdata_raw + rdata_size

    buf = bytearray(total_size)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<HH", buf, pe_off + 4, 0x014C, 2)  # i386, 2 sections
    opt_sz = 0xE0
    struct.pack_into("<HH", buf, pe_off + 20, opt_sz, 0x0102)
    opt_off = pe_off + 24
    struct.pack_into("<H", buf, opt_off, 0x010B)  # PE32
    struct.pack_into("<I", buf, opt_off + 28, image_base)

    # Import directory placed at rdata_va + 0x00
    imp_rva = rdata_va
    struct.pack_into("<II", buf, opt_off + 104, imp_rva, 40)

    # Section headers
    sec_off = opt_off + opt_sz
    # .text
    buf[sec_off : sec_off + 5] = b".text"
    struct.pack_into("<IIII", buf, sec_off + 8, text_size, text_va, text_size, text_raw)
    # .rdata
    s2 = sec_off + 40
    buf[s2 : s2 + 6] = b".rdata"
    struct.pack_into("<IIII", buf, s2 + 8, rdata_size, rdata_va, rdata_size, rdata_raw)

    # Build import table in .rdata:
    # 0x00: 1 IMAGE_IMPORT_DESCRIPTOR (20B) + 20B terminator = 40B
    # 0x40: ILT/IAT (3 entries + 0 terminator)
    # 0x80: DLL name + Hint/Name entries
    iat_rva = rdata_va + 0x40
    dll_name_rva = rdata_va + 0x80
    struct.pack_into("<IIIII", buf, rdata_raw, iat_rva, 0, 0, dll_name_rva, iat_rva)

    buf[rdata_raw + 0x80 : rdata_raw + 0x8D] = b"TESTAPI.dll\x00\x00"
    api_names = ["CreateFontA", "CreateFontW", "MultiByteToWideChar", "WideCharToMultiByte"]
    iat_vas: dict[str, int] = {}
    hn_cursor = 0xA0
    for i, api in enumerate(api_names):
        hn_rva = rdata_va + hn_cursor
        struct.pack_into("<I", buf, rdata_raw + 0x40 + i * 4, hn_rva)
        iat_vas[api] = image_base + iat_rva + i * 4
        raw_api = b"\x00\x00" + api.encode("ascii") + b"\x00"
        buf[rdata_raw + hn_cursor : rdata_raw + hn_cursor + len(raw_api)] = raw_api
        hn_cursor += len(raw_api) + (len(raw_api) % 2)

    # Place BGI charset priority table [0x80, 0x88, 0x86, 0x00] and font strings in .rdata
    struct.pack_into("<4I", buf, rdata_raw + 0x140, 0x80, 0x88, 0x86, 0x00)
    f1 = b"MS Gothic\x00"
    f2 = "ＭＳ ゴシック".encode("cp932") + b"\x00"
    f3 = "ＭＳ 明朝".encode("cp932") + b"\x00"
    buf[rdata_raw + 0x180 : rdata_raw + 0x180 + len(f1)] = f1
    buf[rdata_raw + 0x1A0 : rdata_raw + 0x1A0 + len(f2)] = f2
    buf[rdata_raw + 0x1C0 : rdata_raw + 0x1C0 + len(f3)] = f3

    # Place UTF-16LE Japanese font strings in .rdata (simulate DIALOGEX non-NUL 0x0009 prefix)
    f4_u16 = "ＭＳ Ｐゴシック".encode("utf-16le") + b"\x00\x00"
    f5_u16 = "ＭＳ ゴシック".encode("utf-16le") + b"\x00\x00"
    buf[rdata_raw + 0x1FE : rdata_raw + 0x200] = b"\x09\x00"
    buf[rdata_raw + 0x200 : rdata_raw + 0x200 + len(f4_u16)] = f4_u16
    buf[rdata_raw + 0x22E : rdata_raw + 0x230] = b"\x00\x01"
    buf[rdata_raw + 0x230 : rdata_raw + 0x230 + len(f5_u16)] = f5_u16

    # Build .text code snippets
    t = bytearray()
    # (1) Direct push 0x80 + CALL [CreateFontA]
    t.extend(b"\x68\x80\x00\x00\x00\x6a\x00\xff\x15" + struct.pack("<I", iat_vas["CreateFontA"]))
    # (1c) mov eax, 100 (FW_THIN); cmovne eax, ecx + CALL [CreateFontW]
    t.extend(
        b"\xb8\x64\x00\x00\x00\x0f\x45\xc1\x50\xff\x15"
        + struct.pack("<I", iat_vas["CreateFontW"])
    )
    # (2a) Direct push 932 + CALL [MultiByteToWideChar]
    t.extend(b"\x6a\x00\x68\xa4\x03\x00\x00\xff\x15" + struct.pack("<I", iat_vas["MultiByteToWideChar"]))
    # (2b) Branchless UTF-8/SJIS selector + CALL [MultiByteToWideChar]
    t.extend(
        b"\x81\xe6\x45\xfa\x00\x00\x57\x57\x81\xc6\xa4\x03\x00\x00\x56\xff\x15"
        + struct.pack("<I", iat_vas["MultiByteToWideChar"])
    )
    # (3) WideCharToMultiByte with CP_UTF8 (65001) + CP_SJIS (932)
    t.extend(
        b"\xbe\xe9\xfd\x00\x00\xeb\x05\xbe\xa4\x03\x00\x00\x6a\x00\x56\xff\x15"
        + struct.pack("<I", iat_vas["WideCharToMultiByte"])
    )
    # (4a) SJIS lead-byte check (AL)
    t.extend(b"\x3c\x81\x72\x04\x3c\x9f\x76\x0f\x3c\xe0\x72\x04\x3c\xfc\x76\x07")
    # (4b) SJIS lead-byte check (CL)
    t.extend(b"\x80\xf9\x81\x72\x05\x80\xf9\x9f\x76\x12\x80\xf9\xe0\x72\x05\x80\xf9\xfc\x76\x08")

    buf[text_raw : text_raw + len(t)] = t
    return bytes(buf), iat_vas


def _build_synthetic_pe64() -> tuple[bytes, dict[str, int]]:
    """Build a minimal valid PE32+ (x64) image with .text and .rdata containing BGI x64 patterns."""
    image_base = 0x0000000140000000
    text_va = 0x1000
    text_raw = 0x0200
    text_size = 0x0400
    rdata_va = 0x2000
    rdata_raw = 0x0600
    rdata_size = 0x0400
    total_size = rdata_raw + rdata_size

    buf = bytearray(total_size)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    struct.pack_into("<HH", buf, pe_off + 4, 0x8664, 2)  # AMD64, 2 sections
    opt_sz = 0xF0
    struct.pack_into("<HH", buf, pe_off + 20, opt_sz, 0x0022)
    opt_off = pe_off + 24
    struct.pack_into("<H", buf, opt_off, 0x020B)  # PE32+
    struct.pack_into("<Q", buf, opt_off + 24, image_base)

    # Import directory at opt_off + 120 -> rdata_va + 0x00
    imp_rva = rdata_va
    struct.pack_into("<II", buf, opt_off + 120, imp_rva, 40)

    # Section headers
    sec_off = opt_off + opt_sz
    buf[sec_off : sec_off + 5] = b".text"
    struct.pack_into("<IIII", buf, sec_off + 8, text_size, text_va, text_size, text_raw)
    s2 = sec_off + 40
    buf[s2 : s2 + 6] = b".rdata"
    struct.pack_into("<IIII", buf, s2 + 8, rdata_size, rdata_va, rdata_size, rdata_raw)

    # Import descriptor + 8-byte IAT thunks
    iat_rva = rdata_va + 0x40
    dll_name_rva = rdata_va + 0xA0
    struct.pack_into("<IIIII", buf, rdata_raw, iat_rva, 0, 0, dll_name_rva, iat_rva)
    buf[rdata_raw + 0xA0 : rdata_raw + 0xAD] = b"TESTAPI.dll\x00\x00"

    api_names = ["CreateFontA", "CreateFontW", "MultiByteToWideChar", "WideCharToMultiByte"]
    iat_rvas: dict[str, int] = {}
    hn_cursor = 0xC0
    for i, api in enumerate(api_names):
        hn_rva = rdata_va + hn_cursor
        struct.pack_into("<Q", buf, rdata_raw + 0x40 + i * 8, hn_rva)
        iat_rvas[api] = iat_rva + i * 8
        raw_api = b"\x00\x00" + api.encode("ascii") + b"\x00"
        buf[rdata_raw + hn_cursor : rdata_raw + hn_cursor + len(raw_api)] = raw_api
        hn_cursor += len(raw_api) + (len(raw_api) % 2)

    # .rdata charset priority table + CP932 & UTF-16LE fonts
    struct.pack_into("<4I", buf, rdata_raw + 0x160, 0x80, 0x88, 0x86, 0x00)
    f1 = b"MS Gothic\x00"
    f2 = "ＭＳ ゴシック".encode("cp932") + b"\x00"
    f3 = "ＭＳ 明朝".encode("cp932") + b"\x00"
    f4_u16 = "ＭＳ ゴシック".encode("utf-16le") + b"\x00\x00"
    buf[rdata_raw + 0x180 : rdata_raw + 0x180 + len(f1)] = f1
    buf[rdata_raw + 0x1A0 : rdata_raw + 0x1A0 + len(f2)] = f2
    buf[rdata_raw + 0x1C0 : rdata_raw + 0x1C0 + len(f3)] = f3
    buf[rdata_raw + 0x1FE : rdata_raw + 0x200] = b"\x09\x00"
    buf[rdata_raw + 0x200 : rdata_raw + 0x200 + len(f4_u16)] = f4_u16

    t = bytearray()

    def emit_rip_call(api: str) -> None:
        cur_rva = text_va + len(t)
        rel32 = iat_rvas[api] - (cur_rva + 6)
        t.extend(b"\xff\x15" + struct.pack("<i", rel32))

    # (1) CreateFontW site 1: mov r8d, 100; ... cmovne r8d, ecx; ... call [CreateFontW]
    t.extend(b"\x41\xb8\x64\x00\x00\x00\x44\x89\x6c\x24\x60\x44\x0f\x45\xc1\x45\x33\xc0")
    emit_rip_call("CreateFontW")

    # (2) CreateFontW site 2: mov dword ptr [rsp+20h], 100; call [CreateFontW]
    t.extend(b"\x45\x33\xc0\xc7\x44\x24\x20\x64\x00\x00\x00")
    emit_rip_call("CreateFontW")

    # (3a) MultiByteToWideChar direct mov ecx, 932
    t.extend(b"\x33\xd2\xb9\xa4\x03\x00\x00")
    emit_rip_call("MultiByteToWideChar")

    # (3b) Immediately adjacent WideCharToMultiByte without its own 932 (must NOT cross previous ff 15)
    t.extend(b"\x33\xd2\x45\x33\xc0")
    emit_rip_call("WideCharToMultiByte")

    # (3c) MultiByteToWideChar cmovne UTF-8/SJIS selector: mov ecx, 65001; mov ebp, 932; cmovne ebp, ecx
    t.extend(b"\xb9\xe9\xfd\x00\x00\xbd\xa4\x03\x00\x00\x0f\x45\xe9")
    emit_rip_call("MultiByteToWideChar")

    # (4) WideCharToMultiByte UTF-8/SJIS selector: mov ebx, 65001; jmp +5; mov ebx, 932
    t.extend(b"\xbb\xe9\xfd\x00\x00\xeb\x05\xbb\xa4\x03\x00\x00")
    emit_rip_call("WideCharToMultiByte")

    # (5a) MSVC x64 SJIS lead-byte helper (cl)
    t.extend(
        b"\x8d\x41\x60\x3c\x3f\x76\x13"
        b"\x80\xf9\x80\x76\x0e"
        b"\x80\xc1\x03\x80\xf9\x01\x76\x06"
        b"\xb8\x01\x00\x00\x00\xc3\x33\xc0\xc3"
    )
    # (5b) MSVC x64 SJIS lead-byte helper (dl)
    t.extend(
        b"\x0f\xb6\x11\x8d\x42\x60\x3c\x3f\x76\x13"
        b"\x80\xfa\x80\x76\x0e"
        b"\x80\xc2\x03\x80\xfa\x01\x76\x06"
        b"\xb8\x01\x00\x00\x00\xc3\x33\xc0\xc3"
    )

    buf[text_raw : text_raw + len(t)] = t
    return bytes(buf), iat_rvas


class TestBgiNativeAdapter(unittest.TestCase):
    def test_arc20_directory_and_dsc_corruption_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            arc_path = Path(tmp) / "data01110.arc"
            entries = [
                Arc20Entry(name="ja_01", data=b"BurikoCompiledScriptVer1.00\x00" + b"\x04\x00\x00\x00\x00\x00\x00\x00"),
                Arc20Entry(name="bad_dsc", data=DSC_MAGIC + b"\x00" * 600),
            ]
            arc_bytes = serialize_arc20(entries)
            arc_path.write_bytes(arc_bytes)

            self.assertTrue(is_arc20_file(arc_path))
            data_base, dir_entries = read_arc20_directory(arc_path)
            self.assertEqual(data_base, 16 + 2 * 128)
            self.assertEqual([e[0] for e in dir_entries], ["ja_01", "bad_dsc"])

            parsed = parse_arc20(arc_bytes)
            self.assertEqual(len(parsed), 2)
            self.assertEqual(parsed[0].data, entries[0].data)

            # Corrupted DSC buffer must raise ValueError cleanly (never unhandled IndexError)
            with self.assertRaises(ValueError):
                decompress_dsc(entries[1].data)

    def test_parse_bgi_events_short_macro_script_boundary(self) -> None:
        # Simulate a short 762-byte macro script whose length is not 4-byte aligned
        header = BGI_MAGIC + struct.pack("<I", 4)
        body = b"\x00" * (762 - len(header))
        short_script = header + body
        self.assertEqual(len(short_script), 762)
        events = parse_bgi_events(short_script)
        self.assertEqual(events, [])

    def test_tail_append_pointer_rewrite_and_reparse(self) -> None:
        script = _build_synthetic_bgi_script(
            dialogues=[
                ("アリス", "おはよう、<r世界>セカイ</r>！"),
                (None, "静かな朝だった。"),
            ],
            choices=["右へ行く", "左へ行く"],
        )
        orig_events = parse_bgi_events(script, encoding="cp932")
        line_evs = [e for e in orig_events if e.kind == "line"]
        choice_evs = [e for e in orig_events if e.kind == "choice"]
        self.assertEqual(len(line_evs), 2)
        self.assertEqual(len(choice_evs), 1)
        self.assertEqual(line_evs[0].speaker_jp, "アリス")
        self.assertIsNotNone(line_evs[0].text_operand_offset)
        self.assertIsNotNone(line_evs[0].speaker_operand_offset)
        self.assertEqual(len(choice_evs[0].choice_operand_offsets or []), 2)

        edits = [
            (line_evs[0].text_operand_offset, "早上好，世界！", line_evs[0].text_jp),
            (line_evs[0].speaker_operand_offset, "爱丽丝", line_evs[0].raw_speaker_jp or ""),
            (line_evs[1].text_operand_offset, "这是一个宁静的清晨。", line_evs[1].text_jp),
            (choice_evs[0].choice_operand_offsets[0], "往右走", "右へ行く"),
            (choice_evs[0].choice_operand_offsets[1], "往左走", "左へ行く"),
        ]
        patched = patch_bgi_script_tail_append(script, edits, encoding="gbk")
        self.assertGreater(len(patched), len(script))
        # Original string table bytes remain untouched in place
        self.assertEqual(patched[:28], BGI_MAGIC)

        reparsed = parse_bgi_events(patched, encoding="gbk")
        r_lines = [e for e in reparsed if e.kind == "line"]
        r_choices = [e for e in reparsed if e.kind == "choice"]
        self.assertEqual(r_lines[0].speaker_jp, "爱丽丝")
        self.assertEqual(r_lines[0].text_jp, "早上好，世界！")
        self.assertIsNone(r_lines[1].speaker_jp)
        self.assertEqual(r_lines[1].text_jp, "这是一个宁静的清晨。")
        self.assertEqual(r_choices[0].choices_jp, ["往右走", "往左走"])

    def test_detect_priority_extract_and_partial_inject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()

            (game_dir / "BGI.gdb").write_bytes(b"GDB")
            pe_bytes, _ = _build_synthetic_pe32()
            (game_dir / "jeweha.exe").write_bytes(pe_bytes)

            scr1 = _build_synthetic_bgi_script(
                dialogues=[("アリス", "最初の台詞"), (None, "二番目の台詞")],
                choices=["選択肢A", "選択肢B"],
            )
            scr2 = _build_synthetic_bgi_script(
                dialogues=[("ボブ", "別アーカイブの台詞")],
            )
            macro_scr = BGI_MAGIC + struct.pack("<I", 4) + b"\x00" * 50
            stub_scr = _build_synthetic_bgi_script(dialogues=[])

            (game_dir / "data01110.arc").write_bytes(
                serialize_arc20([Arc20Entry("_macro", macro_scr), Arc20Entry("ja_01", scr1)])
            )
            (game_dir / "data01120.arc").write_bytes(
                serialize_arc20([Arc20Entry("ja_02", scr2)])
            )
            (game_dir / "data01130.arc").write_bytes(
                serialize_arc20([Arc20Entry("stub_01", stub_scr)])
            )
            (game_dir / "sysprg.arc").write_bytes(
                serialize_arc20([Arc20Entry("sys_scr", scr1)])
            )

            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best[0].name, "bgi_native")
            self.assertEqual(best[0].priority, 11)

            # Extract
            ws = GameWorkspace(ws_dir)
            adapter = BgiNativeAdapter()
            docs = adapter.extract(game_dir, ws, ExtractOptions())
            doc_ids = [d.doc_id for d in docs]
            self.assertIn("db_speakers", doc_ids)
            self.assertIn("script_ja_01", doc_ids)
            self.assertIn("script_ja_02", doc_ids)
            self.assertNotIn("script__macro", doc_ids)
            self.assertNotIn("script_stub_01", doc_ids)
            self.assertNotIn("script_sys_scr", doc_ids)

            # Partial inject: translate only 1 line of script_ja_01 + 1 speaker
            translated_partial = {
                "db_speakers": {"0001": "爱丽丝"},
                "script_ja_01": {"0001": "第一句台词"},
            }
            outputs = adapter.inject(
                ws,
                translated_partial,
                InjectOptions(extra={"partial": True}),
            )
            out_names = {p.name for p in outputs}
            self.assertIn("data01110.arc", out_names)
            self.assertIn("jeweha.exe", out_names)
            # data01120.arc was untouched -> must NOT be emitted
            self.assertNotIn("data01120.arc", out_names)

            # Re-parse patched data01110.arc
            repacked_entries = {
                e.name: e.data for e in parse_arc20((ws.patch_output_dir / "data01110.arc").read_bytes())
            }
            evs = parse_bgi_events(repacked_entries["ja_01"], encoding="gbk")
            lines = [e for e in evs if e.kind == "line"]
            self.assertEqual(lines[0].speaker_jp, "爱丽丝")
            self.assertEqual(lines[0].text_jp, "第一句台词")
            # Untranslated second line keeps original CP932 bytes intact
            evs_cp932 = parse_bgi_events(repacked_entries["ja_01"], encoding="cp932")
            lines_cp932 = [e for e in evs_cp932 if e.kind == "line"]
            self.assertEqual(lines_cp932[1].text_jp, "二番目の台詞")

            # Steam ._bsi presence must still prefer bgi_bsi (priority=10)
            (game_dir / "jp._bsi").write_bytes(serialize_bsi([("ja_01", [("0001", "hello")])]))
            best_steam = reg.detect_best(game_dir)
            self.assertIsNotNone(best_steam)
            assert best_steam is not None
            self.assertEqual(best_steam[0].name, "bgi_bsi")

    def test_patch_bgi_exe_gbk_hits_and_reasons(self) -> None:
        pe_bytes, _ = _build_synthetic_pe32()
        patched, report = patch_bgi_exe_gbk(pe_bytes, font_name="SimHei")
        self.assertEqual(report["create_font_charset"], 2)  # 1 direct push + 1 .rdata table
        self.assertEqual(report["create_font_weight"], 1)  # mov eax, 100 -> 400
        self.assertEqual(report["mbtowc_cp932"], 2)  # 1 direct push + 1 branchless UTF-8/SJIS
        self.assertEqual(report["wctomb_cp932"], 1)
        self.assertEqual(report["sjis_lead_byte"], 2)  # 1 AL + 1 CL
        self.assertEqual(report["font_names"], 3)  # MS Gothic + ＭＳ ゴシック + ＭＳ 明朝
        self.assertEqual(report["font_names_utf16"], 2)  # ＭＳ Ｐゴシック + ＭＳ ゴシック (UTF-16LE)
        self.assertEqual(report["reasons"], {})
        # Verify branchless UTF-8 math: 0xFA41 + 936 == 65001
        self.assertIn(struct.pack("<I", 0xFA41), patched)
        self.assertIn(b"SimHei\x00\x00\x00\x00", patched)
        # Verify CreateFontW weight patched from FW_THIN (100) to FW_NORMAL (400)
        self.assertIn(b"\xb8\x90\x01\x00\x00\x0f\x45\xc1", patched)
        self.assertNotIn(b"\xb8\x64\x00\x00\x00\x0f\x45\xc1", patched)
        # Verify UTF-16LE font names replaced and NUL-padded
        self.assertIn("SimHei".encode("utf-16le") + b"\x00\x00", patched)
        self.assertNotIn("ＭＳ Ｐゴシック".encode("utf-16le"), patched)
        self.assertNotIn("ＭＳ ゴシック".encode("utf-16le"), patched)

        # Verify 微软雅黑 UTF-16LE fits inside ＭＳ ゴシック (14B) and ＭＳ Ｐゴシック (16B)
        patched_yh, report_yh = patch_bgi_exe_gbk(pe_bytes, font_name=DEFAULT_BGI_FONT_NAME)
        self.assertEqual(report_yh["font_names_utf16"], 2)
        self.assertIn("微软雅黑".encode("utf-16le") + b"\x00\x00", patched_yh)

        # Non-PE buffer should report reason cleanly without crashing
        _, bad_report = patch_bgi_exe_gbk(b"not a pe file")
        self.assertIn("pe_parse", bad_report["reasons"])

    def test_patch_bgi_exe_gbk_pe64_x64(self) -> None:
        pe64_bytes, iat_rvas = _build_synthetic_pe64()
        layout = _parse_pe_layout(pe64_bytes)
        self.assertIsNotNone(layout)
        assert layout is not None
        is_pe64, _ib, sections, iat_map = layout
        self.assertTrue(is_pe64)
        self.assertEqual(iat_map["CreateFontW"], iat_rvas["CreateFontW"])
        self.assertEqual(iat_map["MultiByteToWideChar"], iat_rvas["MultiByteToWideChar"])
        self.assertEqual(iat_map["WideCharToMultiByte"], iat_rvas["WideCharToMultiByte"])

        text_va, t_start, t_end = sections[0][1], sections[0][3], sections[0][3] + sections[0][4]
        self.assertEqual(
            len(_find_iat_call_sites(pe64_bytes, (t_start, t_end), text_va, iat_rvas["CreateFontW"], True)),
            2,
        )

        patched, report = patch_bgi_exe_gbk(pe64_bytes, font_name=DEFAULT_BGI_FONT_NAME)
        self.assertEqual(report["create_font_charset"], 1)  # .rdata charset table
        self.assertEqual(report["create_font_weight"], 2)  # r8d=100 + [rsp+20h]=100
        self.assertEqual(report["mbtowc_cp932"], 2)  # mov ecx,932 + mov ebp,932
        self.assertEqual(report["wctomb_cp932"], 1)  # mov ebx,932 (adjacent call clipped cleanly)
        self.assertEqual(report["sjis_lead_byte"], 2)  # cl + dl MSVC x64 helpers
        self.assertEqual(report["font_names"], 3)  # MS Gothic + ＭＳ ゴシック + ＭＳ 明朝
        self.assertEqual(report["font_names_utf16"], 1)  # UTF-16LE ＭＳ ゴシック
        self.assertEqual(report["reasons"], {})

        # UTF-8 constant (65001) must remain intact while 932 -> 936
        self.assertIn(b"\xb9\xe9\xfd\x00\x00\xbd\xa8\x03\x00\x00\x0f\x45\xe9", patched)
        self.assertIn(b"\xbb\xe9\xfd\x00\x00\xeb\x05\xbb\xa8\x03\x00\x00", patched)
        self.assertIn(b"\x41\xb8\x90\x01\x00\x00", patched)
        self.assertIn(b"\xc7\x44\x24\x20\x90\x01\x00\x00", patched)
        self.assertIn("微软雅黑".encode("utf-16le") + b"\x00\x00", patched)
        # Verify x64 SJIS lead-byte helper patched to exact GBK 0x81..0xFE check
        self.assertIn(b"\x8d\x41\x60\x3c\x3f\x90\x90\x80\xf9\x80\x76\x0e\x90\x90\x90\x80\xf9\xfe\x77\x06", patched)
        self.assertIn(b"\x8d\x42\x60\x3c\x3f\x90\x90\x80\xfa\x80\x76\x0e\x90\x90\x90\x80\xfa\xfe\x77\x06", patched)

    def test_patch_bp_fullwidth_digits_table(self) -> None:
        sjis_table = b"".join(ch.encode("cp932") + b"\x00" for ch in "０１２３４５６７８９")
        gbk_table = b"".join(ch.encode("gbk") + b"\x00" for ch in "０１２３４５６７８９")
        self.assertEqual(len(sjis_table), 30)
        self.assertEqual(len(gbk_table), 30)

        # Synthetic ._bp with >=16B bytecode header containing an identical decoy sjis_table,
        # separated by invalid bytecode bytes (0x01, 0x02) from the trailing string table.
        bytecode = (
            b"\x10\x00\x00\x00\x80\x00\x00\x00"
            + b"\x00" * 8
            + sjis_table
            + b"\x01\x02\x12\xec\x7e\x17\x00\x00"
        )
        raw = bytecode + sjis_table + b"\x00\x00"
        st = _detect_bp_string_table_start(raw)
        self.assertEqual(st, len(bytecode))

        patched, hits = patch_bp_fullwidth_digits(raw)
        self.assertEqual(hits, 1)
        self.assertEqual(len(patched), len(raw))
        # Bytecode region [0, st) MUST be 100% untouched (decoy sjis_table intact)
        self.assertEqual(patched[:st], raw[:st])
        self.assertEqual(patched[st:], gbk_table + b"\x00\x00")

    def test_bp_bytecode_isolation_and_sjis_punctuation(self) -> None:
        # Bytecode region contains decoy strings, decoy 81 40 (fullwidth space), and decoy 81 5e (／)
        decoy_str = "終了しますか？".encode("cp932")
        bytecode = (
            b"\x10\x00\x00\x00\x00\x01\x00\x00"
            + b"\x00" * 8
            + b"\x00" + decoy_str + b"\x00"
            + b"\x00\x81\x40\x00\x81\x5e\x00"
            + b"\x01\x04\x12\xec\x7e\x17\x00\x00"
        )
        str_table = (
            decoy_str + b"\x00"
            + b"\x81\x40\x00"  # fullwidth space
            + b"\x81\x5e\x00"  # ／
            + "「".encode("cp932") + b"\x00"
            + "」".encode("cp932") + b"\x00"
            + "『".encode("cp932") + b"\x00"
            + "』".encode("cp932") + b"\x00"
            + "（".encode("cp932") + b"\x00"
            + "）".encode("cp932") + b"\x00"
            + "“".encode("cp932") + b"\x00"
            + b"\x00\x00"
        )
        raw_bp = bytecode + str_table
        st = _detect_bp_string_table_start(raw_bp)
        self.assertEqual(st, len(bytecode))

        # 1. patch_bp_strings_inplace must NOT touch bytecode decoy
        patched1, s_hits = patch_bp_strings_inplace(raw_bp, {decoy_str: "退出吗？".encode("gbk")})
        self.assertEqual(s_hits, 1)
        self.assertEqual(patched1[:st], raw_bp[:st])
        self.assertIn("退出吗？".encode("gbk") + b"\x00", patched1[st:])

        # 2. patch_bp_sjis_punctuation must patch all 9 standalone 2B SJIS symbols in string table ONLY
        patched2, p_hits = patch_bp_sjis_punctuation(patched1)
        self.assertEqual(p_hits, 9)
        self.assertEqual(len(patched2), len(raw_bp))
        self.assertEqual(patched2[:st], raw_bp[:st])
        self.assertIn(b"\x00\xa1\xa1\x00", patched2[st:])  # GBK fullwidth space
        self.assertIn(b"\x00\xa3\xaf\x00", patched2[st:])  # GBK ／
        self.assertNotIn(b"\x00\x81\x40\x00", patched2[st:])
        self.assertNotIn(b"\x00\x81\x5e\x00", patched2[st:])

    def test_speaker_internal_id_split_reassembly_and_legacy_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()
            (game_dir / "BGI.gdb").write_bytes(b"GDB")
            scr = _build_synthetic_bgi_script(
                dialogues=[
                    ("？？？／リモネ", "おはよう"),
                    ("マンドラゴラ／ドラゴさん", "こんにちは"),
                    ("アリス", "よろしく"),
                ]
            )
            (game_dir / "data01110.arc").write_bytes(serialize_arc20([Arc20Entry("ja_01", scr)]))

            ws = GameWorkspace(ws_dir)
            adapter = BgiNativeAdapter()
            docs = adapter.extract(game_dir, ws, ExtractOptions())

            spk_doc = next(d for d in docs if d.doc_id == "db_speakers")
            spk_sources = [u.source for u in spk_doc.units]
            self.assertEqual(spk_sources, ["？？？", "マンドラゴラ", "アリス"])
            scr_doc = next(d for d in docs if d.doc_id == "script_ja_01")
            self.assertEqual(scr_doc.units[0].speaker, "？？？")
            self.assertEqual(scr_doc.units[0].meta.get("speaker_internal_suffix"), "リモネ")
            self.assertEqual(scr_doc.units[1].speaker, "マンドラゴラ")
            self.assertEqual(scr_doc.units[1].meta.get("speaker_internal_suffix"), "ドラゴさん")

            # Inject: translated display + GBK ／ (0xa3 0xaf) + original CP932 internal ID
            adapter.inject(
                ws,
                {
                    "db_speakers": {"0001": "？？？", "0002": "曼德拉草", "0003": "爱丽丝"},
                    "script_ja_01": {"0001": "早安", "0002": "你好", "0003": "请多关照"},
                },
                InjectOptions(extra={"skip_exe_patch": True}),
            )
            out_entries = {e.name: e.data for e in parse_arc20((ws.patch_output_dir / "data01110.arc").read_bytes())}
            repacked_scr = out_entries["ja_01"]
            expected_spk1 = "？？？".encode("gbk") + b"\xa3\xaf" + "リモネ".encode("cp932") + b"\x00"
            expected_spk2 = "曼德拉草".encode("gbk") + b"\xa3\xaf" + "ドラゴさん".encode("cp932") + b"\x00"
            self.assertIn(expected_spk1, repacked_scr)
            self.assertIn(expected_spk2, repacked_scr)

            # Legacy workspace compatibility: script map lacks speaker_internal_suffix,
            # and db_speakers holds the full unsplit "？？？／リモネ" key
            scr_doc.units[0].meta.pop("speaker_internal_suffix", None)
            scr_doc.units[0].meta.pop("speaker_display_raw", None)
            spk_doc.units[0].source = "？？？／リモネ"
            spk_doc.units[0].meta["speaker_raw"] = "？？？／リモネ"
            ws.save_document_map(scr_doc)
            ws.save_document_map(spk_doc)
            adapter.inject(
                ws,
                {
                    "db_speakers": {"0001": "神秘人", "0002": "曼德拉草", "0003": "爱丽丝"},
                    "script_ja_01": {"0001": "早安", "0002": "你好", "0003": "请多关照"},
                },
                InjectOptions(extra={"skip_exe_patch": True}),
            )
            out_entries2 = {e.name: e.data for e in parse_arc20((ws.patch_output_dir / "data01110.arc").read_bytes())}
            self.assertIn("神秘人".encode("gbk") + b"\x00", out_entries2["ja_01"])

    def test_patch_bp_strings_inplace_and_gbk_truncation(self) -> None:
        # Build synthetic ._bp buffer with NUL-terminated C-strings
        header = b"\x10\x00\x00\x00\x40\x00\x00\x00" + b"\x00" * 8
        s_title = "ジュエリー・ハーツ・アカデミア".encode("cp932")
        s_trial = "ジュエリー・ハーツ・アカデミア\u3000体験版".encode("cp932")
        s_suffix = "\u3000体験版".encode("cp932")
        s_font = "メイリオ".encode("cp932")  # 8B
        s_meiryo_en = b"Meiryo"  # 6B
        raw_bp = (
            header
            + s_title + b"\x00"
            + s_trial + b"\x00"
            + s_suffix + b"\x00"
            + s_font + b"\x00"
            + s_meiryo_en + b"\x00"
        )

        # Truncate over-long translation safely at GBK character boundary
        trunc_b, was_trunc = _truncate_gbk_bytes("这是一段非常长的中文标题测试内容", 10)
        self.assertTrue(was_trunc)
        self.assertLessEqual(len(trunc_b), 10)
        self.assertEqual(trunc_b.decode("gbk"), "这是一段非")

        # Slot fallback: 微软雅黑 (8B) fits メイリオ (8B), falls back to 黑体 (4B) for Meiryo (6B)
        self.assertEqual(_select_font_bytes_for_slot(DEFAULT_BGI_FONT_NAME, 8), "微软雅黑".encode("gbk"))
        self.assertEqual(_select_font_bytes_for_slot(DEFAULT_BGI_FONT_NAME, 6), "黑体".encode("gbk"))

        patched, hits = patch_bp_strings_inplace(
            raw_bp,
            {
                s_title: "宝石之心学院".encode("gbk"),
                s_suffix: "试玩版".encode("gbk"),
                s_font: "微软雅黑".encode("gbk"),
                s_meiryo_en: "黑体".encode("gbk"),
                # Over-length replacement must be safely skipped
                b"Meiryo": b"TooLongFontNameExceeds6Bytes",
            },
        )
        # Note: dict overwrites b"Meiryo" above; test over-length separately below
        self.assertEqual(len(patched), len(raw_bp))
        self.assertEqual(hits, 3)  # s_title, s_suffix (NOT inside s_trial!), s_font
        # s_trial must remain completely uncorrupted because s_suffix is not at a NUL boundary inside s_trial
        self.assertIn(s_trial + b"\x00", patched)
        self.assertIn("宝石之心学院".encode("gbk") + b"\x00", patched)
        self.assertIn("微软雅黑".encode("gbk") + b"\x00", patched)

        # Explicit over-length replacement leaves buffer untouched
        patched2, hits2 = patch_bp_strings_inplace(raw_bp, {s_meiryo_en: b"1234567890"})
        self.assertEqual(hits2, 0)
        self.assertEqual(patched2, raw_bp)

    def test_system_arc_font_injection_system_strings_and_legacy_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()

            (game_dir / "BGI.gdb").write_bytes(b"GDB")
            pe_bytes, _ = _build_synthetic_pe32()
            (game_dir / "jeweha.exe").write_bytes(pe_bytes)

            scr1 = _build_synthetic_bgi_script(dialogues=[("アリス", "こんにちは")])
            (game_dir / "data01110.arc").write_bytes(serialize_arc20([Arc20Entry("ja_01", scr1)]))

            # Build synthetic system.arc (ipl._bp) and sysprg.arc (envinfoctrl._bp, cnfgsmpltxt2._bp, usdtwnd._bp, yesnownd._bp)
            bp_hdr = b"\x10\x00\x00\x00\x00\x01\x00\x00" + b"\x00" * 8
            ipl_bp = (
                bp_hdr
                + "コモン領域のサイズが2MBを突破した".encode("cp932") + b"\x00"
                + "タイトルバー".encode("cp932") + b"\x00"
                + "ジュエリー・ハーツ・アカデミア".encode("cp932") + b"\x00"
                + "\u3000体験版".encode("cp932") + b"\x00"
                + "ＭＳ ゴシック".encode("cp932") + b"\x00"
                + "メイリオ".encode("cp932") + b"\x00"
                + b"MS Gothic\x00"
            )
            env_bp = bp_hdr + "ＭＳ ゴシック".encode("cp932") + b"\x00" + b"Meiryo\x00"
            cnfg_bp = bp_hdr + "ジュエリーハーツアカデミア".encode("cp932") + b"\x00" + "サンプルテキスト".encode("cp932") + b"\x00"
            sjis_digits = b"".join(ch.encode("cp932") + b"\x00" for ch in "０１２３４５６７８９")
            gbk_digits = b"".join(ch.encode("gbk") + b"\x00" for ch in "０１２３４５６７８９")
            usdt_bp = (
                bp_hdr
                + "ジュエリー・ハーツ・アカデミア".encode("cp932") + b"\x00"
                + "選択肢".encode("cp932") + b"\x00"
                + sjis_digits
            )
            yesno_bp = bp_hdr + "終了しますか？".encode("cp932") + b"\x00" + "セーブを行いました".encode("cp932") + b"\x00"

            (game_dir / "system.arc").write_bytes(serialize_arc20([Arc20Entry("ipl._bp", ipl_bp)]))
            (game_dir / "sysprg.arc").write_bytes(
                serialize_arc20(
                    [
                        Arc20Entry("envinfoctrl._bp", env_bp),
                        Arc20Entry("cnfgsmpltxt2._bp", cnfg_bp),
                        Arc20Entry("usdtwnd._bp", usdt_bp),
                        Arc20Entry("yesnownd._bp", yesno_bp),
                    ]
                )
            )

            ws = GameWorkspace(ws_dir)
            adapter = BgiNativeAdapter()
            docs = adapter.extract(game_dir, ws, ExtractOptions())

            sys_doc = next((d for d in docs if d.doc_id == "db_system_strings"), None)
            self.assertIsNotNone(sys_doc)
            assert sys_doc is not None
            sys_sources = [u.source for u in sys_doc.units]
            self.assertIn("ジュエリー・ハーツ・アカデミア", sys_sources)
            self.assertIn("\u3000体験版", sys_sources)
            self.assertIn("ジュエリーハーツアカデミア", sys_sources)
            self.assertIn("終了しますか？", sys_sources)
            self.assertIn("セーブを行いました", sys_sources)
            # Debug log must NOT be extracted
            self.assertNotIn("コモン領域のサイズが2MBを突破した", sys_sources)

            # Full inject with system strings translated (including an intentionally over-long string)
            sys_trans = {}
            for u in sys_doc.units:
                if u.source == "ジュエリー・ハーツ・アカデミア":
                    sys_trans[u.uid] = "宝石之心学院"
                elif u.source == "終了しますか？":
                    sys_trans[u.uid] = "确定要退出游戏吗？超长截断测试"
                else:
                    sys_trans[u.uid] = "测试"

            outputs = adapter.inject(
                ws,
                {
                    "db_speakers": {"0001": "爱丽丝"},
                    "db_system_strings": sys_trans,
                    "script_ja_01": {"0001": "你好"},
                },
                InjectOptions(),
            )
            out_names = {p.name for p in outputs}
            self.assertIn("system.arc", out_names)
            self.assertIn("sysprg.arc", out_names)
            self.assertIn("jeweha.exe", out_names)

            # Verify system.arc::ipl._bp kept exact length and replaced fonts + title
            sys_entries = {e.name: e.data for e in parse_arc20((ws.patch_output_dir / "system.arc").read_bytes())}
            self.assertEqual(len(sys_entries["ipl._bp"]), len(ipl_bp))
            self.assertIn("微软雅黑".encode("gbk") + b"\x00", sys_entries["ipl._bp"])
            self.assertIn("宝石之心学院".encode("gbk") + b"\x00", sys_entries["ipl._bp"])
            self.assertNotIn("ＭＳ ゴシック".encode("cp932"), sys_entries["ipl._bp"])

            # Verify sysprg.arc::envinfoctrl._bp used fallback 黑体 for 6B Meiryo slot
            prg_entries = {e.name: e.data for e in parse_arc20((ws.patch_output_dir / "sysprg.arc").read_bytes())}
            self.assertEqual(len(prg_entries["envinfoctrl._bp"]), len(env_bp))
            self.assertIn("黑体".encode("gbk") + b"\x00", prg_entries["envinfoctrl._bp"])
            self.assertEqual(len(prg_entries["yesnownd._bp"]), len(yesno_bp))
            # Verify sysprg.arc::usdtwnd._bp fullwidth digits table replaced in-place
            self.assertEqual(len(prg_entries["usdtwnd._bp"]), len(usdt_bp))
            self.assertIn(gbk_digits, prg_entries["usdtwnd._bp"])
            self.assertNotIn(sjis_digits, prg_entries["usdtwnd._bp"])
            self.assertEqual(
                ws.load_manifest().stats["system_arc_patch_report"]["sysprg.arc"]["fullwidth_digits"],
                1,
            )

            # Legacy workspace test: remove db_system_strings from manifest & maps + unpacked system/sysprg backups
            mf_legacy = ws.load_manifest()
            mf_legacy.documents = [d for d in mf_legacy.documents if d.get("doc_id") != "db_system_strings"]
            ws.save_manifest(mf_legacy)
            (ws.maps_dir / "db_system_strings.map.json").unlink()
            (ws.unpacked_dir / "arcs" / "system.arc").unlink()
            (ws.unpacked_dir / "arcs" / "sysprg.arc").unlink()
            for f in ws.patch_output_dir.glob("*"):
                f.unlink()

            legacy_outputs = adapter.inject(
                ws,
                {"script_ja_01": {"0001": "你好"}},
                InjectOptions(extra={"partial": True}),
            )
            legacy_names = {p.name for p in legacy_outputs}
            self.assertIn("system.arc", legacy_names)
            self.assertIn("sysprg.arc", legacy_names)
            self.assertIn("jeweha.exe", legacy_names)


if __name__ == "__main__":
    unittest.main()
