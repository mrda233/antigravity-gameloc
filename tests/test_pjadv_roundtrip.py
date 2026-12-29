"""Unit & roundtrip tests for the pure-Python PJADV adapter."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.pjadv import (
    PAC2_MAGIC,
    SF_MAGIC,
    TF_MAGIC,
    PjadvAdapter,
    decode_textdata_bin,
    parse_pac2_index,
    parse_scenario_text_refs,
    parse_textdata_entries,
    pjadv_xor_crypt,
    read_pac2_member,
)
from core.models import InjectOptions
from core.workspace import GameWorkspace


def _build_mock_pjadv_game(game_dir: Path, *, softdenchi: bool = True) -> None:
    game_dir.mkdir(parents=True, exist_ok=True)
    if softdenchi:
        (game_dir / "p_ark200.exe").write_bytes(b"MZ" + b"\x00" * 128 + b"SoftDenchi")
        (game_dir / "main.bin").write_bytes(b"SD_PROTECTED_PAYLOAD")
    else:
        (game_dir / "P_ARK.exe").write_bytes(b"MZ" + b"\x00" * 128)

    strings = [
        "ハヤウェイ",
        "「おはよう、プリーシア！」",
        "プリーシア",
        "「遅刻するわよ！」",
        "剣を取る",
        "魔法を唱える",
    ]
    td_plain = bytearray(TF_MAGIC)
    td_plain.extend(struct.pack("<I", len(strings)))
    offsets = []
    for s in strings:
        offsets.append(len(td_plain))
        td_plain.extend(s.encode("cp932"))
        td_plain.extend(b"\x00\x00")
    td_enc = pjadv_xor_crypt(bytes(td_plain))

    sc = bytearray(SF_MAGIC)
    sc.extend(struct.pack("<I", 4))
    sc.extend(b"bbbbccccddddeeee")
    sc.extend(struct.pack("<4I", 0x80000307, 1, offsets[0], offsets[1]))
    sc.extend(struct.pack("<4I", 0x80000406, 2, offsets[2], offsets[3]))
    sc.extend(struct.pack("<2I", 0x01010203, offsets[4]))
    sc.extend(struct.pack("<2I", 0x01010203, offsets[5]))
    sc_bytes = bytes(sc)

    members = [("textdata.bin", td_enc), ("scenario.dat", sc_bytes), ("Archive.ini", b"file=archive.dat\r\n")]
    names_buf = bytearray()
    meta_buf = bytearray()
    cur_off = 0
    for name, blob in members:
        nb = name.encode("cp932")
        names_buf.extend(nb + b"\x00" * (32 - len(nb)))
        meta_buf.extend(struct.pack("<II", cur_off, len(blob)))
        cur_off += len(blob)

    with (game_dir / "archive.dat").open("wb") as f:
        f.write(PAC2_MAGIC)
        f.write(struct.pack("<I", len(members)))
        f.write(names_buf)
        f.write(meta_buf)
        for _, blob in members:
            f.write(blob)


class TestPjadvRoundtrip(unittest.TestCase):
    def test_xor_crypt_is_symmetric(self) -> None:
        raw = b"PJADV_TF0001\x01\x00\x00\x00test\x00\x00"
        enc = pjadv_xor_crypt(raw)
        self.assertNotEqual(enc, raw)
        self.assertEqual(pjadv_xor_crypt(enc), raw)

    def test_detect_extract_inject_softdenchi_safe_roundtrip(self) -> None:
        adapter = PjadvAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "PrismArk_DLVer"
            _build_mock_pjadv_game(game_dir, softdenchi=True)

            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det.adapter_name, "pjadv")
            self.assertEqual(det.engine_family, "adv")
            self.assertTrue(det.details["softdenchi"])

            ws = GameWorkspace(root / "ws")
            docs = adapter.extract(game_dir, ws)
            doc_by_id = {d.doc_id: d for d in docs}
            self.assertIn("db_names", doc_by_id)
            self.assertIn("script_part_001", doc_by_id)
            self.assertEqual(len(doc_by_id["db_names"].units), 2)
            self.assertEqual(len(doc_by_id["script_part_001"].units), 4)

            tr_docs = {
                "db_names": {"0001": "哈亚维", "0002": "普莉西亚"},
                "script_part_001": {
                    "0001": "「早安，普莉西亚！今天天气真不错啊！」",
                    "0002": "「要迟到了哦！」",
                    "0003": "拿起宝剑",
                    "0004": "咏唱魔法",
                },
            }
            outs = adapter.inject(
                ws,
                tr_docs,
                options=InjectOptions(extra={"repack_archive": True, "sjis_tunnel": False}),
            )
            out_names = {p.name for p in outs}
            self.assertEqual(out_names, {"textdata.bin", "scenario.dat", "archive.dat"})
            self.assertNotIn("p_ark200.exe", out_names)
            self.assertNotIn("main.bin", out_names)

            out_td = (ws.patch_output_dir / "textdata.bin").read_bytes()
            out_sc = (ws.patch_output_dir / "scenario.dat").read_bytes()
            dec_td, was_enc = decode_textdata_bin(out_td)
            self.assertTrue(was_enc)
            _, entries = parse_textdata_entries(dec_td)
            off_to_raw = {off: raw for off, raw, _ in entries}

            events, _ = parse_scenario_text_refs(out_sc, set(off_to_raw.keys()))
            self.assertEqual(len(events), 4)
            self.assertEqual(off_to_raw[events[0]["name_off"]].decode("gbk"), "哈亚维")
            self.assertEqual(
                off_to_raw[events[0]["text_off"]].decode("gbk"),
                "「早安，普莉西亚！今天天气真不错啊！」",
            )
            self.assertEqual(off_to_raw[events[2]["text_off"]].decode("gbk"), "拿起宝剑")

            repacked_td = read_pac2_member(ws.patch_output_dir / "archive.dat", "textdata.bin")
            self.assertEqual(repacked_td, out_td)
            _, idx_entries = parse_pac2_index(ws.patch_output_dir / "archive.dat")
            self.assertEqual(len(idx_entries), 3)

    def test_sjis_tunnel_codec_and_default_inject(self) -> None:
        from adapters.adv.pjadv import SjisTunnelCodec, _parse_cmap_bmp, _read_sfnt_tables, find_default_cn_font

        codec = SjisTunnelCodec.from_texts(["那一天，我们拿起宝剑！", "「早安，普莉西亚！」"])
        self.assertIn("剑", codec.char_to_slot)
        self.assertIn("们", codec.char_to_slot)
        encoded = codec.encode("那一天，我们拿起宝剑！")
        # Must decode cleanly as CP932 with zero half-width katakana bytes
        decoded_cp932 = encoded.decode("cp932")
        self.assertTrue(len(decoded_cp932) > 0)
        self.assertEqual(decoded_cp932.encode("cp932"), encoded)

        with tempfile.TemporaryDirectory() as td:
            game_dir = Path(td) / "game"
            game_dir.mkdir()
            _build_mock_pjadv_game(game_dir, softdenchi=True)
            ws = GameWorkspace(Path(td) / "ws")
            adapter = PjadvAdapter()
            adapter.extract(game_dir, ws)
            tr_docs = {
                "db_names": {"0001": "哈雅威", "0002": "普莉西亚"},
                "script_part_001": {
                    "0001": "「早安，普莉西亚！那一天我们出发了！」",
                    "0002": "「要迟到了哦！」",
                    "0003": "拿起宝剑",
                    "0004": "咏唱魔法",
                },
            }
            outs = adapter.inject(ws, tr_docs)
            out_names = {p.name for p in outs}
            self.assertIn("textdata.bin", out_names)
            self.assertIn("scenario.dat", out_names)
            self.assertIn("pjadv_sjis_tunnel_map.json", out_names)

            if find_default_cn_font() is not None:
                import json

                ttf_path = ws.patch_output_dir / "PrismArkCN.ttf"
                self.assertTrue(ttf_path.is_file())
                uif_path = ws.patch_output_dir / "uif_config.json"
                self.assertTrue(uif_path.is_file())
                uif_cfg = json.loads(uif_path.read_text(encoding="utf-8"))
                self.assertTrue(uif_cfg["font_manager"]["enable"])
                self.assertEqual(uif_cfg["font_manager"]["resource_files"], ["PrismArkCN.ttf"])
                self.assertEqual(uif_cfg["font_manager"]["spoof_creation"]["override_face"], "PrismArkCN")
                self.assertEqual(uif_cfg["font_manager"]["spoof_creation"]["override_charset"], 128)
                tunnel_audit = json.loads(
                    (ws.patch_output_dir / "pjadv_sjis_tunnel_map.json").read_text(encoding="utf-8")
                )
                _, tables = _read_sfnt_tables(ttf_path.read_bytes())
                cmap = _parse_cmap_bmp(tables[b"cmap"])
                for cn_ch, info in tunnel_audit.items():
                    donor_cp = int(info["donor_unicode"][2:], 16)
                    cn_cp = ord(cn_ch)
                    if cn_cp in cmap and donor_cp in cmap:
                        self.assertEqual(cmap[donor_cp], cmap[cn_cp])

                # Verify optional UIF proxy DLL auto-copy via uif_dll_path override
                fake_dll = Path(td) / "winmm.dll"
                fake_dll.write_bytes(b"MZ_FAKE_UIF_X86_PROXY")
                outs2 = adapter.inject(ws, tr_docs, InjectOptions(extra={"uif_dll_path": str(fake_dll)}))
                self.assertIn("winmm.dll", {p.name for p in outs2})
                self.assertEqual((ws.patch_output_dir / "winmm.dll").read_bytes(), b"MZ_FAKE_UIF_X86_PROXY")


if __name__ == "__main__":
    unittest.main()
