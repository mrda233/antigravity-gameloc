"""End-to-end roundtrip tests for Studio Mebius DAF/SNR (miris_daf) adapter."""

from __future__ import annotations

import shutil
import struct
import tempfile
import unittest
from pathlib import Path

from adapters.adv.miris_daf import (
    MirisDafAdapter,
    _parse_snr_records,
    decode_snr_bytes,
    parse_daf_archive,
)
from adapters.registry import create_default_registry
from core.validator import validate_workspace
from core.workspace import GameWorkspace

TSUKIKAGEROU_DIR = Path(r"E:\Galgame\月陽炎 DVD Edition")


class TestMirisDafRoundTrip(unittest.TestCase):
    @unittest.skipUnless(TSUKIKAGEROU_DIR.is_dir(), "月陽炎 DVD Edition directory not present")
    def test_detect_extract_validate_inject_roundtrip_and_jump_relocation(self) -> None:
        reg = create_default_registry()
        best = reg.detect_best(TSUKIKAGEROU_DIR)
        self.assertIsNotNone(best)
        adapter, det = best  # type: ignore[misc]
        self.assertEqual(adapter.name, "miris_daf")
        self.assertEqual(det.engine_family, "adv")
        self.assertEqual(det.details["total_snr"], 413 + 156)

        with tempfile.TemporaryDirectory(prefix="gameloc_miris_test_") as tmp:
            ws = GameWorkspace(Path(tmp) / "ws_miris")
            docs = adapter.extract(TSUKIKAGEROU_DIR, ws)
            doc_ids = {d.doc_id for d in docs}
            self.assertIn("db_names", doc_ids)
            self.assertGreater(len(docs), 10)

            # Copy 03_to_translate -> 04_translated and inject a Chinese test line in main_c + db_names
            replaced_src = None
            for doc in docs:
                src_txt = ws.to_translate_path(doc)
                dst_txt = ws.translated_path(doc)
                dst_txt.parent.mkdir(parents=True, exist_ok=True)
                content = src_txt.read_text(encoding="utf-8")
                if doc.doc_id == "script_main_c":
                    for u in doc.units:
                        if u.meta.get("snr_name") == "c_01_02.snr" and u.meta.get("opcode") == 0x0013:
                            replaced_src = u.source
                            content = content.replace(
                                u.source,
                                "社务结束后回房间的途中，在客厅里看到了叶桐小姐。（测试长文本偏移重定位！）",
                                1,
                            )
                            break
                dst_txt.write_text(content, encoding="utf-8")
            self.assertIsNotNone(replaced_src)

            report, translated_docs = validate_workspace(ws)
            self.assertTrue(report.ok, f"Validation errors: {report.errors[:5]}")

            out_files = adapter.inject(ws, translated_docs)
            out_names = sorted(p.name for p in out_files)
            self.assertIn("scenario.arc", out_names)
            self.assertIn("scenari2.arc", out_names)

            # Verify repacked scenario.arc c_01_02.snr has Chinese GBK text AND valid relocated jump offset!
            main_arc = parse_daf_archive((ws.patch_output_dir / "scenario.arc").read_bytes())
            c0102 = dict((e.name, d) for e, d in main_arc)["c_01_02.snr"]
            raw = decode_snr_bytes(c0102, "tukikage_main")
            records, sentinel_off, _ = _parse_snr_records(raw)
            rec_starts = {off for off, _, _ in records} | {sentinel_off}

            found_cn = False
            found_jump = False
            for _off, op, rbytes in records:
                if op == 0x0013 and "叶桐小姐".encode("gbk") in rbytes:
                    found_cn = True
                if op in (0x0006, 0x0007):
                    tgt = struct.unpack_from("<I", rbytes, 6)[0]
                    self.assertIn(tgt, rec_starts, f"Jump target 0x{tgt:x} not on a record boundary!")
                    found_jump = True

            self.assertTrue(found_cn, "Translated GBK Chinese line not found in repacked c_01_02.snr")
            self.assertTrue(found_jump, "Expected jump instruction in c_01_02.snr")


if __name__ == "__main__":
    unittest.main()
