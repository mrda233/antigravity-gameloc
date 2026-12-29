"""Unit tests for the TEATIME LoveDeath 555 native adapter (text/*.txt + EXE GBK/LAA patch)."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.teatime_lovedeath import (
    TeatimeLoveDeathAdapter,
    apply_teatime_script_edits,
    encode_gbk_safe,
    parse_teatime_script,
    patch_teatime_exe_gbk,
)
from adapters.registry import create_default_registry
from core.models import InjectOptions
from core.workspace import GameWorkspace

SAMPLE_EVENT_SCRIPT = (
    "//DEATH5_Main001\r\n"
    "[ScenarioOutFlag]\r\n"
    "0\r\n"
    "\r\n"
    "[TextStart]\r\n"
    "【悠】\r\n"
    "「ありえなーい！それはない、絶対ない！」\r\n"
    "[TextEnd]\r\n"
    "\r\n"
    "[TextStart]\r\n"
    "【瑞乃】\r\n"
    "「えぇ？　あるよぉ？\r\n"
    "　味噌汁にマヨネーズおいしいよぉ？」\r\n"
    "[TextEnd ]\r\n"
    "\r\n"
    "[TextStart]\r\n"
    "\r\n"
    "にゅふふっと微笑んでいる彼女。\r\n"
    "[TextEnd]\r\n"
    "\r\n"
    "[Choices]\r\n"
    "2\r\n"
    "「もう少し甘いほう」\r\n"
    "「そのままがいいかな」\r\n"
    "event/sen_4_a.txt\r\n"
    "event/sen_4_b.txt\r\n"
)


def _make_synthetic_teatime_exe() -> bytes:
    """Build a minimal valid PE32 image containing the exact LoveDeath555 patch signatures."""
    buf = bytearray(0x400)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    # Machine=x86 (0x14c), Characteristics=0x0102 (no LAA 0x0020)
    struct.pack_into("<H", buf, pe_off + 4, 0x014C)
    struct.pack_into("<H", buf, pe_off + 22, 0x0102)
    # OptionalHeader Magic = PE32 (0x010b)
    struct.pack_into("<H", buf, pe_off + 24, 0x010B)

    # 1. CreateFontA charset push
    cf_sig = b"\x6a\x07\x68\x80\x00\x00\x00" + b"\x6a\x00" * 7 + b"\x50\xff\x15\x20\xe0\x6d\x00"
    buf[0x120 : 0x120 + len(cf_sig)] = cf_sig

    # 2. D3DXCreateFontIndirectA charset mov
    d3dx_sig = b"\xc7\x44\x24\x14\x90\x01\x00\x00\x89\x4c\x24\x18\x89\x54\x24\x1c\xc6\x44\x24\x20\x80"
    buf[0x160 : 0x160 + len(d3dx_sig)] = d3dx_sig

    # 3. Two Shift-JIS lead-byte checks
    sjis_sig = b"\x3c\x81\x72\x04\x3c\x9f\x76\x06\x04\x20\x3c\x1c\x77\x07"
    buf[0x1A0 : 0x1A0 + len(sjis_sig)] = sjis_sig
    buf[0x1C0 : 0x1C0 + len(sjis_sig)] = sjis_sig

    # 4. Japanese font names
    f1 = "ＭＳ ゴシック".encode("cp932") + b"\x00"
    f2 = "ＭＳ Ｐゴシック".encode("cp932") + b"\x00"
    buf[0x200 : 0x200 + len(f1)] = f1
    buf[0x220 : 0x220 + len(f2)] = f2
    return bytes(buf)


class TestTeatimeLoveDeathRoundtrip(unittest.TestCase):
    def test_parse_and_apply_script_edits_preserves_structure(self):
        _, items = parse_teatime_script(SAMPLE_EVENT_SCRIPT)
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0]["kind"], "dialogue")
        self.assertEqual(items[0]["speaker"], "悠")
        self.assertEqual(items[1]["kind"], "dialogue")
        self.assertEqual(items[1]["speaker"], "瑞乃")
        self.assertIn("\n", items[1]["text"])
        self.assertEqual(items[2]["kind"], "narration")
        self.assertEqual(items[3]["kind"], "choice")
        self.assertEqual(items[4]["kind"], "choice")

        patched = apply_teatime_script_edits(
            SAMPLE_EVENT_SCRIPT,
            speaker_edits={items[1]["speaker_line"]: "瑞乃"},
            slice_edits=[
                (items[0]["body_start"], items[0]["body_end"], ["「不可能！绝对不可能！」"]),
                (items[3]["body_start"], items[3]["body_end"], ["「稍微甜一点的」"]),
            ],
        )
        self.assertIn("「不可能！绝对不可能！」\r\n[TextEnd]", patched)
        self.assertIn("[TextEnd ]", patched)
        self.assertIn("「稍微甜一点的」\r\n「そのままがいいかな」\r\nevent/sen_4_a.txt", patched)

    def test_patch_teatime_exe_gbk_and_laa(self):
        raw_exe = _make_synthetic_teatime_exe()
        patched, stats = patch_teatime_exe_gbk(raw_exe)
        self.assertEqual(stats["create_font_charset"], 1)
        self.assertEqual(stats["d3dx_font_charset"], 1)
        self.assertEqual(stats["sjis_lead_patched"], 2)
        self.assertEqual(stats["fonts_patched"], 2)
        self.assertEqual(stats["laa_patched"], 1)

        # Verify LAA flag is now set
        pe_off = struct.unpack_from("<I", patched, 0x3C)[0]
        chars = struct.unpack_from("<H", patched, pe_off + 22)[0]
        self.assertTrue(bool(chars & 0x0020))
        self.assertIn(b"SimHei\x00", patched)
        self.assertNotIn(b"\x3c\x9f\x76\x06", patched)
        self.assertEqual(patched.count(b"\x3c\xfe\x76\x06"), 2)

    def test_adapter_detect_extract_and_gbk_roundtrip_inject(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "LoveDeath555"
            (game_dir / "text" / "event").mkdir(parents=True)
            (game_dir / "odf").mkdir(parents=True)
            (game_dir / "text" / "event" / "000000.txt").write_bytes(
                SAMPLE_EVENT_SCRIPT.encode("cp932")
            )
            (game_dir / "LoveDeath555.exe").write_bytes(_make_synthetic_teatime_exe())

            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            adapter, det = best
            self.assertEqual(adapter.name, "teatime_lovedeath")
            self.assertGreaterEqual(det.confidence, 0.9)

            ws = GameWorkspace(root / "ws")
            docs = adapter.extract(game_dir, ws)
            doc_ids = {d.doc_id for d in docs}
            self.assertIn("db_names", doc_ids)
            self.assertIn("script_event_main", doc_ids)

            mf = ws.load_manifest()
            self.assertEqual(mf.project_name, "LoveDeath555")
            self.assertEqual(mf.encoding, "gbk")

            # Build translated docs (including unchanged homograph speaker "悠" to test GBK re-encoding)
            tr_docs = {
                "db_names": {"0001": "悠", "0002": "瑞乃"},
                "script_event_main": {
                    "0001": "「不可能！绝对不可能！」",
                    "0002": "「诶？有的哦？\n　味噌汤里加蛋黄酱很好吃的哦？」",
                    "0003": "嘿嘿笑着的她。",
                    "0004": "「稍微甜一点的」",
                    "0005": "「就这样就好」",
                },
            }
            outs = adapter.inject(ws, tr_docs, options=InjectOptions(extra={"partial": True}))
            out_names = {p.name for p in outs}
            self.assertIn("000000.txt", out_names)
            self.assertIn("LoveDeath555.exe", out_names)

            out_txt = (ws.patch_output_dir / "text" / "event" / "000000.txt").read_bytes()
            decoded = out_txt.decode("gbk")
            self.assertIn("【悠】", decoded)
            self.assertIn("「不可能！绝对不可能！」", decoded)
            self.assertIn("「稍微甜一点的」", decoded)
            self.assertIn("event/sen_4_a.txt", decoded)

    def test_encode_gbk_safe_handles_cp932_symbols(self):
        b = encode_gbk_safe("测试・符号〜♡♪")
        s = b.decode("gbk")
        self.assertIn("测试·符号", s)

    def test_marker_dividers_never_leak_into_parsed_units(self):
        from core.ir_codec import parse_anchored_text

        sample = (
            "[#0001] [narration] 第一句。\n\n"
            "---------- 【event/010010.txt】 ----------\n\n"
            "[#0002] 【悠】 「第二句。」\n\n"
            "=== event/eve_0010.txt ===\n\n"
            "[#0003] [narration] 第三句。\n"
        )
        parsed = parse_anchored_text(sample)
        self.assertEqual(parsed.entries["0001"], "[narration] 第一句。")
        self.assertEqual(parsed.entries["0002"], "【悠】 「第二句。」")
        self.assertEqual(parsed.entries["0003"], "[narration] 第三句。")
        self.assertNotIn("===", parsed.entries["0002"])


if __name__ == "__main__":
    unittest.main()
