r"""
Phase 1 automated unit & end-to-end round-trip verification tests.

Verifies:
1. core/ir_codec.py: anchor formatting/parsing, blank-line immunity, multiline bodies,
   and read-only 【Speaker】 prefix stripping.
2. core/token_guard.py: ADV and RPG control token diffing (\V[1], \N[2], \n, %1).
3. core/validator.py: circuit breaker catches missing/duplicate/unknown anchors and
   broken control tokens.
4. adapters/adv/bgi_bsi.py:
   - Byte-for-byte lossless round-trip on real AC2 sc._bsi
   - Full CLI + adapter round-trip on real AC2 data (split mode AND --merge-h mode):
     detect -> extract -> simulate edits -> validate -> inject -> re-parse (0 errors)
   - Backend lock enforcement in manifest.json
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import gameloc_cli  # noqa: E402
from adapters.adv.bgi_bsi import parse_bsi, serialize_bsi  # noqa: E402
from adapters.registry import create_default_registry  # noqa: E402
from core.ir_codec import extract_unit_text, format_anchored_text, parse_anchored_text  # noqa: E402
from core.models import DocumentIR, ExtractOptions, InjectOptions, MarkerEntry, TextUnit  # noqa: E402
from core.token_guard import diff_tokens  # noqa: E402
from core.validator import validate_document, validate_workspace  # noqa: E402
from core.workspace import GameWorkspace  # noqa: E402

AC2_ROOT = Path(r"F:\提取\巧克甜恋2")
AC2_SC_BSI = AC2_ROOT / "控制文件" / "sc._bsi"
AC2_STEAM_DIR = Path(r"E:\SteamLibrary\steamapps\common\Amairo Chocolate 2")


class TestCoreUnitModules(unittest.TestCase):
    def test_token_guard_rpg_and_adv(self) -> None:
        d_ok = diff_tokens(
            r"\N[1]获得了\V[10]个\C[2]药草\C[0]！",
            r"\N[1] 拿到了 \V[10] 份 \C[2]草药\C[0]！",
            profile="rpg",
        )
        self.assertFalse(d_ok.has_critical_mismatch)

        d_bad = diff_tokens(
            r"\N[1]获得了\V[10]个药草！",
            r"\N[1]获得了几个药草！",
            profile="rpg",
        )
        self.assertTrue(d_bad.has_critical_mismatch)
        self.assertEqual(d_bad.missing_critical, [r"\V[10]"])

        # ADV literal \n must be preserved
        d_adv = diff_tokens(r"第一行\n第二行", r"第一行第二行", profile="adv")
        self.assertTrue(d_adv.has_critical_mismatch)
        self.assertEqual(d_adv.missing_critical, [r"\n"])

    def test_ir_codec_roundtrip_and_speaker_strip(self) -> None:
        doc = DocumentIR(
            doc_id="script_demo",
            doc_kind="script",
            rel_txt_path="scripts/demo.txt",
            units=[
                TextUnit(uid="0001", source="「早上好」", speaker="莓华"),
                TextUnit(uid="0002", source="【系统提示】这不是说话人前缀", speaker=None),
                TextUnit(uid="0003", source="多行第一行\n多行第二行", speaker=None),
            ],
            markers=[MarkerEntry(before_uid="0001", text="---------- 【场景开始】 ----------")],
        )
        rendered = format_anchored_text(doc)
        # Simulate translator adding extra blank lines and editing unit 0001
        edited = rendered.replace("「早上好」", "「早安，柚希先生」") + "\n\n\n"
        parsed = parse_anchored_text(edited)
        self.assertEqual(parsed.duplicates, [])
        self.assertEqual(parsed.order, ["0001", "0002", "0003"])

        # Unit 0001 had a speaker prefix -> stripped
        t1 = extract_unit_text(parsed.entries["0001"], has_speaker_prefix=True)
        self.assertEqual(t1, "「早安，柚希先生」")

        # Unit 0002 had NO speaker prefix -> leading 【系统提示】 MUST NOT be stripped
        t2 = extract_unit_text(parsed.entries["0002"], has_speaker_prefix=False)
        self.assertEqual(t2, "【系统提示】这不是说话人前缀")

        # Unit 0003 preserves internal newline
        t3 = extract_unit_text(parsed.entries["0003"], has_speaker_prefix=False)
        self.assertEqual(t3, "多行第一行\n多行第二行")

    def test_validator_circuit_breaker(self) -> None:
        doc = DocumentIR(
            doc_id="db_items",
            doc_kind="database",
            rel_txt_path="database/items.txt",
            token_profile="rpg",
            units=[
                TextUnit(uid="0001", source=r"恢复\V[1]点生命"),
                TextUnit(uid="0002", source="铁剑"),
            ],
        )
        bad_text = "[#0001] 恢复大量生命\n[#0001] 重复\n[#9999] 未知\n"
        issues, _ = validate_document(doc, bad_text)
        codes = {i.code for i in issues}
        self.assertIn("DUPLICATE_ANCHOR", codes)
        self.assertIn("UNKNOWN_ANCHOR", codes)
        self.assertIn("MISSING_ANCHOR", codes)
        self.assertIn("TOKEN_MISMATCH", codes)


@unittest.skipUnless(AC2_SC_BSI.is_file(), "本地巧克甜恋2回归样本不存在，跳过实测用例")
class TestAc2RealRoundTrip(unittest.TestCase):
    def test_bsi_binary_byte_identity(self) -> None:
        raw = AC2_SC_BSI.read_bytes()
        sections = parse_bsi(raw)
        rebuilt = serialize_bsi(sections)
        self.assertEqual(raw, rebuilt, "parse_bsi -> serialize_bsi 必须逐字节完全一致")

    def _run_full_roundtrip(self, merge_h: bool) -> None:
        orig_sections = parse_bsi(AC2_SC_BSI.read_bytes())
        orig_map = {sec: list(pairs) for sec, pairs in orig_sections}

        with tempfile.TemporaryDirectory(prefix="gameloc_ac2_test_") as tmp:
            ws_dir = Path(tmp) / ("ws_merged" if merge_h else "ws_split")
            ws = GameWorkspace(ws_dir)

            # 1. Detect
            registry = create_default_registry()
            best = registry.detect_best(AC2_ROOT)
            self.assertIsNotNone(best)
            adapter, det = best
            self.assertEqual(adapter.name, "bgi_bsi")
            self.assertEqual(det.engine_family, "adv")

            # 2. Extract
            docs = adapter.extract(
                AC2_ROOT,
                ws,
                options=ExtractOptions(
                    bsi_path=str(AC2_SC_BSI),
                    merge_h_scenes=merge_h,
                ),
            )
            self.assertGreater(len(docs), 0)
            total_orig_entries = sum(len(pairs) for _, pairs in orig_sections)
            total_extracted_units = sum(len(d.units) for d in docs)
            self.assertEqual(
                total_extracted_units,
                total_orig_entries,
                "提取条目总数必须与 sc._bsi 全部区块条目数 100% 一致",
            )

            if merge_h:
                # In merged mode, 3 H-subscripts should be completely inlined
                manifest = ws.load_manifest()
                self.assertEqual(len(manifest.adapter_meta["consumed_subscripts"]), 3)

            # 3. Copy 03_to_translate -> 04_translated and simulate edits
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)

            # Edit 1: Fix [name2] '貓' -> '猫' in database/name2.txt
            name2_txt = ws.translated_dir / "database" / "name2.txt"
            self.assertTrue(name2_txt.is_file())
            name2_content = name2_txt.read_text(encoding="utf-8")
            self.assertIn("貓", name2_content)
            name2_txt.write_text(name2_content.replace("貓", "猫"), encoding="utf-8")

            # Edit 2: Modify line #0001 in scripts/AC2_00common.txt
            common_txt = ws.translated_dir / "scripts" / "AC2_00common.txt"
            self.assertTrue(common_txt.is_file())
            common_lines = common_txt.read_text(encoding="utf-8").splitlines()
            edited_marker = "【测试改写】第一句验证文本"
            replaced = False
            for idx, line in enumerate(common_lines):
                if line.startswith("[#0001] "):
                    # Keep speaker prefix if present
                    if "】 " in line:
                        prefix = line.split("】 ", 1)[0] + "】 "
                        common_lines[idx] = prefix + edited_marker
                    else:
                        common_lines[idx] = "[#0001] " + edited_marker
                    replaced = True
                    break
            self.assertTrue(replaced)
            common_txt.write_text("\n".join(common_lines) + "\n", encoding="utf-8")

            # 4. Validate (0 errors)
            report, translated_docs = validate_workspace(ws)
            self.assertTrue(
                report.ok,
                f"校验应当 0 错误，实际错误：{report.errors[:5]}",
            )
            self.assertEqual(report.checked_units, total_orig_entries)

            # 5. Backend lock enforcement test
            with self.assertRaises(RuntimeError):
                ws.assert_adapter_locked("msgtool")

            # 6. Inject
            out_files = adapter.inject(ws, translated_docs, options=InjectOptions())
            self.assertEqual(len(out_files), 1)
            out_bsi = out_files[0]
            self.assertTrue(out_bsi.is_file())

            # 7. Re-parse generated sc._bsi and verify every single entry
            new_sections = parse_bsi(out_bsi.read_bytes())
            self.assertEqual(len(new_sections), len(orig_sections))

            changed_count = 0
            for (osec, opairs), (nsec, npairs) in zip(orig_sections, new_sections):
                self.assertEqual(osec, nsec)
                self.assertEqual(len(opairs), len(npairs))
                for i, ((ok, ov), (nk, nv)) in enumerate(zip(opairs, npairs)):
                    self.assertEqual(ok, nk)
                    if osec == "AC2_00common" and i == 0:
                        self.assertEqual(nv, edited_marker)
                        changed_count += 1
                    elif osec == "[name2]" and ov == "貓":
                        self.assertEqual(nv, "猫")
                        changed_count += 1
                    else:
                        self.assertEqual(
                            nv,
                            ov,
                            f"未修改条目发生漂移：{osec}[{i}] key={ok!r}",
                        )
            self.assertEqual(changed_count, 2)

    def test_ac2_roundtrip_split_mode(self) -> None:
        self._run_full_roundtrip(merge_h=False)

    def test_ac2_roundtrip_merged_h_mode(self) -> None:
        self._run_full_roundtrip(merge_h=True)

    def test_cli_end_to_end_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_cli_test_") as tmp:
            ws_dir = Path(tmp) / "ws_cli"
            self.assertEqual(gameloc_cli.main(["detect", str(AC2_ROOT), "--json"]), 0)
            self.assertEqual(
                gameloc_cli.main(
                    [
                        "extract",
                        str(AC2_ROOT),
                        "--workspace",
                        str(ws_dir),
                        "--bsi",
                        str(AC2_SC_BSI),
                    ]
                ),
                0,
            )
            # Without copying to 04_translated/, validate & inject must fail (circuit breaker)
            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 1)
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 1)

            # Copy to 04_translated/ -> validate & inject succeed
            ws = GameWorkspace(ws_dir)
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)
            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 0)
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)
            self.assertEqual(gameloc_cli.main(["status", "--workspace", str(ws_dir)]), 0)

            # Unmodified round-trip output must be byte-for-byte identical to original sc._bsi!
            out_bsi = ws.patch_output_dir / "sc._bsi"
            self.assertEqual(out_bsi.read_bytes(), AC2_SC_BSI.read_bytes())


@unittest.skipUnless(AC2_STEAM_DIR.is_dir(), "本地 Steam 巧克甜恋2 目录不存在，跳过实机直连测试")
class TestAc2SteamLiveReadOnly(unittest.TestCase):
    def test_steam_dir_detect_extract_inject_arc_byte_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_steam_ac2_") as tmp:
            ws_dir = Path(tmp) / "ws_steam"
            # 1. Detect directly on Steam game directory (read-only)
            self.assertEqual(gameloc_cli.main(["detect", str(AC2_STEAM_DIR)]), 0)

            # 2. Extract directly from data06000.arc + data01120.arc/data01121.arc (DSC 1.00)
            self.assertEqual(
                gameloc_cli.main(
                    [
                        "extract",
                        str(AC2_STEAM_DIR),
                        "--workspace",
                        str(ws_dir),
                        "--merge-h",
                    ]
                ),
                0,
            )

            ws = GameWorkspace(ws_dir)
            manifest = ws.load_manifest()
            self.assertEqual(manifest.adapter_meta["source_arc_name"], "data06000.arc")
            # All 10 BGI scripts (9 story + _LanguageSelect) auto-decompressed from DSC 1.00 and aligned!
            self.assertEqual(len(manifest.adapter_meta["aligned_bgi_scripts"]), 10)
            self.assertEqual(len(manifest.adapter_meta["consumed_subscripts"]), 3)
            self.assertEqual(manifest.stats["total_units"], 16696)

            # Verify speaker tags from DSC-decompressed BGI bytecode are present in exported .txt
            common_txt = (ws.to_translate_dir / "scripts" / "AC2_00common.txt").read_text(encoding="utf-8")
            self.assertIn("【", common_txt)

            # 3. Unmodified round-trip -> validate -> inject -> byte-exact data06000.arc!
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)
            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 0)
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)

            out_bsi = ws.patch_output_dir / "sc._bsi"
            out_arc = ws.patch_output_dir / "data06000.arc"
            self.assertTrue(out_bsi.is_file())
            self.assertTrue(out_arc.is_file())

            # Unmodified round-trip sc._bsi must be byte-for-byte identical to decompressed reference!
            if AC2_SC_BSI.is_file():
                self.assertEqual(out_bsi.read_bytes(), AC2_SC_BSI.read_bytes())

            # Repacked data06000.arc must be valid BURIKO ARC20 with en/tc untouched and sc._bsi valid
            from adapters.adv.bgi_arc import parse_arc20

            orig_arc_entries = parse_arc20((AC2_STEAM_DIR / "data06000.arc").read_bytes())
            new_arc_entries = parse_arc20(out_arc.read_bytes())
            self.assertEqual([e.name for e in new_arc_entries], [e.name for e in orig_arc_entries])
            for o_ent, n_ent in zip(orig_arc_entries, new_arc_entries):
                if o_ent.name == "sc._bsi":
                    self.assertEqual(n_ent.data, out_bsi.read_bytes())
                    self.assertEqual(len(parse_bsi(n_ent.data)), 14)
                else:
                    self.assertEqual(n_ent.data, o_ent.data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
