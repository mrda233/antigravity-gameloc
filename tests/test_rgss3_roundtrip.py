r"""
End-to-end verification tests for RPG Maker VX Ace (RGSS3) adapter
against real game directory E:\SteamLibrary\steamapps\common\FALL IN LABYRINTH (strictly read-only).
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
from adapters.rpg.ruby_marshal import loads  # noqa: E402
from core.validator import validate_document, validate_workspace  # noqa: E402
from core.workspace import GameWorkspace  # noqa: E402

LABYRINTH_DIR = Path(r"E:\SteamLibrary\steamapps\common\FALL IN LABYRINTH")


@unittest.skipUnless(LABYRINTH_DIR.is_dir(), "本地 FALL IN LABYRINTH 目录不存在，跳过实机测试")
class TestFallInLabyrinthRgss3(unittest.TestCase):
    def test_detect_extract_validate_inject_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_rgss3_test_") as tmp:
            ws_dir = Path(tmp) / "ws_labyrinth"

            # 1. Detect directly on real Steam game directory (read-only)
            self.assertEqual(gameloc_cli.main(["detect", str(LABYRINTH_DIR)]), 0)

            # 2. Extract Data/*.rvdata2 -> database/ + scripts/
            self.assertEqual(
                gameloc_cli.main(
                    ["extract", str(LABYRINTH_DIR), "--workspace", str(ws_dir)]
                ),
                0,
            )

            ws = GameWorkspace(ws_dir)
            manifest = ws.load_manifest()
            self.assertEqual(manifest.adapter_name, "rpgmaker_rgss3")
            self.assertEqual(manifest.engine_family, "rpg")
            self.assertGreater(manifest.stats["database_documents"], 5)
            self.assertGreater(manifest.stats["script_documents"], 10)
            self.assertGreater(manifest.stats["total_units"], 1000)

            # 3. Copy 03_to_translate -> 04_translated
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)

            # Verify RPG control token circuit breaker on a real unit that has \C[n] or \V[n] or \N[n]
            token_tested = False
            for doc in ws.load_all_document_maps():
                for u in doc.units:
                    if u.tokens:
                        orig_txt = ws.translated_path(doc).read_text(encoding="utf-8")
                        broken_txt = orig_txt.replace(u.tokens[0], "", 1)
                        issues, _ = validate_document(doc, broken_txt)
                        self.assertTrue(
                            any(i.code == "TOKEN_MISMATCH" for i in issues),
                            f"破坏 RPG 控制符 {u.tokens[0]!r} 必须触发 TOKEN_MISMATCH 熔断",
                        )
                        token_tested = True
                        break
                if token_tested:
                    break
            self.assertTrue(token_tested, "应至少在实机样本中找到 1 条含 RPG 控制符的条目进行熔断验证")

            # 4. Simulate real edits on database/Items.txt AND scripts/CommonEvents.txt
            items_txt = ws.translated_dir / "database" / "Items.txt"
            self.assertTrue(items_txt.is_file())
            items_lines = items_txt.read_text(encoding="utf-8").splitlines()
            item_marker = "【实测改写道具】超级回复药"
            for i, line in enumerate(items_lines):
                if line.startswith("[#0001] [name] "):
                    items_lines[i] = f"[#0001] [name] {item_marker}"
                    break
            items_txt.write_text("\n".join(items_lines) + "\n", encoding="utf-8")

            # Edit first unit in CommonEvents.txt (also test multiline expansion!)
            ce_doc = ws.load_document_map("script_CommonEvents")
            ce_txt = ws.translated_dir / "scripts" / "CommonEvents.txt"
            ce_orig = ce_txt.read_text(encoding="utf-8")
            # Preserve any tokens in unit 0001 while replacing visible text
            u0 = ce_doc.units[0]
            ce_marker = "【实测改写公共事件】第一行\n第二行测试" + "".join(u0.tokens)
            ce_replaced = ce_orig.replace(f"[#0001] {u0.source}", f"[#0001] {ce_marker}", 1)
            self.assertNotEqual(ce_orig, ce_replaced)
            ce_txt.write_text(ce_replaced, encoding="utf-8")

            # 5. Validate (must pass with 0 errors across all files & units)
            report, _ = validate_workspace(ws)
            self.assertTrue(report.ok, f"校验失败：{report.errors[:5]}")
            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 0)

            # 6. Inject -> 05_patch_output/Data/*.rvdata2
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)

            out_data = ws.patch_output_dir / "Data"
            self.assertTrue((out_data / "Items.rvdata2").is_file())
            self.assertTrue((out_data / "CommonEvents.rvdata2").is_file())

            # 7. Re-parse injected Items.rvdata2 and verify exact write-back
            items_ast = loads((out_data / "Items.rvdata2").read_bytes())
            items_doc = ws.load_document_map("db_Items")
            first_item_idx = int(items_doc.units[0].meta["index"])
            self.assertEqual(items_ast[first_item_idx].get("@name").text(), item_marker)

            # 8. Re-parse injected CommonEvents.rvdata2 and verify multiline 401 splicing
            ce_ast = loads((out_data / "CommonEvents.rvdata2").read_bytes())
            ce_idx = int(u0.meta["ce_index"])
            cmd_start = int(u0.meta["cmd_start"])
            cmd_list = ce_ast[ce_idx].get("@list")
            self.assertEqual(cmd_list[cmd_start].get("@parameters")[0].text(), "【实测改写公共事件】第一行")
            self.assertEqual(
                cmd_list[cmd_start + 1].get("@parameters")[0].text(),
                "第二行测试" + "".join(u0.tokens),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
