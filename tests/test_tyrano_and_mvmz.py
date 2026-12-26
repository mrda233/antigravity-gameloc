r"""
Automated round-trip tests for:
1. TyranoScript / Electron app.asar adapter (real E:\Game\CompanyTrip read-only + ASAR repacker)
2. RPG Maker MV / MZ JSON bidirectional adapter (database + scripts + MZ speaker + token guard)
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import gameloc_cli  # noqa: E402
from adapters.adv.tyrano_asar import (  # noqa: E402
    build_asar_from_files,
    extract_asar_files,
    repack_asar_with_overrides,
)
from core.validator import validate_document, validate_workspace  # noqa: E402
from core.workspace import GameWorkspace  # noqa: E402

COMPANY_TRIP_DIR = Path(r"E:\Game\CompanyTrip")


class TestAsarStreamingRepack(unittest.TestCase):
    def test_build_and_repack_asar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_asar_") as tmp:
            root = Path(tmp)
            src_asar = root / "app.asar"
            dst_asar = root / "app_patched.asar"
            src_asar.write_bytes(
                build_asar_from_files(
                    {
                        "data/scenario/scene1.ks": "#ymn\r\n「おはよう」[p]\r\n".encode("utf-8"),
                        "data/image/bg.bin": b"\x89PNG\r\n\x1a\nFAKEIMAGE",
                    }
                )
            )
            repack_asar_with_overrides(
                src_asar,
                dst_asar,
                {"data/scenario/scene1.ks": "#ymn\r\n「早上好」[p]\r\n".encode("utf-8")},
            )
            out_dir = root / "unpacked"
            extract_asar_files(dst_asar, out_dir, ["data/scenario/scene1.ks", "data/image/bg.bin"])
            self.assertEqual(
                (out_dir / "data/scenario/scene1.ks").read_bytes(),
                "#ymn\r\n「早上好」[p]\r\n".encode("utf-8"),
            )
            self.assertEqual(
                (out_dir / "data/image/bg.bin").read_bytes(),
                b"\x89PNG\r\n\x1a\nFAKEIMAGE",
            )


@unittest.skipUnless(COMPANY_TRIP_DIR.is_dir(), "本地 CompanyTrip 目录不存在，跳过实机测试")
class TestCompanyTripLiveReadOnly(unittest.TestCase):
    def test_detect_extract_validate_inject_byte_exact(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_tyrano_test_") as tmp:
            ws_dir = Path(tmp) / "ws_companytrip"

            # 1. Detect
            self.assertEqual(gameloc_cli.main(["detect", str(COMPANY_TRIP_DIR)]), 0)

            # 2. Extract directly from resources/app.asar (read-only)
            self.assertEqual(
                gameloc_cli.main(["extract", str(COMPANY_TRIP_DIR), "--workspace", str(ws_dir)]),
                0,
            )
            ws = GameWorkspace(ws_dir)
            manifest = ws.load_manifest()
            self.assertEqual(manifest.adapter_name, "tyrano_asar")
            self.assertGreater(manifest.stats["script_documents"], 10)
            self.assertGreater(manifest.stats["total_units"], 500)

            # 3. Unmodified round-trip -> validate -> inject -> byte-exact .ks
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)
            report, _ = validate_workspace(ws)
            self.assertTrue(report.ok, f"校验失败：{report.errors[:5]}")
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)

            for doc in ws.load_all_document_maps():
                rel_ks = Path(doc.meta["ks_rel_path"])
                orig_bytes = (ws.unpacked_dir / rel_ks).read_bytes()
                new_bytes = (ws.patch_output_dir / rel_ks).read_bytes()
                self.assertEqual(
                    new_bytes,
                    orig_bytes,
                    f"未修改往返 .ks 发生漂移：{rel_ks}",
                )

            # 4. Simulated edit on botu.txt preserves [p] and CRLF
            botu_txt = ws.translated_dir / "scripts" / "botu.txt"
            self.assertTrue(botu_txt.is_file())
            content = botu_txt.read_text(encoding="utf-8")
            self.assertIn("「皆さん、大丈夫ですか？」", content)
            botu_txt.write_text(
                content.replace("「皆さん、大丈夫ですか？」", "「大家，都没事吧？」", 1),
                encoding="utf-8",
            )
            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 0)
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)

            patched_botu = (ws.patch_output_dir / "data/scenario/botu.ks").read_text(encoding="utf-8")
            self.assertIn("#ymn\n「大家，都没事吧？」[p]", patched_botu)


class TestRpgMakerMvMzRoundTrip(unittest.TestCase):
    def _create_sample_mz_game(self, root: Path) -> None:
        data_dir = root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "System.json").write_text(
            json.dumps(
                {
                    "gameTitle": "テスト迷宮",
                    "currencyUnit": "G",
                    "elements": ["", "炎", "氷"],
                    "terms": {
                        "basic": ["レベル", "Lv"],
                        "params": ["最大HP"],
                        "commands": ["戦う", "逃げる"],
                        "messages": {"actionFailure": "%1には効かなかった！"},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (data_dir / "Items.json").write_text(
            json.dumps(
                [
                    None,
                    {"id": 1, "name": "ポーション", "description": r"HPを\V[1]回復する"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (data_dir / "MapInfos.json").write_text(
            json.dumps([None, {"id": 1, "name": "始まりの村"}], ensure_ascii=False),
            encoding="utf-8",
        )
        (data_dir / "Map001.json").write_text(
            json.dumps(
                {
                    "displayName": "始まりの村",
                    "events": [
                        None,
                        {
                            "id": 1,
                            "name": "村長",
                            "pages": [
                                {
                                    "list": [
                                        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "村長"]},
                                        {"code": 401, "indent": 0, "parameters": [r"ようこそ、\N[1]よ！"]},
                                        {"code": 401, "indent": 0, "parameters": ["旅の準備はできたか？"]},
                                        {"code": 102, "indent": 0, "parameters": [["はい", "いいえ"], 1]},
                                    ]
                                }
                            ],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def test_mz_detect_extract_validate_inject(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gameloc_mz_test_") as tmp:
            game_dir = Path(tmp) / "sample_mz"
            ws_dir = Path(tmp) / "ws_mz"
            self._create_sample_mz_game(game_dir)

            self.assertEqual(gameloc_cli.main(["detect", str(game_dir)]), 0)
            self.assertEqual(
                gameloc_cli.main(["extract", str(game_dir), "--workspace", str(ws_dir)]),
                0,
            )

            ws = GameWorkspace(ws_dir)
            shutil.copytree(ws.to_translate_dir, ws.translated_dir, dirs_exist_ok=True)

            # Circuit breaker check: breaking \V[1] in Items.txt must fail validation
            items_doc = ws.load_document_map("db_Items")
            items_txt = ws.translated_dir / "database" / "Items.txt"
            orig_items = items_txt.read_text(encoding="utf-8")
            issues, _ = validate_document(items_doc, orig_items.replace(r"\V[1]", ""))
            self.assertTrue(any(i.code == "TOKEN_MISMATCH" for i in issues))

            # Translate Items.txt & Map001.txt (including multiline 401 change)
            items_txt.write_text(
                orig_items.replace("ポーション", "回复药水").replace(r"HPを\V[1]回復する", r"恢复\V[1]点生命"),
                encoding="utf-8",
            )
            map_txt = ws.translated_dir / "scripts" / "Map001.txt"
            m_content = map_txt.read_text(encoding="utf-8")
            m_content = m_content.replace("村長", "村长")
            m_content = m_content.replace(
                r"ようこそ、\N[1]よ！" + "\n" + "旅の準備はできたか？",
                r"欢迎你，\N[1]！" + "\n" + "冒险准备好了吗？" + "\n" + "出发吧！",
            )
            m_content = m_content.replace("はい", "准备好了").replace("いいえ", "再等等")
            map_txt.write_text(m_content, encoding="utf-8")

            self.assertEqual(gameloc_cli.main(["validate", "--workspace", str(ws_dir)]), 0)
            self.assertEqual(gameloc_cli.main(["inject", "--workspace", str(ws_dir)]), 0)

            out_items = json.loads((ws.patch_output_dir / "data" / "Items.json").read_text(encoding="utf-8"))
            self.assertEqual(out_items[1]["name"], "回复药水")
            self.assertEqual(out_items[1]["description"], r"恢复\V[1]点生命")

            out_map = json.loads((ws.patch_output_dir / "data" / "Map001.json").read_text(encoding="utf-8"))
            cmd_list = out_map["events"][1]["pages"][0]["list"]
            self.assertEqual(cmd_list[0]["parameters"][4], "村长")
            # 2 original 401 lines expanded cleanly to 3 401 lines
            self.assertEqual([c["parameters"][0] for c in cmd_list[1:4]], [r"欢迎你，\N[1]！", "冒险准备好了吗？", "出发吧！"])
            self.assertEqual(cmd_list[4]["parameters"][0], ["准备好了", "再等等"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
