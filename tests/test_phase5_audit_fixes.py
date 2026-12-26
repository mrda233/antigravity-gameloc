r"""
Automated tests for P0 + P1 engineering audit fixes:
  1. Plan A glossary normalization (`LvXX `, `✖`, truncated unclosed brackets), Stage 1 > Stage 0
     authority protection, and low-value work term filtering (slash shorthand, numeric amounts, generic identical CJK)
  2. Prompt cleanup: stripping repeated Plan A placeholders + empty headings, separating
     Database vs Script System Prompts (no Galgame H-scene/NPC noise in DB), and RPG VX Ace
     half-open quote + 24-char line width rules
  3. CommonEvents event-boundary atomic chunking (never bisects/mixes unrelated CommonEvents)
     + isolated per-event story_state & zero cross-event seam
  4. Stage 4 proofread write-back safety guard preserving inline `\>【角色名】\n` headers when speaker=None
  5. Stage 0 built-in encyclopedia/archive event priority + core Actors coverage weighting
  6. Stage 2 Pilot candidate selector uniqueness threshold (>= 0.85) + event boundary trimming
  7. Tiny-map semantic region bucketing + glossary-overflow early epoch sealing
  8. API usage & `cached_tokens` extraction and per-lane checkpoint cache_stats aggregation
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.glossary import (
    canonical_term_key,
    export_workspace_glossary,
    is_low_value_work_term,
    load_workspace_glossary,
    reconcile_work_glossary_with_db,
    split_and_apply_plan_a_glossary,
    strip_engine_prefix,
)
from core.models import DocumentIR, MarkerEntry, ProjectManifest, TextUnit
from core.workspace import GameWorkspace


def _init_test_ws(ws: GameWorkspace, project_name: str, game_dir: Path, docs: List[DocumentIR]) -> None:
    for d in docs:
        ws.save_document_map(d)
    ws.save_manifest(
        ProjectManifest(
            project_name=project_name,
            game_dir=str(game_dir),
            adapter_name="rpgmaker_rgss3",
            engine_family="rpg",
            encoding="utf-8",
            state="extracted",
            documents=[
                {"doc_id": d.doc_id, "doc_kind": d.doc_kind, "rel_txt_path": d.rel_txt_path}
                for d in docs
            ],
        )
    )
from pipeline.api_client import (
    extract_usage_from_response,
    record_last_call_usage,
)
from pipeline.flywheel import (
    ChunkTask,
    FlywheelCheckpoint,
    FlywheelExecutor,
    build_epoch_batches,
    build_layer0_prefix_messages,
    make_chunk_key,
)
from core.term_graph import (
    _term_root_key,
    match_terms_with_chain,
)
from pipeline.runner import (
    _GUIDE_DB_PRIORITY,
    _chunk_units_event_aware,
    _effective_dialogue_body,
    _infer_map_region_bucket,
    _rank_protagonists_by_script_frequency,
    _sample_encyclopedia_quota,
    _sample_scripts_quota,
    _score_dialogue_unit,
    _select_pilot_candidates,
    build_work_style_guide_prompts,
    load_pilot_exemplar,
    reset_workspace_translation,
    run_proofread,
    save_pilot_exemplar,
    save_pipeline_state,
)
from pipeline.store import (
    build_database_style_guide,
    clean_style_guide_for_prompt,
)


def _extract_anchor_block(user_content: str) -> str:
    marker = "【待翻译锚点文本】\n"
    idx = user_content.rfind(marker)
    return user_content[idx + len(marker) :] if idx >= 0 else user_content


class TestPhase5AuditFixes(unittest.TestCase):
    def test_01_plan_a_normalization_stage1_authority_and_noise_filter(self) -> None:
        self.assertEqual(strip_engine_prefix("Lv25 コカトリス"), "コカトリス")
        self.assertEqual(strip_engine_prefix("✖ジュリア"), "ジュリア")
        self.assertEqual(canonical_term_key("？？？（記憶喪失"), canonical_term_key("？？？（記憶喪失）"))
        self.assertEqual(canonical_term_key("聖騎士（剥奪"), canonical_term_key("聖騎士（剥奪）"))

        self.assertTrue(is_low_value_work_term("ヘアバンド（赤/青/黄/黒）", "发带（红/蓝/黄/黑）"))
        self.assertTrue(is_low_value_work_term("M変態度20/40/60", "M变态度20/40/60", "成人向系统词"))
        self.assertTrue(is_low_value_work_term("100万ゴールド", "100万金币", "货币单位"))
        self.assertTrue(is_low_value_work_term("邪神", "邪神", ""))
        self.assertTrue(is_low_value_work_term("帝都", "帝都", "通用词"))
        self.assertFalse(is_low_value_work_term("冒険者ギルド", "冒险者公会", ""))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            enemies_doc = DocumentIR(
                doc_id="db_Enemies",
                doc_kind="database",
                rel_txt_path="database/Enemies.txt",
                source_file="Data/Enemies.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="Lv4 ゾンビ", field_name="name", context="Enemies#0001"),
                    TextUnit(uid="0002", source="Lv25 コカトリス", field_name="name", context="Enemies#0002"),
                ],
            )
            classes_doc = DocumentIR(
                doc_id="db_Classes",
                doc_kind="database",
                rel_txt_path="database/Classes.txt",
                source_file="Data/Classes.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="？？？（記憶喪失", field_name="name", context="Classes#0001"),
                ],
            )
            _init_test_ws(ws, "TestNorm", root / "game", [enemies_doc, classes_doc])

            # Simulate Stage 1 authoritative translations in db_core_translated.json
            (ws.extracted_dir / "db_core_translated.json").write_text(
                json.dumps(
                    {
                        "db_Enemies": {"0001": "Lv4 丧尸", "0002": "Lv25 鸡蛇"},
                        "db_Classes": {"0001": "？？？（记忆丧失"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Export must automatically derive normalized bare entries (`ゾンビ => 丧尸`, `コカトリス => 鸡蛇`)
            export_workspace_glossary(ws)
            ws_map = {e["source"]: e["target"] for e in load_workspace_glossary(ws)}
            self.assertEqual(ws_map.get("ゾンビ"), "丧尸")
            self.assertEqual(ws_map.get("コカトリス"), "鸡蛇")

            # Plan A split with conflicting Stage 0 drafts MUST NOT overwrite Stage 1 or leak into guide_entries!
            stage0_drafts = [
                {"src": "ゾンビ", "dst": "僵尸", "info": ""},
                {"src": "コカトリス", "dst": "鸡蛇兽", "info": ""},
                {"src": "？？？（記憶喪失）", "dst": "？？？（失忆）", "info": ""},
                {"src": "ヘアバンド（赤/青/黄/黒）", "dst": "发带（红/蓝/黄/黑）", "info": ""},
                {"src": "100万ゴールド", "dst": "100万金币", "info": "货币单位"},
                {"src": "邪神", "dst": "邪神", "info": ""},
                {"src": "冒険者ギルド", "dst": "冒险者公会", "info": "故事组织"},
            ]
            split = split_and_apply_plan_a_glossary(ws, stage0_drafts)
            self.assertEqual(split["db_updated"], 0)
            self.assertEqual(split["db_kept_existing"], 3)
            self.assertEqual(split["filtered_out"], 3)
            self.assertEqual([x["src"] for x in split["guide_entries"]], ["冒険者ギルド"])

            # Stage 1 values remain untouched
            ws_map_after = {e["source"]: e["target"] for e in load_workspace_glossary(ws)}
            self.assertEqual(ws_map_after["ゾンビ"], "丧尸")
            self.assertEqual(ws_map_after["コカトリス"], "鸡蛇")
            self.assertEqual(ws_map_after["？？？（記憶喪失"], "？？？（记忆丧失")

            # Reconcile helper also cleans legacy work glossaries cleanly
            rec = reconcile_work_glossary_with_db(ws, stage0_drafts)
            self.assertEqual([x["src"] for x in rec["kept"]], ["冒険者ギルド"])
            self.assertEqual(len(rec["dropped_db_overlap"]), 3)
            self.assertEqual(len(rec["dropped_low_value"]), 3)

    def test_02_prompt_cleanup_and_db_vs_script_separation(self) -> None:
        composed = """## [全局规范] Galgame / ADV 通用文学本地化规范
