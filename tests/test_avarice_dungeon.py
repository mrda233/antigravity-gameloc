"""Unit tests for the standalone Avarice Dungeon adapter."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from adapters.registry import create_default_registry
from core.workspace import GameWorkspace


def _write_x(path: Path, lines: list[str], crlf: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    nl = "\r\n" if crlf else "\n"
    path.write_bytes((nl.join(lines) + nl).encode("utf-8-sig"))


def _build_mock_avarice_game(root: Path) -> None:
    (root / "www" / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (root / "www" / "js" / "plugins" / "rr_cs.js").write_text("// mock rr_cs\n", encoding="utf-8")
    (root / "www" / "data").mkdir(parents=True, exist_ok=True)
    (root / "www" / "fonts").mkdir(parents=True, exist_ok=True)

    data_dir = root / "data"
    _write_x(
        data_dir / "c01.x",
        [
            "No,武器種,Rare,Cost,倍率,定数,T開始,T終了,Name,Txt,Txt2,Txt3,Txt4,特殊",
            r"1001,1,1,1,100,0,0,0,斬撃,\c[10]\V[161]\c[15]ダメージを与える,0,0,0,0",
        ],
    )
    # English duplicate file must be ignored
    _write_x(
        data_dir / "c01_e.x",
        [
            "No,武器種,Rare,Cost,倍率,定数,T開始,T終了,Name,Txt,Txt2,Txt3,Txt4,特殊",
            "1001,1,1,1,100,0,0,0,Slash,Deal damage,0,0,0,0",
        ],
    )
    _write_x(
        data_dir / "set_card.x",
        [
            "Tgt,説明,説明",
            "h,[発揮],手札に存在する限り効果を発揮する",
        ],
    )
    _write_x(
        data_dir / "set_card_en.x",
        [
            "Tgt,説明,説明",
            "h,[Active],Active while in hand",
        ],
    )
    _write_x(
        data_dir / "evck.x",
        [
            "No,備考",
            "1,内部チェック用コメント",
        ],
    )
    _write_x(
        data_dir / "sentaku.x",
        [
            "No,備考(使わない),A,B,C,D,E,F,説明jp,選択肢1,2,3,4,v,t,c,var,g,説明en,E1,E2,E3,E4",
            "1,内部备注コメント,140,25,25,20,2,0,射精値上昇,抵抗する,受け入れる,0,0,1,180,0,0,1,Inc,resist,accept,0,0",
        ],
    )
    _write_x(
        data_dir / "ser.x",
        [
            "tag,備考,face,SorD,セリフ,セリフEN,,,,",
            "■■■■■■,■■■■■,■■,■■■,■■■■■■■■,■■■■■,,,,",
            "c001a01,0,0,d,よろしくね！,Nice to meet you!,,,,",
        ],
    )
    _write_x(
        data_dir / "yuu.x",
        [
            "No,条件,com,hen1,hen2,hen2_en,",
            "1,△△△△△,△△△△,△△,△△△△,△△△△,",
            "2,0,c1st1,0,内部メモ,memo,",
            "3,0,s,d,戦おう！,Let's fight!,",
        ],
    )
    _write_x(
        data_dir / "ev_000.x",
        [
            "No,条件,com,hen1,hen2,hen2_en,,",
            "1,0,ev_wait,0,待機コメント,wait,,",
            "2,0,ev_set,title,【道端の草】,[Roadside grass],,",
            "3,0,ev_set,sel1,調べる,Check,,",
        ],
    )
    _write_x(
        data_dir / "o000.x",
        [
            "No,条件,com,hen1,hen2,hen2_en",
            "1,0,start,0,開始メモ,start",
            "2,0,s,d,負けてしまった……,Lost...",
        ],
    )

    (root / "www" / "data" / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "強欲ダンジョン",
                "terms": {
                    "basic": ["レベル"],
                    "commands": ["戦う"],
                    "params": ["攻撃力"],
                    "messages": {"victory": "勝利した！"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "www" / "data" / "CommonEvents.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "UI",
                    "list": [
                        {"code": 356, "indent": 0, "parameters": ["D_TEXT 階層選択 24"]},
                        {"code": 102, "indent": 0, "parameters": [["はい", "いいえ"], 1]},
                    ],
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "www" / "fonts" / "gamefont.css").write_text(
        '@font-face {\n    font-family: GameFont;\n    src: url("mplus-1m-regular.ttf");\n}\n',
        encoding="utf-8",
    )


class TestAvariceDungeon(unittest.TestCase):
    def test_detect_positive_and_negative(self) -> None:
        reg = create_default_registry()
        adapter = reg.get("avarice_dungeon")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # Negative: normal RPG Maker MV directory must not match avarice_dungeon
            plain_mv = tmp_path / "plain_mv"
            (plain_mv / "www" / "data").mkdir(parents=True)
            (plain_mv / "www" / "data" / "System.json").write_text('{"gameTitle":"MV"}', encoding="utf-8")
            self.assertIsNone(adapter.detect(plain_mv))

            # Positive: full fingerprint matches with confidence 0.98
            game_dir = tmp_path / "avarice"
            _build_mock_avarice_game(game_dir)
            det = adapter.detect(game_dir)
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det.adapter_name, "avarice_dungeon")
            self.assertAlmostEqual(det.confidence, 0.98)
            self.assertEqual(det.encoding, "utf-8-sig")

            best = reg.detect_best(game_dir)
            self.assertIsNotNone(best)
            assert best is not None
            self.assertEqual(best[0].name, "avarice_dungeon")

    def test_extract_filters_and_inject_guards(self) -> None:
        adapter = create_default_registry().get("avarice_dungeon")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            game_dir = tmp_path / "game"
            ws_dir = tmp_path / "ws"
            _build_mock_avarice_game(game_dir)

            ws = GameWorkspace(ws_dir)
            docs = adapter.extract(game_dir, ws)
            by_id = {d.doc_id: d for d in docs}
            all_sources = [u.source for d in docs for u in d.units]

            # Dev comments, English duplicates, and separators must NOT be extracted
            for forbidden in (
                "内部チェック用コメント",
                "内部备注コメント",
                "内部メモ",
                "待機コメント",
                "開始メモ",
                "Slash",
                "Active while in hand",
            ):
                self.assertNotIn(forbidden, all_sources)

            # Expected JP entries must be extracted
            self.assertIn("斬撃", [u.source for u in by_id["db_cards"].units])
            self.assertIn("[発揮]", [u.source for u in by_id["db_keywords"].units])
            self.assertIn("射精値上昇", [u.source for u in by_id["db_system_x"].units])
            self.assertIn("【道端の草】", [u.source for u in by_id["sc_ev_000"].units])
            self.assertIn("調べる", [u.source for u in by_id["sc_ev_000"].units])
            self.assertIn("戦おう！", [u.source for u in by_id["sc_yuu"].units])
            self.assertIn("階層選択", [u.source for u in by_id["db_mv_ui"].units])

            # Build simulated translations containing half-width commas, newlines, and spaces
            translated_docs: dict[str, dict[str, str]] = {}
            for doc in docs:
                uid_map: dict[str, str] = {}
                for u in doc.units:
                    if u.source == "斬撃":
                        uid_map[u.uid] = "斩击,强力\n一击"
                    elif u.source == "階層選択":
                        uid_map[u.uid] = "楼层 选择"
                    else:
                        uid_map[u.uid] = f"译_{u.source}"
                translated_docs[doc.doc_id] = uid_map

            outputs = adapter.inject(ws, translated_docs)
            out_rels = {p.relative_to(ws.patch_output_dir).as_posix() for p in outputs}
            self.assertIn("data/c01.x", out_rels)
            self.assertIn("www/data/CommonEvents.json", out_rels)
            self.assertIn("www/fonts/gamefont.css", out_rels)

            # Verify .x comma sanitization, newline stripping, BOM, CRLF, and column count
            c01_raw = (ws.patch_output_dir / "data" / "c01.x").read_bytes()
            self.assertTrue(c01_raw.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", c01_raw)
            c01_lines = c01_raw.decode("utf-8-sig").splitlines()
            self.assertEqual(len(c01_lines[0].split(",")), 14)
            self.assertEqual(len(c01_lines[1].split(",")), 14)
            self.assertEqual(c01_lines[1].split(",")[8], "斩击，强力 一击")

            # Verify D_TEXT half-width space -> \u3000 and trailing font size preserved
            ce_out = json.loads((ws.patch_output_dir / "www" / "data" / "CommonEvents.json").read_text(encoding="utf-8"))
            self.assertEqual(ce_out[1]["list"][0]["parameters"][0], "D_TEXT 楼层\u3000选择 24")

            # Verify gamefont.css idempotent injection
            css_once = (ws.patch_output_dir / "www" / "fonts" / "gamefont.css").read_text(encoding="utf-8")
            self.assertEqual(css_once.count("/* GameLoc Chinese Font Patch Start */"), 1)
            self.assertIn('local("Microsoft YaHei")', css_once)
            self.assertIn("unicode-range: U+4E00-9FFF, U+3000-303F, U+FF00-FFEF;", css_once)
            # Re-injecting must remain idempotent
            adapter.inject(ws, translated_docs)
            css_twice = (ws.patch_output_dir / "www" / "fonts" / "gamefont.css").read_text(encoding="utf-8")
            self.assertEqual(css_twice.count("/* GameLoc Chinese Font Patch Start */"), 1)


if __name__ == "__main__":
    unittest.main()
