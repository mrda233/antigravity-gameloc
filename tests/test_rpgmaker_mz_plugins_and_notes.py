"""Round-trip tests for RPG Maker MZ database note tags, code 357 notes, and deep plugins.js paths."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from adapters.registry import create_default_registry
from core.validator import validate_workspace
from core.workspace import GameWorkspace


class TestRpgMakerMzPluginsAndNotes(unittest.TestCase):
    def _build_mock_mz_game(self, root: Path) -> None:
        data_dir = root / "data"
        js_dir = root / "js"
        data_dir.mkdir(parents=True, exist_ok=True)
        js_dir.mkdir(parents=True, exist_ok=True)

        (data_dir / "System.json").write_text(
            json.dumps({"gameTitle": "アルミオシオンの医術師", "currencyUnit": "G"}, ensure_ascii=False),
            encoding="utf-8",
        )

        # Items.json with <拡張説明:...> and other preserved tags
        (data_dir / "Items.json").write_text(
            json.dumps(
                [
                    None,
                    {
                        "id": 1,
                        "name": "毒薬",
                        "description": "危険な薬。",
                        "note": (
                            "<CustomTag:keep_me>\n"
                            "<拡張説明:\\C[2]服用すると即死する\\C[0]\n最初の死神ルセンは言う。>\n"
                            "<weight:5>"
                        ),
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # States.json with <説明:...> and other preserved tags
        (data_dir / "States.json").write_text(
            json.dumps(
                [
                    None,
                    {
                        "id": 1,
                        "name": "戦闘不能",
                        "message1": "は倒れた！",
                        "message2": "",
                        "message3": "",
                        "message4": "",
                        "note": "<StateIcon:1><説明:戦闘を継続できない><KeepFlag>",
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # CommonEvents.json with LL_InfoPopupWIndow (messageText + seName) & BookReader (@type note textData)
        book_text = "<TITLE:ワインバーグ帝国>\u3000この星は球体である。\n歴史は長い。"
        (data_dir / "CommonEvents.json").write_text(
            json.dumps(
                [
                    None,
                    {
                        "id": 1,
                        "name": "PopupAndBook",
                        "list": [
                            {
                                "code": 357,
                                "indent": 0,
                                "parameters": [
                                    "LL_InfoPopupWIndow",
                                    "showMessage",
                                    "メッセージ表示",
                                    {
                                        "messageText": "現在の売却レート: \\C[2]\\V[97]%\\C[0]",
                                        "seName": "心臓の鼓動",
                                    },
                                ],
                            },
                            {
                                "code": 357,
                                "indent": 0,
                                "parameters": [
                                    "BookReader",
                                    "showBook",
                                    "本の表示",
                                    {
                                        "textData": json.dumps(book_text, ensure_ascii=False),
                                    },
                                ],
                            },
                        ],
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # js/plugins.js with TA_AdventureNoteMZ, QuestSystem, SceneSoundTest
        sub_progress = json.dumps(
            {
                "SubEventProgressNote": json.dumps("森の奥で薬草を見つけた。\n村へ戻ろう。", ensure_ascii=False),
                "SwitchId": "10",
            },
            ensure_ascii=False,
        )
        sub_event = json.dumps(
            {
                "SubEventTitle": "薬草採取",
                "SubEventStartNote": json.dumps("村人から薬草を頼まれた。", ensure_ascii=False),
                "SubEventClearNote": json.dumps("無事に薬草を届けた。", ensure_ascii=False),
                "SubEventProgress": json.dumps([sub_progress], ensure_ascii=False),
            },
            ensure_ascii=False,
        )
        quest_data = json.dumps(
            {
                "Title": "植生調査",
                "Place": "東の草原",
                "DetailNote": json.dumps("珍しい草花を採取する。", ensure_ascii=False),
                "Requester": "植物学者",
            },
            ensure_ascii=False,
        )
        sound_audio = json.dumps(
            {
                "name": "宿敵との決戦",
                "audioFile": "Battle_01_決戦",
            },
            ensure_ascii=False,
        )
        sound_cat = json.dumps(
            {
                "name": "戦闘",
                "audioList": json.dumps([sound_audio], ensure_ascii=False),
            },
            ensure_ascii=False,
        )

        plugins_arr = [
            {
                "name": "TA_AdventureNoteMZ",
                "status": True,
                "description": "Adventure Note",
                "parameters": {
                    "AdvNoteMenuCommandName": "冒険メモ",
                    "SubEvents": json.dumps([sub_event], ensure_ascii=False),
                },
            },
            {
                "name": "QuestSystem",
                "status": True,
                "description": "Quest System",
                "parameters": {
                    "QuestDatas": json.dumps([quest_data], ensure_ascii=False),
                },
            },
            {
                "name": "SceneSoundTest",
                "status": True,
                "description": "Sound Test",
                "parameters": {
                    "commandName": "サウンドテスト",
                    "categoryList": json.dumps([sound_cat], ensure_ascii=False),
                },
            },
        ]
        (js_dir / "plugins.js").write_text(
            "// Generated by RPG Maker.\nvar $plugins =\n"
            + json.dumps(plugins_arr, ensure_ascii=False, indent=2)
            + ";\n",
            encoding="utf-8",
        )

    def test_note_tags_code357_and_deep_plugins_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            game_dir = tmp_path / "game"
            ws_dir = tmp_path / "ws"
            self._build_mock_mz_game(game_dir)

            adapter = create_default_registry().get("rpgmaker_mv_mz")
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}

            self.assertIn("db_Items", by_id)
            self.assertIn("db_States", by_id)
            self.assertIn("script_CommonEvents", by_id)
            self.assertIn("db_PluginsUI", by_id)

            # 1. Verify Items & States note tag extraction
            item_sources = [u.source for u in by_id["db_Items"].units]
            self.assertIn("\\C[2]服用すると即死する\\C[0]\n最初の死神ルセンは言う。", item_sources)
            state_sources = [u.source for u in by_id["db_States"].units]
            self.assertIn("戦闘を継続できない", state_sources)

            # 2. Verify Code 357 extraction (messageText & split BookReader title/body; seName excluded)
            ce_units = by_id["script_CommonEvents"].units
            ce_sources = [u.source for u in ce_units]
            self.assertIn("現在の売却レート: \\C[2]\\V[97]%\\C[0]", ce_sources)
            self.assertIn("ワインバーグ帝国", ce_sources)
            self.assertIn("\u3000この星は球体である。\n歴史は長い。", ce_sources)
            self.assertNotIn("心臓の鼓動", ce_sources)
            title_unit = next(u for u in ce_units if u.meta.get("op") == "cmd_357_note_title")
            body_unit = next(u for u in ce_units if u.meta.get("op") == "cmd_357_note_body")
            self.assertEqual(title_unit.source, "ワインバーグ帝国")
            self.assertEqual(title_unit.tokens, [])
            self.assertEqual(body_unit.tokens, [])

            # 3. Verify plugins.js extraction (TA_AdventureNoteMZ, QuestSystem, SceneSoundTest; audioFile excluded)
            pui_sources = [u.source for u in by_id["db_PluginsUI"].units]
            self.assertIn("冒険メモ", pui_sources)
            self.assertIn("薬草採取", pui_sources)
            self.assertIn("村人から薬草を頼まれた。", pui_sources)
            self.assertIn("無事に薬草を届けた。", pui_sources)
            self.assertIn("森の奥で薬草を見つけた。\n村へ戻ろう。", pui_sources)
            self.assertIn("植生調査", pui_sources)
            self.assertIn("東の草原", pui_sources)
            self.assertIn("珍しい草花を採取する。", pui_sources)
            self.assertIn("植物学者", pui_sources)
            self.assertIn("サウンドテスト", pui_sources)
            self.assertIn("戦闘", pui_sources)
            self.assertIn("宿敵との決戦", pui_sources)
            self.assertNotIn("Battle_01_決戦", pui_sources)

            # Translate all anchored files (include raw '>' in item & state note translations to test escaping to '＞')
            repl = {
                "アルミオシオンの医術師": "阿尔米奥西翁的医术师",
                "毒薬": "毒药",
                "危険な薬。": "危险的药。",
                "服用すると即死する": "服用后即死>注意",
                "最初の死神ルセンは言う。": "最初的死神卢森说道。",
                "戦闘不能": "无法战斗",
                "は倒れた！": "倒下了！",
                "戦闘を継続できない": "无法继续战斗>需复活",
                "現在の売却レート: ": "当前出售倍率: ",
                "ワインバーグ帝国": "温伯格帝国",
                "この星は球体である。": "这颗星球是球体。",
                "歴史は長い。": "历史悠久。",
                "冒険メモ": "冒险笔记",
                "薬草採取": "采集药草",
                "村人から薬草を頼まれた。": "受村民之托寻找药草。",
                "無事に薬草を届けた。": "顺利送达了药草。",
                "森の奥で薬草を見つけた。": "在森林深处找到了药草。",
                "村へ戻ろう。": "回村里去吧。",
                "植生調査": "植被调查",
                "東の草原": "东方草原",
                "珍しい草花を採取する。": "采集珍稀草木。",
                "植物学者": "植物学家",
                "サウンドテスト": "音乐鉴赏",
                "宿敵との決戦": "与宿敌的决战",
                "戦闘": "战斗",
            }
            for doc in docs:
                src_txt = ws.to_translate_path(doc).read_text(encoding="utf-8")
                tr_txt = src_txt
                for k, v in repl.items():
                    tr_txt = tr_txt.replace(k, v)
                dst_txt = ws.translated_path(doc)
                dst_txt.parent.mkdir(parents=True, exist_ok=True)
                dst_txt.write_text(tr_txt, encoding="utf-8")

            report, translated_docs = validate_workspace(ws)
            self.assertTrue(report.ok, f"Validation failed: {report.issues}")

            outputs = adapter.inject(ws, translated_docs)
            out_rels = {p.relative_to(ws.patch_output_dir).as_posix() for p in outputs}
            self.assertIn("data/Items.json", out_rels)
            self.assertIn("data/States.json", out_rels)
            self.assertIn("data/CommonEvents.json", out_rels)
            self.assertIn("js/plugins.js", out_rels)

            # Assert Items.json note tag updated, '>' escaped to '＞', other tags preserved
            items_out = json.loads((ws.patch_output_dir / "data" / "Items.json").read_text(encoding="utf-8"))
            item_note = items_out[1]["note"]
            self.assertIn("<CustomTag:keep_me>", item_note)
            self.assertIn("<weight:5>", item_note)
            self.assertIn("<拡張説明:\\C[2]服用后即死＞注意\\C[0]\n最初的死神卢森说道。>", item_note)

            # Assert States.json note tag updated, '>' escaped to '＞', other tags preserved
            states_out = json.loads((ws.patch_output_dir / "data" / "States.json").read_text(encoding="utf-8"))
            state_note = states_out[1]["note"]
            self.assertIn("<StateIcon:1>", state_note)
            self.assertIn("<KeepFlag>", state_note)
            self.assertIn("<説明:无法继续战斗＞需复活>", state_note)

            # Assert CommonEvents.json: messageText & BookReader textData (re-quoted JSON string) updated, seName untouched
            ce_out = json.loads((ws.patch_output_dir / "data" / "CommonEvents.json").read_text(encoding="utf-8"))
            cmds = ce_out[1]["list"]
            self.assertEqual(cmds[0]["parameters"][3]["messageText"], "当前出售倍率: \\C[2]\\V[97]%\\C[0]")
            self.assertEqual(cmds[0]["parameters"][3]["seName"], "心臓の鼓動")
            raw_book_param = cmds[1]["parameters"][3]["textData"]
            self.assertTrue(raw_book_param.startswith('"') and raw_book_param.endswith('"'))
            self.assertEqual(
                json.loads(raw_book_param),
                "<TITLE:温伯格帝国>\u3000这颗星球是球体。\n历史悠久。",
            )

            # Assert js/plugins.js: nested TA_AdventureNoteMZ, QuestSystem, SceneSoundTest updated, audioFile untouched
            pjs_out = (ws.patch_output_dir / "js" / "plugins.js").read_text(encoding="utf-8")
            start = pjs_out.index("[")
            end = pjs_out.rindex("]") + 1
            plugins_out = {p["name"]: p["parameters"] for p in json.loads(pjs_out[start:end])}

            ta_params = plugins_out["TA_AdventureNoteMZ"]
            self.assertEqual(ta_params["AdvNoteMenuCommandName"], "冒险笔记")
            ta_sub = json.loads(json.loads(ta_params["SubEvents"])[0])
            self.assertEqual(ta_sub["SubEventTitle"], "采集药草")
            self.assertEqual(json.loads(ta_sub["SubEventStartNote"]), "受村民之托寻找药草。")
            self.assertEqual(json.loads(ta_sub["SubEventClearNote"]), "顺利送达了药草。")
            ta_prog = json.loads(json.loads(ta_sub["SubEventProgress"])[0])
            self.assertEqual(json.loads(ta_prog["SubEventProgressNote"]), "在森林深处找到了药草。\n回村里去吧。")
            self.assertEqual(ta_prog["SwitchId"], "10")

            qs_params = plugins_out["QuestSystem"]
            qs_item = json.loads(json.loads(qs_params["QuestDatas"])[0])
            self.assertEqual(qs_item["Title"], "植被调查")
            self.assertEqual(qs_item["Place"], "东方草原")
            self.assertEqual(json.loads(qs_item["DetailNote"]), "采集珍稀草木。")
            self.assertEqual(qs_item["Requester"], "植物学家")

            st_params = plugins_out["SceneSoundTest"]
            self.assertEqual(st_params["commandName"], "音乐鉴赏")
            st_cat = json.loads(json.loads(st_params["categoryList"])[0])
            self.assertEqual(st_cat["name"], "战斗")
            st_audio = json.loads(json.loads(st_cat["audioList"])[0])
            self.assertEqual(st_audio["name"], "与宿敌的决战")
            self.assertEqual(st_audio["audioFile"], "Battle_01_決戦")

    def test_map_namepops_dedup_merge_and_mano_input_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            game_dir = tmp_path / "game"
            ws_dir = tmp_path / "ws"
            data_dir = game_dir / "data"
            js_dir = game_dir / "js"
            data_dir.mkdir(parents=True, exist_ok=True)
            js_dir.mkdir(parents=True, exist_ok=True)

            (data_dir / "System.json").write_text(
                json.dumps({"gameTitle": "テスト作品"}, ensure_ascii=False),
                encoding="utf-8",
            )

            # Map001: has BOTH dialogue AND <namePop:...> (including extra param -10, duplicate label, non-JP tag, other tags)
            (data_dir / "Map001.json").write_text(
                json.dumps(
                    {
                        "displayName": "始まりの町",
                        "events": [
                            None,
                            {
                                "id": 1,
                                "name": "EV001",
                                "note": "<KeepMe:1><namePop:宿屋,-10><OtherTag>",
                                "pages": [
                                    {
                                        "list": [
                                            {"code": 401, "indent": 0, "parameters": ["いらっしゃいませ！"]},
                                            {"code": 0, "indent": 0, "parameters": []},
                                        ]
                                    }
                                ],
                            },
                            {
                                "id": 2,
                                "name": "EV002",
                                "note": "<namePop:薬屋><namePop:Shop><namePop:宿屋>",
                                "pages": [{"list": [{"code": 0, "indent": 0, "parameters": []}]}],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Map002: ONLY <namePop:...> and ZERO dialogue/displayName (must still output on inject)
            (data_dir / "Map002.json").write_text(
                json.dumps(
                    {
                        "displayName": "",
                        "events": [
                            None,
                            {
                                "id": 1,
                                "name": "EV001",
                                "note": "<namePop:導き手,-20>",
                                "pages": [{"list": [{"code": 0, "indent": 0, "parameters": []}]}],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # js/plugins.js with Mano_InputConfig nested JSON
            ext_item = json.dumps(
                {
                    "name": json.dumps({"jp": "オートメッセージ", "en": "Auto"}, ensure_ascii=False),
                    "helpText": json.dumps({"jp": "自動文字送り", "en": ""}, ensure_ascii=False),
                },
                ensure_ascii=False,
            )
            plugins_arr = [
                {
                    "name": "Mano_InputConfig",
                    "status": True,
                    "description": "Input Config",
                    "parameters": {
                        "gamepadConfigCommandText": json.dumps({"en": "gamepad", "jp": "ゲームパッドコンフィグ"}, ensure_ascii=False),
                        "keyConfigCommandText": json.dumps({"en": "keyboard", "jp": "キーコンフィグ"}, ensure_ascii=False),
                        "saveCommand": json.dumps({"en": "save", "jp": "設定を保存"}, ensure_ascii=False),
                        "WASDCommand": json.dumps({"en": "WASD", "jp": "WASD"}, ensure_ascii=False),
                        "WASDhelp": json.dumps({"en": "wasd", "jp": "WASDのキーで移動"}, ensure_ascii=False),
                        "GamepadIsNotConnectedText": json.dumps(
                            {
                                "jp": json.dumps("ゲームパッドが接続されていません\n再試行してください", ensure_ascii=False),
                                "en": '"Not connected"',
                            },
                            ensure_ascii=False,
                        ),
                        "basicOk": json.dumps(
                            {
                                "mandatory": "true",
                                "name": json.dumps({"jp": "決定", "en": "OK"}, ensure_ascii=False),
                                "helpText": json.dumps({"jp": "", "en": ""}, ensure_ascii=False),
                            },
                            ensure_ascii=False,
                        ),
                        "basicEscape": json.dumps(
                            {
                                "mandatory": "true",
                                "name": json.dumps({"jp": "メニュー/キャンセル", "en": "menu/cancel"}, ensure_ascii=False),
                                "helpText": json.dumps({"jp": json.dumps("メニューを開く", ensure_ascii=False), "en": ""}, ensure_ascii=False),
                            },
                            ensure_ascii=False,
                        ),
                        "extendsMapper": json.dumps([ext_item], ensure_ascii=False),
                    },
                }
            ]
            (js_dir / "plugins.js").write_text(
                "// Generated by RPG Maker.\nvar $plugins =\n"
                + json.dumps(plugins_arr, ensure_ascii=False, indent=2)
                + ";\n",
                encoding="utf-8",
            )

            adapter = create_default_registry().get("rpgmaker_mv_mz")
            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}

            # 1. script_Map001 has ONLY displayName + 1 dialogue line (zero namePop leakage)
            self.assertIn("script_Map001", by_id)
            self.assertNotIn("script_Map002", by_id)
            self.assertEqual([u.source for u in by_id["script_Map001"].units], ["始まりの町", "いらっしゃいませ！"])

            # 2. db_MapNamePops deduplicates '宿屋' (2 targets), extracts '薬屋' & '導き手', skips English 'Shop'
            self.assertIn("db_MapNamePops", by_id)
            np_doc = by_id["db_MapNamePops"]
            self.assertEqual(np_doc.rel_txt_path, "database/MapNamePops.txt")
            self.assertEqual([u.source for u in np_doc.units], ["宿屋", "薬屋", "導き手"])
            inn_unit = np_doc.units[0]
            self.assertEqual(len(inn_unit.meta["targets"]), 2)

            # 3. db_PluginsUI extracts Mano_InputConfig jp fields (and skips empty / non-JP)
            self.assertIn("db_PluginsUI", by_id)
            pui_sources = [u.source for u in by_id["db_PluginsUI"].units]
            for expected in (
                "ゲームパッドコンフィグ",
                "キーコンフィグ",
                "設定を保存",
                "WASDのキーで移動",
                "ゲームパッドが接続されていません\n再試行してください",
                "決定",
                "メニュー/キャンセル",
                "メニューを開く",
                "オートメッセージ",
                "自動文字送り",
            ):
                self.assertIn(expected, pui_sources)
            self.assertNotIn("WASD", pui_sources)
            self.assertNotIn("OK", pui_sources)

            # Translate all docs and run validate + inject
            repl = {
                "テスト作品": "测试作品",
                "始まりの町": "起始之镇",
                "いらっしゃいませ！": "欢迎光临！",
                "宿屋": "旅馆,大床>测试",
                "薬屋": "药店",
                "導き手": "引路人",
                "ゲームパッドコンフィグ": "手柄设置",
                "キーコンフィグ": "按键设置",
                "設定を保存": "保存设置",
                "WASDのキーで移動": "使用WASD键移动",
                "ゲームパッドが接続されていません\n再試行してください": "未检测到手柄\n请重试",
                "決定": "确认",
                "メニュー/キャンセル": "菜单/取消",
                "メニューを開く": "打开菜单",
                "オートメッセージ": "自动播放",
                "自動文字送り": "自动推进对话文本",
            }
            for doc in docs:
                src_txt = ws.to_translate_path(doc).read_text(encoding="utf-8")
                out_txt = src_txt
                for k, v in repl.items():
                    out_txt = out_txt.replace(k, v)
                dst = ws.translated_path(doc)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(out_txt, encoding="utf-8")

            report, parsed_docs = validate_workspace(ws)
            self.assertTrue(report.ok, report.issues)
            adapter.inject(ws, parsed_docs)

            # Assert Map001 merged BOTH dialogue AND namePop edits without overwriting
            map1_out = json.loads((ws.patch_output_dir / "data" / "Map001.json").read_text(encoding="utf-8"))
            self.assertEqual(map1_out["displayName"], "起始之镇")
            self.assertEqual(map1_out["events"][1]["pages"][0]["list"][0]["parameters"][0], "欢迎光临！")
            self.assertEqual(map1_out["events"][1]["note"], "<KeepMe:1><namePop:旅馆，大床＞测试,-10><OtherTag>")
            self.assertEqual(map1_out["events"][2]["note"], "<namePop:药店><namePop:Shop><namePop:旅馆，大床＞测试>")

            # Assert Map002 (namePop-only map) was also written cleanly
            map2_out = json.loads((ws.patch_output_dir / "data" / "Map002.json").read_text(encoding="utf-8"))
            self.assertEqual(map2_out["events"][1]["note"], "<namePop:引路人,-20>")

            # Assert plugins.js Mano_InputConfig nested JSON valid and translated
            pjs_out = (ws.patch_output_dir / "js" / "plugins.js").read_text(encoding="utf-8")
            plugins_out = {p["name"]: p["parameters"] for p in json.loads(pjs_out[pjs_out.index("[") : pjs_out.rindex("]") + 1])}
            mi = plugins_out["Mano_InputConfig"]
            self.assertEqual(json.loads(mi["gamepadConfigCommandText"])["jp"], "手柄设置")
            self.assertEqual(json.loads(mi["gamepadConfigCommandText"])["en"], "gamepad")
            self.assertEqual(json.loads(mi["keyConfigCommandText"])["jp"], "按键设置")
            self.assertEqual(json.loads(mi["saveCommand"])["jp"], "保存设置")
            self.assertEqual(json.loads(mi["WASDhelp"])["jp"], "使用WASD键移动")
            gp_note = json.loads(mi["GamepadIsNotConnectedText"])["jp"]
            self.assertTrue(gp_note.startswith('"') and gp_note.endswith('"'))
            self.assertEqual(json.loads(gp_note), "未检测到手柄\n请重试")
            self.assertEqual(json.loads(json.loads(mi["basicOk"])["name"])["jp"], "确认")
            esc_obj = json.loads(mi["basicEscape"])
            self.assertEqual(json.loads(esc_obj["name"])["jp"], "菜单/取消")
            self.assertEqual(json.loads(json.loads(esc_obj["helpText"])["jp"]), "打开菜单")
            ext_out = json.loads(json.loads(mi["extendsMapper"])[0])
            self.assertEqual(json.loads(ext_out["name"])["jp"], "自动播放")
            self.assertEqual(json.loads(ext_out["helpText"])["jp"], "自动推进对话文本")


if __name__ == "__main__":
    unittest.main()
