from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from adapters.adv.artemis_pfs import (
    ArtemisPfsAdapter,
    build_pf8,
    extract_ast_items,
    parse_pfs_file,
    patch_artemis_font_table,
    read_pfs_entry,
)
from adapters.registry import create_default_registry
from core.ir_codec import format_anchored_text
from core.models import ExtractOptions, InjectOptions, ProjectManifest
from core.workspace import GameWorkspace
from mcp_app.mcp_server import GameLocMcpServer


SAMPLE_AST = """ast={
{
{"savetitle",text="学食デート"},
{"select",mode="sceneskip",text1="学食デート",text2="ｘｘ月ｘｘ日（ｘ）",path=":bg/",file="sceneskip"},
crc="29e779b9",
lang="lang_00000",
},
}
text={
[1]={
name={name="頼斗"},
ja={
{
"「おはよう、一行目",
{"rt2"},
"二行目だよ」",
},
},
},
[2]={
vo={
{"vo",file="fem_koh_001",ch="koh"},
},
name={name="琥珀",ja="琥珀"},
ja={
{
"「こちらは",
{"ruby",text="あまいし"},
"天石",
{"/ruby"},
"らぴすちゃん」",
},
},
},
[3]={
select={
ja={
"手前の扉を開いた。",
"奥の扉を開いた。",
},
},
},
}
""".replace("\n", "\r\n")


SAMPLE_LIST_WINDOWS_TBL = """init={
game_language="ja",
font01="font/GenJyuuGothic-Monospace-Medium.ttf",
font02="font/SourceHanSans-Medium.otf",
font03="font/GenJyuuGothic-Monospace-Bold.ttf",
font04="font/SourceHanSans-Bold.otf",
}
"""