舔舐拟声词 ぺろ 严禁译为舔，亲密描写区分乳房与欧派。

---

## [作品规范] Fall_in_Labyrinth
## 一、作品背景与基调
本作是迷宫探索奇幻 RPG，舞台位于维利亚普尔。

---

## 二、主要角色性格与口吻把控
### トルテ
自称私，语尾带わ。

---

## 三、核心称谓矩阵

> （已自动解析 22 条专名并按方案 A 分流至词库/数据库词表，批翻时以动态注入术语表为最高权威。）

---

## 四、高频专名与译名一致性约束

### 人名

> （已自动解析 27 条专名并按方案 A 分流至词库/数据库词表，批翻时以动态注入术语表为最高权威。）

### 敌人

> （已自动解析 16 条专名并按方案 A 分流至词库/数据库词表，批翻时以动态注入术语表为最高权威。）
"""
        cleaned_script = clean_style_guide_for_prompt(composed)
        self.assertNotIn("已自动解析 22 条", cleaned_script)
        self.assertNotIn("## 三、核心称谓矩阵", cleaned_script)
        self.assertNotIn("## 四、高频专名与译名一致性约束", cleaned_script)
        self.assertNotIn("### 人名", cleaned_script)
        self.assertIn("作品专名与数据库词条已收口至动态术语表", cleaned_script)
        self.assertIn("主要角色性格与口吻把控", cleaned_script)

        # Database Layer 0 must strip Galgame H-scene global rules & NPC speech quirks
        db_guide = build_database_style_guide(composed)
        self.assertNotIn("舔舐拟声词", db_guide)
        self.assertNotIn("主要角色性格与口吻把控", db_guide)
        self.assertIn("本作是迷宫探索奇幻 RPG", db_guide)

        db_msgs = build_layer0_prefix_messages(
            doc_kind="database", target_lang="简体中文", token_profile="rpg", style_guide_text=composed, has_glossary=True
        )
        self.assertIn("RPG 数据库/UI 铁律", db_msgs[0]["content"])
        self.assertNotIn("舔舐拟声词", db_msgs[0]["content"])

        sc_msgs = build_layer0_prefix_messages(
            doc_kind="script", target_lang="简体中文", token_profile="rpg", style_guide_text=composed, has_glossary=True
        )
        self.assertIn("RPG 对话框排版铁律", sc_msgs[0]["content"])
        self.assertIn("严禁擅自补全闭合引号", sc_msgs[0]["content"])
        self.assertIn("24 个全角字符", sc_msgs[0]["content"])

    def test_03_common_events_boundary_chunking_and_isolated_story_state(self) -> None:
        doc = DocumentIR(
            doc_id="script_CommonEvents",
            doc_kind="script",
            rel_txt_path="scripts/CommonEvents.txt",
            source_file="Data/CommonEvents.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            markers=[
                MarkerEntry(before_uid="0001", text="---------- 【公共事件 #0010: 海盗委托】 ----------"),
                MarkerEntry(before_uid="0004", text="---------- 【公共事件 #0011: 村祭任务】 ----------"),
            ],
            units=[
                TextUnit(uid="0001", source="\\>【メルシン】\n「海賊船の調査をお願いします。"),
                TextUnit(uid="0002", source="\\>【トルテ】\n「任せて！" + "あ" * 40),
                TextUnit(uid="0003", source="\\>【ファノ】\n「わかりました。" + "い" * 40),
                TextUnit(uid="0004", source="\\>【村長】\n「村祭りの補助を頼むぞ。" + "う" * 40),
                TextUnit(uid="0005", source="\\>【トルテ】\n「お祭りね、楽しそう！" + "え" * 40),
            ],
        )

        # With max_chars=200, CE#0010 (3 units, ~205 chars) splits into 2 chunks and CE#0011 starts its own chunk (NEVER mixed!)
        ev_chunks = _chunk_units_event_aware(doc, max_chars=200)
        self.assertEqual(len(ev_chunks), 3)
        self.assertEqual(ev_chunks[0][1], "CE#0010")
        self.assertEqual(ev_chunks[1][1], "CE#0010")
        self.assertEqual(ev_chunks[2][1], "CE#0011")
        self.assertEqual([u.uid for u in ev_chunks[2][0]], ["0004", "0005"])

        # Verify Flywheel isolates story_state & predecessor seam across CE#0010 -> CE#0011
        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)
            tasks = [
                ChunkTask(
                    chunk_key=make_chunk_key(doc.doc_id, idx),
                    doc=doc,
                    chunk_index=idx,
                    chunk_total=len(ev_chunks),
                    units=cu,
                    char_count=sum(len(u.source) for u in cu),
                    target_encoding="utf-8",
                    is_tiny_doc=False,
                    event_group=eg,
                )
                for idx, (cu, eg) in enumerate(ev_chunks, start=1)
            ]
            ce11_calls: List[str] = []

            def chat_fn(messages: List[Dict[str, str]]) -> str:
                last_u = messages[-1]["content"]
                if "不超过 200 字" in last_u:
                    return "海盗委托摘要：出发调查海盗船。"
                if "[#0004]" in last_u:
                    ce11_calls.append(last_u)
                return _extract_anchor_block(last_u)

            ex = FlywheelExecutor(
                ws,
                primary_chat_fn=chat_fn,
                concurrency=1,
                epoch_max_chunks=1,
                enable_story_summary=True,
                allow_tiny_shared=False,
            )
            res = ex.run(tasks)
            self.assertEqual(res.completed_chunks, 3)
            self.assertEqual(len(ce11_calls), 1)
            # CE#0011 MUST NOT receive CE#0010's story_state or predecessor seam!
            self.assertNotIn("海盗委托摘要", ce11_calls[0])
            self.assertNotIn("前文衔接参考", ce11_calls[0])

    def test_04_stage4_proofread_preserves_inline_rpg_speaker_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            doc = DocumentIR(
                doc_id="script_Map005",
                doc_kind="script",
                rel_txt_path="scripts/Map005.txt",
                source_file="Data/Map005.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="\\>【トルテ】\n「この魔法陣……なにかしら。", speaker=None),
                ],
            )
            _init_test_ws(ws, "TestProofread", root / "game", [doc])
            t_path = ws.translated_path(doc)
            t_path.parent.mkdir(parents=True, exist_ok=True)
            t_path.write_text("[#0001] \\>【托尔特】\n「这个魔法阵……是什么来着。\n", encoding="utf-8")

            # Simulate Lead accidentally stripping `\>【托尔特】\n` in final_text
            def main_fn(_s: str, _u: str) -> str:
                return json.dumps([{"uid": "0001", "issue": "口吻微调", "suggested": "「这个魔法阵……是怎么回事呢。"}], ensure_ascii=False)

            def lead_fn(_s: str, _u: str) -> str:
                return json.dumps([{"uid": "0001", "decision": "revise", "final_text": "「这个魔法阵……究竟是什么呢。", "reason": "更自然"}], ensure_ascii=False)

            rep = run_proofread(ws, main_translator_fn=main_fn, lead_translator_fn=lead_fn)
            self.assertEqual(rep["total_applied"], 1)
            written = t_path.read_text(encoding="utf-8")
            # Auto-preserved `\>【托尔特】\n` header!
            self.assertIn("\\>【托尔特】\n「这个魔法阵……究竟是什么呢。", written)

    def test_05_stage0_encyclopedia_priority_and_stage2_pilot_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            actors = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="トルテ", field_name="name", context="Actors#0001"),
                    TextUnit(uid="0002", source="ファノ", field_name="name", context="Actors#0002"),
                    TextUnit(uid="0003", source="オウラ", field_name="name", context="Actors#0003"),
                ],
            )
            ce = DocumentIR(
                doc_id="script_CommonEvents",
                doc_kind="script",
                rel_txt_path="scripts/CommonEvents.txt",
                source_file="Data/CommonEvents.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                markers=[
                    MarkerEntry(before_uid="0001", text="---------- 【公共事件 #0232: 【アーカイブス】】 ----------"),
                ],
                units=[
                    TextUnit(uid="0001", source="パルファドール：世界を滅ぼさんとする邪神。"),
                    TextUnit(uid="0002", source="オウラ：聖剣オウドラゴンに宿る身長62cmの剣霊少女。"),
                ],
            )
            # Map001: repetitive 3x identical warning (unique_ratio = 2/6 = 0.33 < 0.85 -> MUST be rejected!)
            map_rep = DocumentIR(
                doc_id="script_Map001",
                doc_kind="script",
                rel_txt_path="scripts/Map001.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="\\>【ガリオ】\n「そっちじゃねえよ！"),
                    TextUnit(uid="0002", source="\\>【ガリオ】\n「そっちじゃねえよ！"),
                    TextUnit(uid="0003", source="\\>【ガリオ】\n「そっちじゃねえよ！"),
                    TextUnit(uid="0004", source="\\>【ガリオ】\n「そっちじゃねえよ！"),
                    TextUnit(uid="0005", source="\\>【トルテ】\n「なにこれ。"),
                    TextUnit(uid="0006", source="\\>【ファノ】\n「そうですか。"),
                ],
            )
            # Map002: clean non-repetitive main-cast interaction
            map_good = DocumentIR(
                doc_id="script_Map002",
                doc_kind="script",
                rel_txt_path="scripts/Map002.txt",
                source_file="Data/Map002.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="\\>【トルテ】\n「この迷宮の奥には何が待っているのかしらね。"),
                    TextUnit(uid="0002", source="\\>【ファノ】\n「とても強い魔力を感じます……気をつけて進みましょう。"),
                    TextUnit(uid="0003", source="\\>【オウラ】\n「ふむ、どうやら奥に強敵が待ち構えておるようじゃな。"),
                    TextUnit(uid="0004", source="\\>【トルテ】\n「大丈夫よ、私たちならきっと乗り越えられるわ！"),
                ],
            )
            _init_test_ws(ws, "TestArchive", root / "game", [actors, ce, map_rep, map_good])

            sys_p, user_p, stats = build_work_style_guide_prompts(ws)
            self.assertGreater(stats["encyclopedia_chars"], 0)
            self.assertIn("内置人物图鉴/档案抽样", user_p)
            self.assertIn("パルファドール：世界を滅ぼさんとする邪神", user_p)
            self.assertIn("禁止输出全量数据库词表", sys_p)

            cands = _select_pilot_candidates([map_rep, map_good], core_actor_names=["トルテ", "ファノ", "オウラ"])
            self.assertEqual(len(cands), 1)  # map_rep rejected by unique_ratio < 0.85
            self.assertEqual(cands[0][0].doc_id, "script_Map002")

    def test_06_tiny_map_semantic_bucketing_glossary_cap_and_cache_stats(self) -> None:
        map_names = {
            "script_Map001": "ラビリントス地下１階",
            "script_Map002": "宿屋部屋１",
            "script_Map003": "ラビリントス地下２階B",
            "script_Map004": "宿屋部屋２",
        }
        docs = [
            DocumentIR(
                doc_id=did,
                doc_kind="script",
                rel_txt_path=f"scripts/{did}.txt",
                source_file=f"Data/{did}.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source=f"「{name}の会話テスト：用語A{i}と用語B{i}」")],
            )
            for i, (did, name) in enumerate(map_names.items(), start=1)
        ]
        tasks = [
            ChunkTask(
                chunk_key=make_chunk_key(d.doc_id, 1),
                doc=d,
                chunk_index=1,
                chunk_total=1,
                units=d.units,
                char_count=30,
                target_encoding="utf-8",
                is_tiny_doc=True,
                map_region=_infer_map_region_bucket(d, map_names),
            )
            for d in docs
        ]

        # Regions must cluster: ラビリントス maps together, 宿屋 maps together
        batches = build_epoch_batches(tasks, concurrency=1, allow_tiny_shared=True)
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0].map_region, "ラビリントス")
        self.assertEqual([c.doc.doc_id for c in batches[0].chunks], ["script_Map001", "script_Map003"])
        self.assertEqual(batches[1].map_region, "宿屋")
        self.assertEqual([c.doc.doc_id for c in batches[1].chunks], ["script_Map002", "script_Map004"])

        # Glossary overflow guardrail: max_direct_terms=2 splits ラビリントス (2 terms + 2 terms > 2) into 2 batches
        gl_pairs = [(f"用語A{i}", f"术语A{i}") for i in range(1, 5)] + [(f"用語B{i}", f"术语B{i}") for i in range(1, 5)]
        split_batches = build_epoch_batches(
            tasks[:3:2], concurrency=1, allow_tiny_shared=True, glossary_pairs=gl_pairs, max_direct_terms=2
        )
        self.assertEqual(len(split_batches), 2)

        # Usage & cached_tokens extraction across OpenAI & DeepSeek formats + checkpoint aggregation
        u_openai = extract_usage_from_response(
            {"usage": {"prompt_tokens": 1000, "completion_tokens": 200, "prompt_tokens_details": {"cached_tokens": 800}}}
        )
        self.assertEqual(u_openai["cached_tokens"], 800)
        u_ds = extract_usage_from_response(
            {"usage": {"prompt_tokens": 1000, "completion_tokens": 150, "prompt_cache_hit_tokens": 750}}
        )
        self.assertEqual(u_ds["cached_tokens"], 750)

        with tempfile.TemporaryDirectory() as tmp:
            ws = GameWorkspace(Path(tmp) / "ws")
            ws.extracted_dir.mkdir(parents=True, exist_ok=True)

            def mock_chat(messages: List[Dict[str, str]]) -> str:
                record_last_call_usage({"prompt_tokens": 1000, "cached_tokens": 800, "completion_tokens": 100, "total_tokens": 1100})
                return _extract_anchor_block(messages[-1]["content"])

            ex = FlywheelExecutor(ws, primary_chat_fn=mock_chat, concurrency=1, enable_story_summary=False)
            res = ex.run(tasks[:2])
            self.assertEqual(res.completed_chunks, 2)
            self.assertEqual(res.usage_stats.get("prompt_tokens"), 2000)
            self.assertEqual(res.usage_stats.get("cached_tokens"), 1600)
            self.assertAlmostEqual(res.usage_stats.get("hit_rate"), 0.8, places=3)

    def test_07_stage1_topology_priority_order(self) -> None:
        self.assertLess(_GUIDE_DB_PRIORITY["actors"], _GUIDE_DB_PRIORITY["skills"])
        self.assertLess(_GUIDE_DB_PRIORITY["mapinfos"], _GUIDE_DB_PRIORITY["skills"])
        self.assertLess(_GUIDE_DB_PRIORITY["skills"], _GUIDE_DB_PRIORITY["states"])
        self.assertLess(_GUIDE_DB_PRIORITY["states"], _GUIDE_DB_PRIORITY["enemies"])
        self.assertLess(_GUIDE_DB_PRIORITY["enemies"], _GUIDE_DB_PRIORITY["weapons"])
        self.assertLess(_GUIDE_DB_PRIORITY["weapons"], _GUIDE_DB_PRIORITY["armors"])
        self.assertLess(_GUIDE_DB_PRIORITY["armors"], _GUIDE_DB_PRIORITY["items"])

    def test_08_katakana_boundary_and_root_dedup(self) -> None:
        pairs = [
            ("マスター", "主人"),
            ("ギルドマスター", "公会会长"),
            ("パルファドール", "帕尔法多尔"),
            ("Lv165 パルファドール", "Lv165 帕尔法多尔"),
            ("Lv200 パルファドール", "Lv200 帕尔法多尔"),
            ("魔蛇ヨルムンガンド１", "魔蛇耶梦加得1"),
            ("Lv58 魔蛇ヨルムンガンド", "Lv58 魔蛇耶梦加得"),
        ]
        # 1. Katakana boundary: ギルドマスター must NOT trigger マスター
        hits_compound = match_terms_with_chain("彼はギルドマスターです。", [("マスター", "主人")])
        self.assertEqual(hits_compound, [])
        # Normal contexts MUST trigger マスター
        self.assertEqual([h["source"] for h in match_terms_with_chain("【マスター】", [("マスター", "主人")])], ["マスター"])
        self.assertEqual([h["source"] for h in match_terms_with_chain("俺のマスターだ", [("マスター", "主人")])], ["マスター"])

        # 2. Root dedup: bare パルファドール beats Lv165/Lv200 variants, only 1 slot per root
        self.assertEqual(_term_root_key("Lv165 パルファドール"), "パルファドール")
        self.assertEqual(_term_root_key("魔蛇ヨルムンガンド１"), "魔蛇ヨルムンガンド")
        text = "Lv165 パルファドール と Lv200 パルファドール と パルファドール と Lv58 魔蛇ヨルムンガンド と 魔蛇ヨルムンガンド１"
        hits_dedup = match_terms_with_chain(text, pairs, max_direct=10, max_chained=0)
        sources = [h["source"] for h in hits_dedup]
        self.assertEqual(sources.count("パルファドール"), 1)
        self.assertNotIn("Lv165 パルファドール", sources)
        self.assertNotIn("Lv200 パルファドール", sources)
        self.assertEqual(sum(1 for s in sources if _term_root_key(s) == "魔蛇ヨルムンガンド"), 1)

    def test_09_encyclopedia_atomic_entries_and_silence_filter(self) -> None:
        ce = DocumentIR(
            doc_id="script_CommonEvents",
            doc_kind="script",
            rel_txt_path="scripts/CommonEvents.txt",
            source_file="Data/CommonEvents.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            markers=[
                MarkerEntry(before_uid="0001", text="---------- 【公共事件 #0232: ★人物事典なかみ】 ----------"),
            ],
            units=[
                TextUnit(uid="0001", source="<PICEX33B>\\v[1]/\\v[2]"),
                TextUnit(uid="0002", source="<PICEX31B>トルテ\nTorte\n明るい魔法少女。"),
                TextUnit(uid="0003", source="<PICEX32B>迷宮を探索する主人公。"),
                TextUnit(uid="0004", source="<PICEX31B>トルテ\nTorte\n2ページ目の重複档案。"),
                TextUnit(uid="0005", source="<PICEX31B>オウラ\nAura\n聖剣に宿る剣霊少女。"),
            ],
        )
        sample = _sample_encyclopedia_quota([ce], char_budget=1800)
        self.assertNotIn("<PICEX", sample)
        self.assertIn("トルテ Torte 明るい魔法少女。 迷宮を探索する主人公。", sample)
        self.assertNotIn("2ページ目の重複档案", sample)
        self.assertIn("オウラ Aura 聖剣に宿る剣霊少女。", sample)

        # Silence ellipsis dialogue must score negative and window must be skipped
        silent_unit = TextUnit(uid="0001", source="\\>【トルテ】\n「…………。")
        self.assertEqual(_effective_dialogue_body(silent_unit.source), "")
        self.assertLess(_score_dialogue_unit(silent_unit), 0.0)
        silent_doc = DocumentIR(
            doc_id="script_Map067",
            doc_kind="script",
            rel_txt_path="scripts/Map067.txt",
            source_file="Data/Map067.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            units=[silent_unit] * 10,
        )
        self.assertEqual(_sample_scripts_quota([silent_doc], char_budget=2000), "")

    def test_10_pilot_selects_top5_protagonists_over_side_characters(self) -> None:
        actors = DocumentIR(
            doc_id="db_Actors",
            doc_kind="database",
            rel_txt_path="database/Actors.txt",
            source_file="Data/Actors.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            units=[
                TextUnit(uid="0001", source="トルテ", field_name="name"),
                TextUnit(uid="0002", source="ファノ", field_name="name"),
                TextUnit(uid="0003", source="オウラ", field_name="name"),
                TextUnit(uid="0004", source="ギルド男A", field_name="name"),
                TextUnit(uid="0005", source="ギルド男B", field_name="name"),
                TextUnit(uid="0006", source="ギルド男C", field_name="name"),
                TextUnit(uid="0007", source="ギルド男D", field_name="name"),
            ],
        )
        # Main story doc establishing トルテ/ファノ/オウラ as true frequent protagonists
        freq_doc = DocumentIR(
            doc_id="script_Main",
            doc_kind="script",
            rel_txt_path="scripts/Main.txt",
            source_file="Data/Main.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            units=[
                TextUnit(uid="0001", source="\\>【トルテ】\n「行こう！この迷宮の謎を解き明かすのよ。"),
                TextUnit(uid="0002", source="\\>【ファノ】\n「わかりました、いつでも準備できています。"),
                TextUnit(uid="0003", source="\\>【オウラ】\n「ふむ、奥に強い気配を感じるぞ。"),
                TextUnit(uid="0004", source="\\>【トルテ】\n「みんな気をつけて進んでね。"),
                TextUnit(uid="0005", source="\\>【ファノ】\n「はい、トルテさんの後ろに続きます。"),
            ],
        )
        side_doc = DocumentIR(
            doc_id="script_Guild",
            doc_kind="script",
            rel_txt_path="scripts/Guild.txt",
            source_file="Data/Guild.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            units=[
                TextUnit(uid="0001", source="\\>【ギルド男A】\n「今日の依頼はこれくらいにしておこうか。"),
                TextUnit(uid="0002", source="\\>【ギルド男B】\n「そうだな、そろそろ酒場へ移動しよう。"),
                TextUnit(uid="0003", source="\\>【ギルド男C】\n「俺もつきあうぞ、一杯おごってくれ。"),
                TextUnit(uid="0004", source="\\>【ギルド男D】\n「また今度にしておけ、明日も早いんだぞ。"),
            ],
        )
        top_protags = _rank_protagonists_by_script_frequency([actors], [freq_doc, side_doc], top_k=3)
        self.assertEqual(top_protags, ["トルテ", "ファノ", "オウラ"])

        cands = _select_pilot_candidates(
            [side_doc, freq_doc],
            core_actor_names=["トルテ", "ファノ", "オウラ", "ギルド男A", "ギルド男B", "ギルド男C", "ギルド男D"],
            top_protagonists=top_protags,
            max_candidates=1,
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0][0].doc_id, "script_Main")

    def test_11_granular_reset_scopes_and_mcp_guardrail(self) -> None:
        import os
        from mcp_app.mcp_server import GameLocMcpServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            db_doc = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source="トルテ", field_name="name", context="Actors#0001")],
            )
            sc_doc = DocumentIR(
                doc_id="script_Map001",
                doc_kind="script",
                rel_txt_path="scripts/Map001.txt",
                source_file="Data/Map001.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[TextUnit(uid="0001", source="「こんにちは！」")],
            )
            _init_test_ws(ws, "TestReset", root / "game", [db_doc, sc_doc])

            def _seed_all() -> None:
                (ws.extracted_dir / "db_core_translated.json").write_text(
                    json.dumps({"db_Actors": {"0001": "托尔特"}}, ensure_ascii=False), encoding="utf-8"
                )
                export_workspace_glossary(ws)
                save_pilot_exemplar(ws, {"pilot_chunk_key": "script_Map001#0001", "exemplar_text": "demo"})
                save_pipeline_state(ws, {"state": "awaiting_pilot_approval", "pilot_target_block": "demo"})
                (ws.root / "04_translated" / "database").mkdir(parents=True, exist_ok=True)
                (ws.root / "04_translated" / "scripts").mkdir(parents=True, exist_ok=True)
                (ws.root / "04_translated" / "database" / "Actors.txt").write_text("[#0001] 托尔特\n", encoding="utf-8")
                (ws.root / "04_translated" / "scripts" / "Map001.txt").write_text("[#0001] 「你好！」\n", encoding="utf-8")
                cp = FlywheelCheckpoint.load(ws)
                cp.data["pilot_chunk_key"] = "script_Map001#0001"
                cp.data["chunks"] = {
                    "db_Actors__core#0001": {"doc_id": "db_Actors", "doc_kind": "database", "status": "done"},
                    "script_Map001#0001": {"doc_id": "script_Map001", "doc_kind": "script", "status": "pilot"},
                }
                cp.data["story_states"] = [{"doc_id": "script_Map001", "summary": "abc"}]
                cp.save()

            # 1. pilot scope: only clears pilot, keeps DB & scripts
            _seed_all()
            r_pilot = reset_workspace_translation(ws, "pilot")
            self.assertTrue(r_pilot["ok"])
            self.assertIsNone(load_pilot_exemplar(ws))
            self.assertTrue((ws.extracted_dir / "db_core_translated.json").is_file())
            self.assertTrue((ws.root / "04_translated" / "scripts" / "Map001.txt").is_file())

            # 2. database scope: clears DB + pilot + refreshes glossary back to untranslated, keeps scripts
            _seed_all()
            r_db = reset_workspace_translation(ws, "database")
            self.assertTrue(r_db["glossary_refreshed"])
            self.assertFalse((ws.extracted_dir / "db_core_translated.json").is_file())
            self.assertFalse((ws.root / "04_translated" / "database" / "Actors.txt").is_file())
            self.assertIsNone(load_pilot_exemplar(ws))
            self.assertTrue((ws.root / "04_translated" / "scripts" / "Map001.txt").is_file())
            ws_map = {e["source"]: e["target"] for e in load_workspace_glossary(ws)}
            self.assertEqual(ws_map.get("トルテ"), "")

            # 3. scripts scope: clears scripts & story_states, keeps DB & pilot
            _seed_all()
            r_sc = reset_workspace_translation(ws, "scripts")
            self.assertTrue(r_sc["ok"])
            self.assertFalse((ws.root / "04_translated" / "scripts" / "Map001.txt").is_file())
            self.assertTrue((ws.extracted_dir / "db_core_translated.json").is_file())
            self.assertIsNotNone(load_pilot_exemplar(ws))
            self.assertEqual(FlywheelCheckpoint.load(ws).data["story_states"], [])

            # 4. MCP guardrail: refuses while running, succeeds when idle with all_translation
            _seed_all()
            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            key = os.path.normcase(str(ws.root))
            srv._bg_jobs[key] = {"status": "running"}
            blocked = srv.tool_app_flywheel_matrix({"action": "reset", "workspace": str(ws.root), "scope": "all_translation"})
            self.assertTrue(blocked.get("isError"))

            srv._bg_jobs[key] = {"status": "paused"}
            ok_res = srv.tool_app_flywheel_matrix({"action": "reset", "workspace": str(ws.root), "scope": "all_translation"})
            self.assertFalse(ok_res.get("isError", False))
            self.assertFalse((ws.root / "04_translated" / "database" / "Actors.txt").is_file())
            self.assertFalse((ws.root / "04_translated" / "scripts" / "Map001.txt").is_file())
            self.assertTrue(ws.manifest_path.is_file())
            self.assertEqual(len(ws.load_all_document_maps()), 2)

    def test_12_raw_archive_reimport_heading_shortnames_and_encyclopedia_fix(self) -> None:
        from mcp_app.mcp_server import GameLocMcpServer
        from pipeline.store import extract_markdown_glossary_tables

        # 1. Encyclopedia multiline <PICEX31B>\nName dedup + pure menu archive filter
        ce = DocumentIR(
            doc_id="script_CommonEvents",
            doc_kind="script",
            rel_txt_path="scripts/CommonEvents.txt",
            source_file="Data/CommonEvents.rvdata2",
            encoding="utf-8",
            token_profile="rpg",
            markers=[
                MarkerEntry(before_uid="0001", text="---------- 【公共事件 #0232: ★人物事典なかみ】 ----------"),
                MarkerEntry(before_uid="0006", text="---------- 【公共事件 #0323: ★【アーカイブス】】 ----------"),
            ],
            units=[
                TextUnit(uid="0001", source="<PICEX31B>\nアルカディウス=レナ=トルテ\nTorte\n1ページ目。"),
                TextUnit(uid="0002", source="<PICEX32B>\n続編テキスト。"),
                TextUnit(uid="0003", source="<PICEX31B>\nアルカディウス=レナ=トルテ\nTorte\n2ページ目の重複。"),
                TextUnit(uid="0004", source="<PICEX31B>\nリーゼ=フレズヴェルグ\nLiese\n白銀の乙女。"),
                TextUnit(uid="0005", source="<PICEX31B>\nベアヒルダ=フレズヴェルグ\nBearhilda\n天才魔術師。"),
                TextUnit(uid="0006", source="【アイテム図鑑】"),
                TextUnit(uid="0007", source="【人物図鑑】"),
                TextUnit(uid="0008", source="【終了】"),
            ],
        )
        sample = _sample_encyclopedia_quota([ce], char_budget=2600)
        self.assertIn("1ページ目", sample)
        self.assertIn("続編テキスト", sample)
        self.assertNotIn("2ページ目の重複", sample)
        self.assertIn("リーゼ=フレズヴェルグ", sample)
        self.assertIn("ベアヒルダ=フレズヴェルグ", sample)
        self.assertNotIn("【アイテム図鑑】", sample)

        # 2. Heading short-name extraction + Raw Archive reimport with overwrite_db=True
        raw_md = (
            "## 二、主要角色性格与口吻把控\n\n"
            "### トルテ（托尔蒂 / 奴隷の姫騎士）\n端庄傲娇。\n\n"
            "### ファノ（法侬 / 奴隷の巫女）\n柔和天然。\n\n"
            "## 四、高优先级叙事专名\n\n"
            "| 原文 | 中文译名 | 说明 |\n"
            "|---|---|---|\n"
            "| ファノ=フーヴェリア | 法侬＝普维利亚 | 法侬全名 |\n"
        )
        cleaned, entries = extract_markdown_glossary_tables(raw_md)
        entry_map = {e["src"]: e["dst"] for e in entries}
        self.assertEqual(entry_map.get("トルテ"), "托尔蒂")
        self.assertEqual(entry_map.get("ファノ"), "法侬")
        self.assertEqual(entry_map.get("ファノ=フーヴェリア"), "法侬＝普维利亚")
        self.assertIn("### トルテ（托尔蒂 / 奴隷の姫騎士）", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = GameWorkspace(root / "ws")
            actors = DocumentIR(
                doc_id="db_Actors",
                doc_kind="database",
                rel_txt_path="database/Actors.txt",
                source_file="Data/Actors.rvdata2",
                encoding="utf-8",
                token_profile="rpg",
                units=[
                    TextUnit(uid="0001", source="トルテ", field_name="name", context="Actors#0001"),
                    TextUnit(uid="0002", source="ファノ", field_name="name", context="Actors#0002"),
                ],
            )
            _init_test_ws(ws, "TestReimport", root / "game", [actors])
            (ws.extracted_dir / "db_core_translated.json").write_text(
                json.dumps({"db_Actors": {"0001": "托尔特", "0002": "法诺"}}, ensure_ascii=False), encoding="utf-8"
            )
            export_workspace_glossary(ws)

            srv = GameLocMcpServer(PLUGIN_ROOT, root / "mcp_data")
            srv.store.upsert_guide({"id": "work_TestReimport", "name": "TestReimport", "scope": "work", "workspace": str(ws.root), "content": "old", "glossary": []})
            res = srv.tool_app_style_guides({
                "action": "reimport_raw_archive",
                "id": "work_TestReimport",
                "scope": "work",
                "workspace": str(ws.root),
                "raw_text": raw_md,
                "overwrite_db": True,
            })
            self.assertFalse(res.get("isError", False))
            sc = res["structuredContent"]
            self.assertEqual(sc["db_updated"], 2)
            self.assertEqual(sc["guide_count"], 1)  # ファノ=フーヴェリア goes to work glossary
            ws_map = {e["source"]: e["target"] for e in load_workspace_glossary(ws)}
            self.assertEqual(ws_map.get("トルテ"), "托尔蒂")
            self.assertEqual(ws_map.get("ファノ"), "法侬")
            self.assertTrue((ws.extracted_dir / "lead_guide_raw.md").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
