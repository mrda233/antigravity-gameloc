"""Comprehensive tests for Kirikiri2 / KrKrZ (kirikiri_xp3) dual-mode adapter."""

from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from adapters.adv.kirikiri_xp3 import (
    XP3_FILE_PROTECTED,
    XP3_INDEX_CONTINUE,
    XP3_MAGIC,
    KirikiriXp3Adapter,
    build_xp3,
    derive_xp3dec_lfsr31_key,
    read_xp3_entry_bytes,
    read_xp3_entry_bytes_decrypted,
    read_xp3_index,
    xp3dec_lfsr31_xor,
)
from core.bin_locator import TOOL_SPECS
from core.models import InjectOptions
from core.validator import validate_workspace
from core.workspace import GameWorkspace


def _build_xp3_v2(
    files: dict[str, bytes],
    *,
    protected_flag: bool = False,
    encrypt_scheme: str = "none",
) -> bytes:
    """Build an XP3 v2 archive with 0x80 extended index header for testing."""
    payload_chunks: list[bytes] = []
    index_chunks: list[bytes] = []
    # Header: 11B magic + 8B info_offset(0x17) + 4B minor(1) + 1B flag(0x80) + 8B idx_sz + 8B idx_off = 40B
    cur_offset = 40
    flags_val = XP3_FILE_PROTECTED if protected_flag else 0

    for rel_path in sorted(files.keys()):
        plain = files[rel_path]
        adler = zlib.adler32(plain) & 0xFFFFFFFF
        if encrypt_scheme == "lfsr31":
            stream = xp3dec_lfsr31_xor(plain, adler, 0)
        elif encrypt_scheme == "xor5a":
            stream = bytes(b ^ 0x5A for b in plain)
        else:
            stream = plain
        comp = zlib.compress(stream)
        payload_chunks.append(comp)
        name_u16 = rel_path.encode("utf-16-le")
        info_p = struct.pack("<IQQH", flags_val, len(plain), len(comp), len(name_u16) // 2) + name_u16
        segm_p = struct.pack("<IQQQ", 1, cur_offset, len(plain), len(comp))
        adlr_p = struct.pack("<I", adler)
        body = (
            b"info" + struct.pack("<Q", len(info_p)) + info_p
            + b"segm" + struct.pack("<Q", len(segm_p)) + segm_p
            + b"adlr" + struct.pack("<Q", len(adlr_p)) + adlr_p
        )
        index_chunks.append(b"File" + struct.pack("<Q", len(body)) + body)
        cur_offset += len(comp)

    index_raw = b"".join(index_chunks)
    index_comp = zlib.compress(index_raw)
    index_block = struct.pack("<BQQ", 1, len(index_comp), len(index_raw)) + index_comp
    header = (
        XP3_MAGIC
        + struct.pack("<Q", 0x17)
        + struct.pack("<I", 1)
        + struct.pack("<B", XP3_INDEX_CONTINUE)
        + struct.pack("<QQ", len(index_block), cur_offset)
    )
    return header + b"".join(payload_chunks) + index_block


class TestKirikiriXp3Adapter(unittest.TestCase):
    def test_xp3_v1_and_v2_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample_files = {
                "scenario/first.ks": b"\xff\xfe" + "テスト[p]\r\n".encode("utf-16-le"),
                "scenario/second.ks": "こんにちは[l][r]\n".encode("utf-8"),
            }

            # v1 via build_xp3
            v1_path = root / "v1.xp3"
            v1_path.write_bytes(build_xp3(sample_files))
            info_v1 = read_xp3_index(v1_path)
            self.assertEqual(info_v1.version, 1)
            self.assertFalse(info_v1.has_protected_flag)
            self.assertEqual(len(info_v1.entries), 2)
            for e in info_v1.entries:
                self.assertEqual(read_xp3_entry_bytes(v1_path, e), sample_files[e.name])

            # v2 with 0x80 extended header
            v2_path = root / "v2.xp3"
            v2_path.write_bytes(_build_xp3_v2(sample_files, protected_flag=False))
            info_v2 = read_xp3_index(v2_path)
            self.assertEqual(info_v2.version, 2)
            self.assertFalse(info_v2.has_protected_flag)
            for e in info_v2.entries:
                self.assertEqual(read_xp3_entry_bytes(v2_path, e), sample_files[e.name])

    def test_encrypted_flag_and_fake_plaintext_ciphertext_blocked(self) -> None:
        adapter = KirikiriXp3Adapter()

        # Case 1: 0x80000000 protected flag with unknown filter (xor5a) -> blocked
        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "enc_flag"
            ws_dir = Path(td) / "ws1"
            game_dir.mkdir()
            (game_dir / "game.exe").write_bytes(b"MZ" + b"\x00" * 64)
            (game_dir / "data.xp3.sig").write_bytes(b"sig")
            (game_dir / "data.xp3").write_bytes(
                _build_xp3_v2(
                    {"scenario/first.ks": "テスト[p]\r\n".encode("utf-8")},
                    protected_flag=True,
                    encrypt_scheme="xor5a",
                )
            )
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            self.assertEqual(det.adapter_name, "kirikiri_xp3")
            self.assertAlmostEqual(det.confidence, 0.90)
            self.assertTrue(det.details["needs_krkrextract"])
            self.assertTrue(det.details["has_sig_files"])
            self.assertTrue(det.details["game_exe"].endswith("game.exe"))
            with self.assertRaises(RuntimeError) as ctx:
                adapter.extract(game_dir, GameWorkspace(ws_dir))
            self.assertIn("KrkrExtract", str(ctx.exception))

        # Case 2: flags == 0x0, but .ks payload is .tpm-encrypted ciphertext (like Koikari)
        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "enc_cipher"
            ws_dir = Path(td) / "ws2"
            game_dir.mkdir()
            (game_dir / "koikari.exe").write_bytes(b"MZ" + b"\x00" * 64)
            # Random-looking binary ciphertext (non-UTF8, non-CP932, with NUL/control bytes)
            cipher_bytes = bytes([(i * 73 + 19) & 0xFF for i in range(512)])
            (game_dir / "data.xp3").write_bytes(
                build_xp3({"scenario/first.ks": cipher_bytes})
            )
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            self.assertEqual(det.adapter_name, "kirikiri_xp3")
            self.assertTrue(det.details["needs_krkrextract"])
            with self.assertRaises(RuntimeError) as ctx:
                adapter.extract(game_dir, GameWorkspace(ws_dir))
            self.assertIn("KrkrExtract", str(ctx.exception))

    def test_external_krkrextract_output_priority_and_multicodec_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()

            # Encrypted data.xp3 + existing patch.xp3 (to test auto patch2.xp3 naming)
            (game_dir / "data.xp3").write_bytes(
                _build_xp3_v2({"scenario/dummy.ks": b"\x00\x01\x02\x03\xfe\xff"}, protected_flag=True)
            )
            (game_dir / "patch.xp3").write_bytes(build_xp3({"dummy.txt": b"existing"}))

            # External KrkrExtract_Output/ with 3 encodings (UTF-16LE BOM, UTF-8, CP932) + quote-aware [0]
            out_dir = game_dir / "KrkrExtract_Output" / "scenario"
            out_dir.mkdir(parents=True)

            ks_u16 = (
                "; comment line\r\n"
                "*start|開始\r\n"
                "[iscript]\r\n"
                "f.msg = '無視されるスクリプト';\r\n"
                "[endscript]\r\n"
                '[ptext text="&f.day + sf.ui[0][1]" x="10"]\r\n'
                '[if exp="f.item[0]==null"]\r\n'
                '[endif]\r\n'
                '[glink text="森へ行く" target="*forest"]\r\n'
                '[glink text="&sf.dynamic[0]" target="*dyn"]\r\n'
                '「おはよう、[ruby text="ひなた"]陽向！」[p]\r\n'
            )
            ks_utf8 = (
                "@cm\n"
                "静かな朝が訪れた。[l][r]\n"
            )
            ks_cp932 = (
                "; shift-jis script\r\n"
                "約束の場所へ向かう。[p]\r\n"
            )

            (out_dir / "ch01_u16.ks").write_bytes(b"\xff\xfe" + ks_u16.encode("utf-16-le"))
            (out_dir / "ch02_utf8.ks").write_bytes(ks_utf8.encode("utf-8"))
            (out_dir / "ch03_sjis.ks").write_bytes(ks_cp932.encode("cp932"))

            adapter = KirikiriXp3Adapter()
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            self.assertEqual(det.details["source_mode"], "external_unpacked")
            self.assertEqual(det.details["external_dir"], "KrkrExtract_Output")
            self.assertFalse(det.details["needs_krkrextract"])

            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}
            self.assertEqual(len(docs), 3)

            # Verify quote-aware filtering on ch01_u16.ks
            u16_sources = [u.source for u in by_id["ks_scenario_ch01_u16"].units]
            self.assertEqual(
                u16_sources,
                ["森へ行く", '「おはよう、[ruby text="ひなた"]陽向！」'],
            )
            for s in u16_sources:
                self.assertNotIn("==null", s)
                self.assertNotIn('x="10"', s)
                self.assertNotIn("無視されるスクリプト", s)

            # Translate ch01 & ch02, leave ch03 untouched for partial preview test first
            tr_map = {
                "森へ行く": "前往森林",
                '「おはよう、[ruby text="ひなた"]陽向！」': '「早上好，[ruby text="ひなた"]阳向！」',
                "静かな朝が訪れた。": "宁静的清晨降临了。",
                "約束の場所へ向かう。": "約束の場所へ。",  # valid CP932 to test strict CP932 preservation
            }
            for doc in docs:
                txt = ws.to_translate_path(doc).read_text(encoding="utf-8")
                for k, v in tr_map.items():
                    txt = txt.replace(k, v)
                dst = ws.translated_path(doc)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(txt, encoding="utf-8")

            report, parsed_docs = validate_workspace(ws)
            self.assertTrue(report.ok, report.issues)

            # 1) Partial preview patch (only ch01)
            only_ch01 = {"ks_scenario_ch01_u16": parsed_docs["ks_scenario_ch01_u16"]}
            with self.assertRaises(RuntimeError):
                adapter.inject(ws, only_ch01)
            outs_partial = adapter.inject(ws, only_ch01, InjectOptions(extra={"partial": True}))
            # Existing patch.xp3 in game_dir -> auto-avoided to patch2.xp3
            self.assertEqual(outs_partial, [ws.patch_output_dir / "patch2.xp3"])
            p_info = read_xp3_index(outs_partial[0])
            self.assertEqual(sorted(e.name for e in p_info.entries), ["ch01_u16.ks", "scenario/ch01_u16.ks"])

            # 2) Full patch.xp3 (auto patch2.xp3) preserving exact encodings & EOLs
            outs_full = adapter.inject(ws, parsed_docs)
            out_xp3 = ws.patch_output_dir / "patch2.xp3"
            self.assertEqual(outs_full, [out_xp3])
            f_info = read_xp3_index(out_xp3)
            entry_map = {e.name: read_xp3_entry_bytes(out_xp3, e) for e in f_info.entries}

            # UTF-16LE BOM preserved
            b_u16 = entry_map["scenario/ch01_u16.ks"]
            self.assertTrue(b_u16.startswith(b"\xff\xfe"))
            t_u16 = b_u16[2:].decode("utf-16-le")
            self.assertIn('[glink text="前往森林" target="*forest"]\r\n', t_u16)
            self.assertIn('「早上好，[ruby text="ひなた"]阳向！」[p]\r\n', t_u16)
            self.assertIn('[if exp="f.item[0]==null"]\r\n', t_u16)

            # UTF-8 & LF preserved
            b_u8 = entry_map["scenario/ch02_utf8.ks"]
            self.assertFalse(b_u8.startswith(b"\xff\xfe"))
            self.assertEqual(b_u8.decode("utf-8"), "@cm\n宁静的清晨降临了。[l][r]\n")

            # CP932 & CRLF preserved
            b_sjis = entry_map["scenario/ch03_sjis.ks"]
            self.assertEqual(b_sjis.decode("cp932"), "; shift-jis script\r\n約束の場所へ。[p]\r\n")

            # 3) loose_output=True writes loose .ks files
            outs_loose = adapter.inject(ws, parsed_docs, InjectOptions(extra={"loose_output": True}))
            self.assertEqual(len(outs_loose), 3)
            self.assertTrue((ws.patch_output_dir / "scenario" / "ch01_u16.ks").is_file())

    def test_krkrextract_registered_in_bin_locator(self) -> None:
        self.assertIn("KrkrExtract", TOOL_SPECS)
        spec = TOOL_SPECS["KrkrExtract"]
        self.assertEqual(spec.family, "adv")
        self.assertIn("KrkrExtract/KrkrExtract.Lite.exe", spec.candidates)

    def test_detect_steam_app_id_from_appmanifest(self) -> None:
        from mcp_app.mcp_server import GameLocMcpServer

        with tempfile.TemporaryDirectory() as td:
            steamapps = Path(td) / "steamapps"
            game_dir = steamapps / "common" / "Koikari"
            game_dir.mkdir(parents=True)
            (steamapps / "appmanifest_1662850.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"1662850"\n\t"installdir"\t\t"Koikari"\n}\n',
                encoding="utf-8",
            )
            self.assertEqual(GameLocMcpServer._detect_steam_app_id(game_dir), "1662850")

    def test_cp932_ciphertext_rejected_in_external_dir(self) -> None:
        from adapters.adv.kirikiri_xp3 import detect_ks_encoding

        # Repeating 12-byte encrypted blocks that happen to be valid CP932 bytes (like Koikari)
        fake_cp932 = bytes.fromhex("2a91c5c3ca37c261c89bc2b0") * 40
        self.assertIsNone(detect_ks_encoding(fake_cp932))

        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "koikari_sim"
            out_dir = game_dir / "KrkrExtract_Output" / "data" / "scenario"
            out_dir.mkdir(parents=True)
            (game_dir / "data.xp3").write_bytes(build_xp3({"scenario/a.ks": fake_cp932}))
            for i in range(6):
                (out_dir / f"s{i}.ks").write_bytes(fake_cp932)
            det = KirikiriXp3Adapter().detect(game_dir)
            self.assertIsNotNone(det)
            self.assertTrue(det.details["needs_krkrextract"])

    def test_xp3dec_lfsr31_builtin_decrypt_and_plaintext_fallback(self) -> None:
        # Known key schedule vectors
        self.assertEqual(derive_xp3dec_lfsr31_key(0x00000000), bytes(31))
        self.assertEqual(
            derive_xp3dec_lfsr31_key(0x00000001).hex(),
            "01000080000000400000002000000010000000080000000400000002000000",
        )
        self.assertEqual(
            derive_xp3dec_lfsr31_key(0x12345678).hex(),
            "785634123c2b1a099e158d04cf8a4682674523c1b3a291e059d148f0ac6824",
        )
        self.assertEqual(derive_xp3dec_lfsr31_key(0xFFFFFFFF), b"\xff" * 31)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "game"
            ws_dir = root / "ws"
            game_dir.mkdir()

            ks_main = (
                "@cm\n"
                "[>>]ねー、夏休みどうする？[<<][c]\n"
            ).encode("utf-8")
            ks_patch = b"\xff\xfe" + "パッチ追加テキスト[p]\r\n".encode("utf-16-le")

            # Encrypted data.xp3 (LFSR31), protected media bgm.xp3, and 0x80000000-flagged plaintext patch.xp3
            (game_dir / "data.xp3").write_bytes(
                _build_xp3_v2({"scenario/main/0_1.ks": ks_main}, protected_flag=True, encrypt_scheme="lfsr31")
            )
            (game_dir / "bgm.xp3").write_bytes(
                _build_xp3_v2({"bgm/bgm01.ogg": b"OggS" + b"\x11" * 128}, protected_flag=True, encrypt_scheme="lfsr31")
            )
            (game_dir / "patch.xp3").write_bytes(
                _build_xp3_v2({"scenario/extra.ks": ks_patch}, protected_flag=True, encrypt_scheme="none")
            )

            # Verify per-entry mode classification
            data_info = read_xp3_index(game_dir / "data.xp3")
            plain_data, mode_data = read_xp3_entry_bytes_decrypted(game_dir / "data.xp3", data_info.entries[0])
            self.assertEqual(mode_data, "lfsr31")
            self.assertEqual(plain_data, ks_main)

            patch_info = read_xp3_index(game_dir / "patch.xp3")
            plain_patch, mode_patch = read_xp3_entry_bytes_decrypted(game_dir / "patch.xp3", patch_info.entries[0])
            self.assertEqual(mode_patch, "plain")
            self.assertEqual(plain_patch, ks_patch)

            adapter = KirikiriXp3Adapter()
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            self.assertEqual(det.details["source_mode"], "xp3_direct")
            self.assertFalse(det.details["needs_krkrextract"])
            self.assertEqual(det.details["decrypt_filters"], ["xp3dec_lfsr31"])

            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}
            self.assertEqual(len(docs), 2)
            self.assertEqual([u.source for u in by_id["ks_scenario_main_0_1"].units], ["ねー、夏休みどうする？"])
            self.assertEqual([u.source for u in by_id["ks_scenario_extra"].units], ["パッチ追加テキスト"])

            # Translate & inject -> auto patch2.xp3 (unprotected plaintext)
            for doc in docs:
                txt = ws.to_translate_path(doc).read_text(encoding="utf-8")
                txt = txt.replace("ねー、夏休みどうする？", "喂，暑假打算怎么过？")
                txt = txt.replace("パッチ追加テキスト", "补丁追加文本")
                dst = ws.translated_path(doc)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(txt, encoding="utf-8")

            report, parsed_docs = validate_workspace(ws)
            self.assertTrue(report.ok, report.issues)
            # Also verify flags == 0x0 LFSR31-encrypted XP3 (Steam-style unprotected flag + filtered payload)
            steam_dir = root / "steam_game"
            steam_dir.mkdir()
            (steam_dir / "data.xp3").write_bytes(
                _build_xp3_v2({"scenario/main/0_1.ks": ks_main}, protected_flag=False, encrypt_scheme="lfsr31")
            )
            det_steam = adapter.detect(steam_dir)
            self.assertIsNotNone(det_steam)
            self.assertEqual(det_steam.details["source_mode"], "xp3_direct")
            self.assertFalse(det_steam.details["needs_krkrextract"])
            self.assertEqual(det_steam.details["decrypt_filters"], ["xp3dec_lfsr31"])

            outs = adapter.inject(ws, parsed_docs)
            self.assertEqual(outs, [ws.patch_output_dir / "patch2.xp3"])
            out_info = read_xp3_index(outs[0])
            # Re-encrypted with xp3dec_lfsr31 + includes root-level aliases for Kirikiri patch.xp3> lookup
            self.assertTrue(out_info.has_protected_flag)
            self.assertEqual(
                sorted(e.name for e in out_info.entries),
                ["0_1.ks", "extra.ks", "scenario/extra.ks", "scenario/main/0_1.ks"],
            )
            for e in out_info.entries:
                dec_b, dec_m = read_xp3_entry_bytes_decrypted(outs[0], e)
                self.assertEqual(dec_m, "lfsr31")
                if e.name.endswith("0_1.ks"):
                    self.assertIn("喂，暑假打算怎么过？", dec_b.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