class TestArtemisPfsRoundtrip(unittest.TestCase):
    def test_pf8_build_parse_and_tail_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            pfs_path = Path(tmp) / "test.pfs.099"
            payloads = [
                ("script/00_spof_0001_a1.ast", SAMPLE_AST.encode("utf-8")),
                ("system/table/list_windows.tbl", SAMPLE_LIST_WINDOWS_TBL.encode("utf-8")),
            ]
            raw = build_pf8(payloads)
            pfs_path.write_bytes(raw)

            # Verify Part B offset table structure
            self.assertEqual(raw[:3], b"pf8")
            index_size = struct.unpack_from("<I", raw, 3)[0]
            index_data = raw[7 : 7 + index_size]
            part_b_off = struct.unpack_from("<I", index_data, index_size - 4)[0]
            t_count = struct.unpack_from("<I", index_data, part_b_off)[0]
            self.assertEqual(t_count, len(payloads) + 1)

            arc = parse_pfs_file(pfs_path)
            self.assertIsNotNone(arc)
            self.assertEqual(len(arc.entries), 2)
            self.assertEqual(arc.entries[0].name, r"script\00_spof_0001_a1.ast")
            self.assertEqual(read_pfs_entry(arc, arc.entries[0]), SAMPLE_AST.encode("utf-8"))
            self.assertEqual(read_pfs_entry(arc, arc.entries[1]), SAMPLE_LIST_WINDOWS_TBL.encode("utf-8"))

    def test_extract_ast_items_covers_dialogue_ruby_rt2_choice_and_titles(self):
        items = extract_ast_items(SAMPLE_AST, clean_ruby=True)
        kinds = [it["kind"] for it in items]
        self.assertEqual(kinds, ["savetitle", "sceneskip", "dialogue", "dialogue", "choice", "choice"])
        self.assertEqual(items[0]["text"], "学食デート")
        self.assertEqual(items[2]["speaker"], "頼斗")
        self.assertEqual(items[2]["text"], "「おはよう、一行目\n二行目だよ」")
        self.assertEqual(items[3]["speaker"], "琥珀")
        self.assertEqual(items[3]["text"], "「こちらは天石らぴすちゃん」")
        self.assertEqual(items[4]["text"], "手前の扉を開いた。")
        self.assertEqual(items[5]["text"], "奥の扉を開いた。")

    def test_font_table_redirect(self):
        patched = patch_artemis_font_table(
            SAMPLE_LIST_WINDOWS_TBL,
            ["font/SourceHanSans-Medium.otf", "font/SourceHanSans-Bold.otf"],
        )
        self.assertIsNotNone(patched)
        self.assertIn('font01="font/SourceHanSans-Medium.otf"', patched)
        self.assertIn('font03="font/SourceHanSans-Bold.otf"', patched)

    def test_adapter_detect_extract_and_partial_overlay_inject(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            game_dir.mkdir(parents=True, exist_ok=True)
            (game_dir / "iarsys.dll").write_bytes(b"MZ")

            # Base .pfs has old script + font table + bundled SourceHanSans marker
            old_ast = SAMPLE_AST.replace("学食デート", "旧タイトル")
            (game_dir / "PrincessPrincess.pfs").write_bytes(
                build_pf8(
                    [
                        ("script/00_spof_1008_b1.ast", old_ast.encode("utf-8")),
                        ("system/table/list_windows.tbl", SAMPLE_LIST_WINDOWS_TBL.encode("utf-8")),
                        ("font/SourceHanSans-Medium.otf", b"OTTO"),
                        ("font/SourceHanSans-Bold.otf", b"OTTO"),
                    ]
                )
            )
            # Overlay .pfs.010 overrides script/00_spof_1008_b1.ast
            (game_dir / "PrincessPrincess.pfs.010").write_bytes(
                build_pf8([("script/00_spof_1008_b1.ast", SAMPLE_AST.encode("utf-8"))])
            )

            reg = create_default_registry()
            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            adapter, det = best
            self.assertEqual(adapter.name, "artemis_pfs")
            self.assertGreaterEqual(det.confidence, 0.98)
            self.assertEqual(det.details["patch_archive"], "PrincessPrincess.pfs.099")

            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()
            ws.save_manifest(ProjectManifest(game_dir=str(game_dir), adapter_name=adapter.name))

            docs = adapter.extract(game_dir, ws, ExtractOptions(clean_ruby=True))
            self.assertEqual(ws.load_manifest().project_name, game_dir.name)
            doc_ids = [d.doc_id for d in docs]
            self.assertIn("db_names", doc_ids)
            self.assertIn("script_00_spof", doc_ids)

            # Verify overlay .pfs.010 won over base .pfs
            sc_doc = next(d for d in docs if d.doc_id == "script_00_spof")
            self.assertEqual(sc_doc.units[0].source, "学食デート")

            # Translate db_names + partial dialogue in script_00_spof
            db_doc = next(d for d in docs if d.doc_id == "db_names")
            name_tr = {}
            for u in db_doc.units:
                if u.source == "頼斗":
                    name_tr[u.uid] = "赖斗"
                elif u.source == "琥珀":
                    name_tr[u.uid] = "琥珀（中）"
                else:
                    name_tr[u.uid] = u.source

            sc_tr = {u.uid: u.source for u in sc_doc.units}
            sc_tr[sc_doc.units[0].uid] = "食堂约会"
            sc_tr[sc_doc.units[2].uid] = "「早安，第一行\n第二行哦」"
            sc_tr[sc_doc.units[3].uid] = "「这位是天石拉碧丝」"
            sc_tr[sc_doc.units[4].uid] = "推开眼前的门。"

            written = adapter.inject(
                ws,
                {"db_names": name_tr, "script_00_spof": sc_tr},
                InjectOptions(extra={"partial": True}),
            )
            self.assertEqual(len(written), 1)
            out_pfs = written[0]
            self.assertEqual(out_pfs.name, "PrincessPrincess.pfs.099")
            self.assertTrue(out_pfs.is_file())
            arc_out = parse_pfs_file(out_pfs)
            self.assertIsNotNone(arc_out)
            out_map = {e.norm_key: read_pfs_entry(arc_out, e).decode("utf-8") for e in arc_out.entries}

            patched_ast = out_map["script/00_spof_1008_b1.ast"]
            self.assertIn('text="食堂约会"', patched_ast)
            self.assertIn('name={name="頼斗",ja="赖斗"}', patched_ast)
            self.assertIn('name={name="琥珀",ja="琥珀（中）"}', patched_ast)
            self.assertIn('"「早安，第一行",\r\n{"rt2"},\r\n"第二行哦」",', patched_ast)
            self.assertIn('"「这位是天石拉碧丝」",', patched_ast)
            self.assertIn('"推开眼前的门。",', patched_ast)
            # Untranslated choice stays intact
            self.assertIn('"奥の扉を開いた。",', patched_ast)

            patched_tbl = out_map["system/table/list_windows.tbl"]
            self.assertIn('font01="font/SourceHanSans-Medium.otf"', patched_tbl)
            self.assertIn('font03="font/SourceHanSans-Bold.otf"', patched_tbl)

    def test_auto_extract_fallback_when_project_name_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_root = Path(__file__).resolve().parents[1]
            srv = GameLocMcpServer(plugin_root=plugin_root, data_dir=root / "store")
            srv.store.upsert_api_profile(
                {
                    "id": "api_lead",
                    "name": "领航测试节点",
                    "model": "lead-model",
                    "base_url": "https://example.com/v1",
                    "api_key": "sk-lead",
                    "roles": ["lead"],
                    "set_default_lead": True,
                }
            )

            # Case 1: project_name empty -> fallback to adapter_meta.game_title
            ws1 = GameWorkspace(root / "ws_title")
            ws1.ensure_layout()
            ws1.save_manifest(
                ProjectManifest(
                    project_name="",
                    game_dir=str(root / "SomeDir"),
                    adapter_name="artemis_pfs",
                    adapter_meta={"game_title": "PrincessPrincess"},
                )
            )
            with patch("mcp_app.mcp_server.extract_work_style_guide", return_value="# 作品规范\n测试内容"), patch(
                "mcp_app.mcp_server.make_api_translator", return_value=lambda x: x
            ):
                res1 = srv.tool_app_style_guides(
                    {"action": "auto_extract", "workspace": str(ws1.root), "lead_api_id": "api_lead"}
                )
            self.assertFalse(res1.get("isError", False))
            g1 = res1["structuredContent"]["guide"]
            self.assertEqual(g1["id"], "work_PrincessPrincess")
            self.assertEqual(g1["name"], "PrincessPrincess（领航自动提炼）")

            # Case 2: project_name & game_title both empty -> fallback to game_dir folder name
            ws2 = GameWorkspace(root / "ws_dir")
            ws2.ensure_layout()
            ws2.save_manifest(
                ProjectManifest(
                    project_name="",
                    game_dir=str(root / "SHUFFLE_episode2"),
                    adapter_name="artemis_pfs",
                    adapter_meta={},
                )
            )
            with patch("mcp_app.mcp_server.extract_work_style_guide", return_value="# 作品规范\n测试内容2"), patch(
                "mcp_app.mcp_server.make_api_translator", return_value=lambda x: x
            ):
                res2 = srv.tool_app_style_guides(
                    {"action": "auto_extract", "workspace": str(ws2.root), "lead_api_id": "api_lead"}
                )
            self.assertFalse(res2.get("isError", False))
            g2 = res2["structuredContent"]["guide"]
            self.assertEqual(g2["id"], "work_SHUFFLE_episode2")
            self.assertEqual(g2["name"], "SHUFFLE_episode2（领航自动提炼）")

    def test_artemis_standalone_font_patch_and_mcp_font_only(self):
        from adapters.adv.artemis_pfs import patch_artemis_workspace_font
        from pipeline.runner import classify_patch_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()
            tbl_path = ws.unpacked_dir / "system" / "table" / "list_windows.tbl"
            tbl_path.parent.mkdir(parents=True, exist_ok=True)
            tbl_path.write_text(SAMPLE_LIST_WINDOWS_TBL, encoding="utf-8")

            ws.save_manifest(
                ProjectManifest(
                    project_name="PrincessPrincess",
                    game_dir=str(root / "game"),
                    adapter_name="artemis_pfs",
                    adapter_meta={
                        "base_pfs": "PrincessPrincess.pfs",
                        "patch_archive": "PrincessPrincess.pfs.099",
                    },
                )
            )

            fake_fonts_dir = root / "fonts"
            fake_fonts_dir.mkdir(parents=True, exist_ok=True)
            fake_ttf_bytes = b"\x00\x01\x00\x00FAKE_NOTO_SANS_SC_TTF"
            (fake_fonts_dir / "NotoSansSC-VF.ttf").write_bytes(fake_ttf_bytes)

            # 1. Build standalone .pfs.098 font overlay
            res = patch_artemis_workspace_font(
                ws,
                enabled=True,
                font_preset="source_han_sans",
                font_search_dirs=[fake_fonts_dir],
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["output_files"], ["PrincessPrincess.pfs.098"])
            out_font_pfs = ws.patch_output_dir / "PrincessPrincess.pfs.098"
            self.assertTrue(out_font_pfs.is_file())

            arc = parse_pfs_file(out_font_pfs)
            self.assertIsNotNone(arc)
            out_map = {e.norm_key: read_pfs_entry(arc, e) for e in arc.entries}
            self.assertEqual(out_map["font/gameloc_cn.ttf"], fake_ttf_bytes)
            patched_tbl = out_map["system/table/list_windows.tbl"].decode("utf-8")
            for slot in ("font01", "font02", "font03", "font04"):
                self.assertIn(f'{slot}="font/gameloc_cn.ttf"', patched_tbl)

            # 2. Verify classify_patch_files separates .pfs.098 (font) from .pfs.099 (text)
            bd = classify_patch_files(
                ["PrincessPrincess.pfs.099", "PrincessPrincess.pfs.098"],
                {"rpg_font": {"output_files": ["PrincessPrincess.pfs.098"]}},
            )
            self.assertEqual(bd["font"], ["PrincessPrincess.pfs.098"])
            self.assertEqual(bd["text"], ["PrincessPrincess.pfs.099"])

            # 3. Verify MCP tool_app_inject_patch(action="font_only") works for artemis_pfs
            plugin_root = Path(__file__).resolve().parents[1]
            srv = GameLocMcpServer(plugin_root=plugin_root, data_dir=root / "store")
            with patch(
                "adapters.adv.artemis_pfs._default_system_font_dirs",
                return_value=[fake_fonts_dir],
            ):
                r_mcp = srv.tool_app_inject_patch(
                    {
                        "action": "font_only",
                        "workspace": str(ws.root),
                        "rpg_font_enable": True,
                        "rpg_font_preset": "source_han_sans",
                    }
                )
            self.assertFalse(r_mcp.get("isError", False), r_mcp)
            self.assertEqual(r_mcp["structuredContent"]["output_files"], ["PrincessPrincess.pfs.098"])

            # 4. Disable removes .pfs.098
            res_off = patch_artemis_workspace_font(ws, enabled=False)
            self.assertTrue(res_off["ok"])
            self.assertFalse(out_font_pfs.exists())

            # 5. Frontend FONT_SUPPORTED_ADAPTERS includes artemis_pfs
            panel_html = (plugin_root / "mcp_app" / "panel.html").read_text(encoding="utf-8")
            self.assertIn('"artemis_pfs"', panel_html)

    def test_artemis_dual_font_ui_and_body_split(self):
        from adapters.adv.artemis_pfs import patch_artemis_workspace_font

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()
            tbl_path = ws.unpacked_dir / "system" / "table" / "list_windows.tbl"
            tbl_path.parent.mkdir(parents=True, exist_ok=True)
            tbl_path.write_text(SAMPLE_LIST_WINDOWS_TBL, encoding="utf-8")

            ws.save_manifest(
                ProjectManifest(
                    project_name="PrincessPrincess",
                    game_dir=str(root / "game"),
                    adapter_name="artemis_pfs",
                    adapter_meta={
                        "base_pfs": "PrincessPrincess.pfs",
                        "patch_archive": "PrincessPrincess.pfs.099",
                    },
                )
            )

            fake_fonts_dir = root / "fonts"
            fake_fonts_dir.mkdir(parents=True, exist_ok=True)
            ui_bytes = b"\x00\x01\x00\x00FAKE_NOTO_SANS_SC"
            body_bytes = b"\x00\x01\x00\x00FAKE_NOTO_SERIF_SC"
            (fake_fonts_dir / "NotoSansSC-VF.ttf").write_bytes(ui_bytes)
            (fake_fonts_dir / "NotoSerifSC-VF.ttf").write_bytes(body_bytes)

            res = patch_artemis_workspace_font(
                ws,
                enabled=True,
                font_preset="source_han_sans",
                body_font_preset="source_han_serif",
                font_search_dirs=[fake_fonts_dir],
            )
            self.assertTrue(res["ok"], res)
            out_font_pfs = ws.patch_output_dir / "PrincessPrincess.pfs.098"
            arc = parse_pfs_file(out_font_pfs)
            self.assertIsNotNone(arc)
            out_map = {e.norm_key: read_pfs_entry(arc, e) for e in arc.entries}
            self.assertEqual(out_map["font/gameloc_ui.ttf"], ui_bytes)
            self.assertEqual(out_map["font/gameloc_body.ttf"], body_bytes)

            patched_tbl = out_map["system/table/list_windows.tbl"].decode("utf-8")
            self.assertIn('font01="font/gameloc_ui.ttf"', patched_tbl)
            self.assertIn('font02="font/gameloc_ui.ttf"', patched_tbl)
            self.assertIn('font03="font/gameloc_body.ttf"', patched_tbl)
            self.assertIn('font04="font/gameloc_body.ttf"', patched_tbl)

    def test_artemis_partial_and_none_font_injection(self):
        from adapters.adv.artemis_pfs import patch_artemis_workspace_font

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            ws.ensure_layout()
            tbl_path = ws.unpacked_dir / "system" / "table" / "list_windows.tbl"
            tbl_path.parent.mkdir(parents=True, exist_ok=True)
            tbl_path.write_text(SAMPLE_LIST_WINDOWS_TBL, encoding="utf-8")

            ws.save_manifest(
                ProjectManifest(
                    project_name="PrincessPrincess",
                    game_dir=str(root / "game"),
                    adapter_name="artemis_pfs",
                    adapter_meta={
                        "base_pfs": "PrincessPrincess.pfs",
                        "patch_archive": "PrincessPrincess.pfs.099",
                    },
                )
            )

            fake_fonts_dir = root / "fonts"
            fake_fonts_dir.mkdir(parents=True, exist_ok=True)
            ui_bytes = b"\x00\x01\x00\x00FAKE_UI_ONLY"
            body_bytes = b"\x00\x01\x00\x00FAKE_BODY_ONLY"
            (fake_fonts_dir / "NotoSansSC-VF.ttf").write_bytes(ui_bytes)
            (fake_fonts_dir / "NotoSerifSC-VF.ttf").write_bytes(body_bytes)
            out_font_pfs = ws.patch_output_dir / "PrincessPrincess.pfs.098"

            # 1. UI-only: body_font_preset="none" -> only font01/02 patched, font03/04 untouched
            res_ui = patch_artemis_workspace_font(
                ws,
                enabled=True,
                font_preset="source_han_sans",
                body_font_preset="none",
                font_search_dirs=[fake_fonts_dir],
            )
            self.assertTrue(res_ui["ok"], res_ui)
            arc_ui = parse_pfs_file(out_font_pfs)
            self.assertIsNotNone(arc_ui)
            map_ui = {e.norm_key: read_pfs_entry(arc_ui, e) for e in arc_ui.entries}
            self.assertIn("font/gameloc_ui.ttf", map_ui)
            self.assertNotIn("font/gameloc_body.ttf", map_ui)
            tbl_ui = map_ui["system/table/list_windows.tbl"].decode("utf-8")
            self.assertIn('font01="font/gameloc_ui.ttf"', tbl_ui)
            self.assertIn('font02="font/gameloc_ui.ttf"', tbl_ui)
            self.assertIn('font03="font/GenJyuuGothic-Monospace-Bold.ttf"', tbl_ui)
            self.assertIn('font04="font/SourceHanSans-Bold.otf"', tbl_ui)

            # 2. Body-only: font_preset="none" -> only font03/04 patched, font01/02 untouched
            res_body = patch_artemis_workspace_font(
                ws,
                enabled=True,
                font_preset="none",
                body_font_preset="source_han_serif",
                font_search_dirs=[fake_fonts_dir],
            )
            self.assertTrue(res_body["ok"], res_body)
            arc_body = parse_pfs_file(out_font_pfs)
            self.assertIsNotNone(arc_body)
            map_body = {e.norm_key: read_pfs_entry(arc_body, e) for e in arc_body.entries}
            self.assertIn("font/gameloc_body.ttf", map_body)
            self.assertNotIn("font/gameloc_ui.ttf", map_body)
            tbl_body = map_body["system/table/list_windows.tbl"].decode("utf-8")
            self.assertIn('font01="font/GenJyuuGothic-Monospace-Medium.ttf"', tbl_body)
            self.assertIn('font02="font/SourceHanSans-Medium.otf"', tbl_body)
            self.assertIn('font03="font/gameloc_body.ttf"', tbl_body)
            self.assertIn('font04="font/gameloc_body.ttf"', tbl_body)

            # 3. Both "none" -> removes .pfs.098 and returns enabled=False
            res_none = patch_artemis_workspace_font(
                ws,
                enabled=True,
                font_preset="none",
                body_font_preset="none",
                font_search_dirs=[fake_fonts_dir],
            )
            self.assertTrue(res_none["ok"], res_none)
            self.assertFalse(res_none["enabled"])
            self.assertEqual(res_none["output_files"], [])
            self.assertFalse(out_font_pfs.exists())


if __name__ == "__main__":
    unittest.main()
