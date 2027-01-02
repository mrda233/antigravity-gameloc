"""
Mode A & Mode B localization pipeline orchestrator with:
  - Dual-model workflow: Lead model (Pilot exemplar + database lock-in + fallback + proofread review)
    + Main model (batch translation + proofread critique)
  - Anti-burnout Pilot gate: `direct_through=False` by default pauses after Lead pilot
    so the user can inspect style & exemplars before full batch spend
  - Per-document / per-route selective translation (`selected_doc_ids`)
  - Configurable multi-lane concurrency (1..4, default 1), each lane loaded with the
    full Global+Work style guide + Lead exemplar + matched glossary
  - Post-translation dual-model proofread: Main critiques -> Lead reviews with surrounding
    context -> validated revisions written back to 04_translated/
  - Hard circuit breaker via core.validator (never injects corrupt patches)
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from adapters.registry import create_default_registry
from core.glossary import (
    DB_CORE_CACHE_FILENAME,
    GLOSSARY_FIELD_NAMES,
    export_workspace_glossary,
    split_and_apply_plan_a_glossary,
    strip_engine_prefix,
    strip_engine_prefix_target,
)
from core.ir_codec import extract_unit_text, format_anchored_text, parse_anchored_text
from core.models import DocumentIR, ExtractOptions, InjectOptions, TextUnit, ValidationIssue
from core.term_graph import (
    build_workspace_term_graph,
    format_matched_terms,
    load_workspace_term_graph,
    match_terms_with_chain,
)
from core.token_guard import diff_tokens
from core.validator import (
    MARKDOWN_URL_POLLUTION_RE,
    RESIDUAL_KANA_RE,
    validate_document,
    validate_workspace,
)
from core.workspace import GameWorkspace
from .api_client import (
    ApiConfig,
    ChatFn,
    TranslatorFn,
    make_api_chat_client,
    make_api_translator,
    wrap_translator_as_chat_fn,
)
from .flywheel import (
    DEFAULT_EPOCH_MAX_CHARS,
    DEFAULT_EPOCH_MAX_CHUNKS,
    DEFAULT_TINY_DOC_THRESHOLD_CHARS,
    DEFAULT_TINY_EPOCH_MAX_CHARS,
    ChunkTask,
    FlywheelCheckpoint,
    FlywheelExecutor,
    atomic_write_text,
    make_chunk_key,
    DEFAULT_CONCURRENCY,
    MAX_DUAL_POOL_TOTAL_LANES,
    normalize_concurrency_tier,
    resolve_dual_pool_lanes,
    safe_read_text,
)
from .store import (
    build_database_style_guide,
    build_proofread_style_guide,
    clean_style_guide_for_prompt,
    extract_markdown_glossary_tables,
    strip_static_glossary_tables_for_prompt,
)

PIPELINE_STATE_FILENAME = "pipeline_state.json"
PILOT_EXEMPLAR_FILENAME = "pilot_exemplar.json"
PROOFREAD_REPORT_FILENAME = "proofread_report.json"
DEFAULT_CHUNK_CHARS = 2600
DB_CORE_DENSE_CHUNK_CHARS = 3600
DB_CORE_DENSE_OVERHEAD = 8
DB_FLYWHEEL_EPOCH_CHARS = 12000
DB_FLYWHEEL_EPOCH_CHUNKS = 5
MAX_CHUNK_RETRIES = 2
MAX_CONCURRENCY = MAX_DUAL_POOL_TOTAL_LANES  # 16 (UI tiers: 2 / 6 / 10 / 16)
PROOFREAD_CONTEXT_WINDOW = 3
CORE_DATABASE_STEMS = frozenset({"actors", "classes", "system", "mapinfos", "names"})
STAGE1_WAVE1_STEMS = frozenset({"actors", "classes", "system", "mapinfos", "names"})
STAGE1_WAVE2_STEMS = frozenset({"skills", "states", "enemies"})
STAGE1_WAVE3A_STEMS = frozenset({"weapons", "armors"})
BULK_DB_SPLIT_THRESHOLD_UNITS = 40
BULK_DB_SPLIT_THRESHOLD_CHARS = 2500

_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.S)
_UI_TAG_NOISE_RE = re.compile(r"(<[A-Z0-9_]{3,}>|\\\}|\\A\[\d+\]|\\V\[\d+\]|\\v\[\d+\])")
_COMMON_EVENT_MARKER_RE = re.compile(r"公共事件\s*#(\d+)(?::\s*([^】]+))?")
_MAP_EVENT_MARKER_RE = re.compile(r"事件\s*#(\d+)")
_ENCYCLOPEDIA_MARKER_RE = re.compile(r"(アーカイブ|図鑑|人物|紹介|プロフィール|用語集|キャラ設定|世界観)")
_INLINE_SPEAKER_HEADER_RE = re.compile(r"^((?:\\>)?【[^】]+】[^\n]*\n)")
_GENERIC_NPC_SPEAKER_RE = re.compile(r"【(?:.*(?:青年|兵士|店員|商人|村人|町人|通行人|衛兵|受付)|男|女|老人|子供|少女|少年|？？？)】")
_MAP_REGION_SUFFIX_RE = re.compile(
    r"(?:地下[0-9０-９]+階.*|地上[0-9０-９]+階.*|[0-9０-９]+[FＦ阶階].*|部屋[0-9０-９]+.*|（[^）]*）|\([^)]*\)|[-－・].*|[0-9０-９A-Za-zＢＣ]+)$"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _strip_markdown_fence(text: str) -> str:
    m = _FENCE_RE.match(text.strip())
    return m.group(1) if m else text


_JSON_CTRL_CODE_RE = re.compile(r"(?<!\\)\\([tfrbn]\[\d+\])")
_JSON_INVALID_ESCAPE_RE = re.compile(r'(?<!\\)\\([^"\\/bfnrtu])')
_BARE_SPEAKER_PREFIX_RE = re.compile(r"^>【([^】]+)】([^\n]*\n)")
_LEADING_SPEAKER_TAG_RE = re.compile(r"^【[^】]*】[ \t]*")
_INTERNAL_FIELD_TAG_RE = re.compile(r"^\[(choice_\d+|name|description|nickname|note|profile|message\d*|display_name|displayName)\]\s*")
_NOOP_REASON_HINTS = (
    "无需修改",
    "无需改动",
    "无需调整",
    "无需修正",
    "无需变更",
    "保持现译",
    "维持原译",
    "维持现译",
    "本条合格",
    "现译准确，保留",
    "现译已准确",
)


def _repair_json_rpg_escapes(raw_json: str) -> str:
    """
    Protect unescaped RPG Maker control codes inside JSON strings before `json.loads`:
      1. Double-escape `\\t[79]`, `\\n[1]`, `\\f[n]`, `\\b[n]`, `\\r[n]` so `json.loads`
         never converts `\\t[79]` into a literal Tab + `[79]`.
      2. Double-escape invalid JSON backslash escapes like `\\>`, `\\<`, `\\!`, `\\.`,
         `\\|`, `\\V[1]`, `\\N[1]`, `\\C[1]`, `\\I[1]` so `json.loads` succeeds and preserves
         the leading backslash intact.
    """
    s = _JSON_CTRL_CODE_RE.sub(r"\\\\\1", raw_json)
    s = _JSON_INVALID_ESCAPE_RE.sub(r"\\\\\1", s)
    return s


def _extract_json_payload(text: str) -> Any:
    cleaned = _strip_markdown_fence(text).strip()
    candidates: List[str] = [cleaned]
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        s = cleaned.find(open_ch)
        e = cleaned.rfind(close_ch)
        if s >= 0 and e > s:
            sub = cleaned[s : e + 1]
            if sub not in candidates:
                candidates.append(sub)
    # Try repaired version FIRST so unescaped `\t[79]` is preserved as literal `\t[79]`
    # instead of being silently decoded into a real Tab character by raw `json.loads`.
    for cand in candidates:
        repaired = _repair_json_rpg_escapes(cand)
        try:
            return json.loads(repaired)
        except Exception:
            pass
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


def _validate_and_normalize_proofread_revision(
    unit: TextUnit,
    doc: DocumentIR,
    old_text: str,
    candidate_text: str,
    reason: str = "",
) -> Tuple[bool, str, str]:
    """
    Deterministic Python guardrail before writing a Stage 4 Lead proofread revision.
    Normalizes harmless formatting quirks (bare `>【` header, leaked `[choice_x]` prefix,
    unsolicited closing `」` on VX Ace half-open dialogue, leading fullwidth indent),
    then hard-rejects any corrupt, empty, or no-op revision.
    Returns `(accepted, normalized_text, reject_reason)`.
    """
    final_text = (candidate_text or "").rstrip()
    if not final_text.strip():
        return False, "", "empty_text"

    # 1. Strip leaked internal field tag prefix (e.g. `[choice_1]`) if old_text didn't have it
    if not _INTERNAL_FIELD_TAG_RE.match(old_text):
        m_tag = _INTERNAL_FIELD_TAG_RE.match(final_text.lstrip())
        if m_tag:
            final_text = final_text.lstrip()[m_tag.end():].rstrip()
    if "[choice_" in final_text and "[choice_" not in old_text:
        return False, "", "leaked_internal_tag"

    # 1b. Guard against unexpected newline / leaked Japanese source line on single-line units
    if "\n" not in unit.source and "\n" not in old_text and "\n" in final_text:
        raw_lines = [ln.strip() for ln in final_text.splitlines() if ln.strip()]
        if len(raw_lines) == 2:
            l0_body = _LEADING_SPEAKER_TAG_RE.sub("", raw_lines[0]).strip()
            l1_body = _LEADING_SPEAKER_TAG_RE.sub("", raw_lines[1]).strip()
            if (
                l0_body == unit.source.strip()
                or raw_lines[0] == raw_lines[1]
                or (bool(RESIDUAL_KANA_RE.search(l0_body)) and not RESIDUAL_KANA_RE.search(l1_body))
            ):
                final_text = raw_lines[1]
        if "\n" in final_text:
            return False, "", "unexpected_multiline"

    # 2. Normalize speaker prefix:
    #    - For ADV units with `unit.speaker`, `_write_document_units` always prepends `【speaker】 `,
    #      so strip any leading `【...】` returned by the reviewer to prevent double-speaker tags.
    #    - For RPG Maker inline speaker headers (`\>【Name】\n`), normalize without duplicating.
    if unit.speaker:
        if not old_text.lstrip().startswith("【"):
            stripped_spk = final_text.lstrip()
            while _LEADING_SPEAKER_TAG_RE.match(stripped_spk):
                stripped_spk = _LEADING_SPEAKER_TAG_RE.sub("", stripped_spk, count=1).lstrip()
            final_text = stripped_spk
            if not final_text.strip():
                return False, "", "empty_text"
    else:
        m_hdr = _INLINE_SPEAKER_HEADER_RE.match(old_text)
        if m_hdr:
            expected_hdr = m_hdr.group(1)
            stripped_lead = final_text.lstrip()
            if _INLINE_SPEAKER_HEADER_RE.match(stripped_lead):
                final_text = stripped_lead
            elif _BARE_SPEAKER_PREFIX_RE.match(stripped_lead):
                # Replace stripped `>【Name】\n` with proper `\>【Name】\n` instead of prepending!
                final_text = "\\" + stripped_lead
            else:
                final_text = expected_hdr + stripped_lead

    # 3. Preserve exact leading blank lines & fullwidth/halfwidth indent (e.g. centered black-screen titles)
    m_old_ws = re.match(r"^([\n\r \u3000]+)", old_text)
    m_src_ws = re.match(r"^([\n\r \u3000]+)", unit.source)
    if m_old_ws and m_src_ws:
        expected_ws = m_old_ws.group(1)
        if not final_text.startswith(expected_ws):
            final_text = expected_ws + final_text.lstrip("\n\r \u3000")
    elif not m_old_ws:
        final_text = final_text.lstrip("\n\r ")

    # 4. VX Ace half-open quote lock: strip unsolicited closing `」`/`』` if neither source nor old_text ended with it
    for close_q in ("」", "』"):
        if (
            final_text.rstrip().endswith(close_q)
            and not unit.source.rstrip().endswith(close_q)
            and not old_text.rstrip().endswith(close_q)
        ):
            final_text = final_text.rstrip()[:-1]

    # 5. No-op & contradictory reason guard
    if final_text.strip() == old_text.strip():
        return False, "", "noop_identical"
    if reason and any(h in reason for h in _NOOP_REASON_HINTS):
        return False, "", "noop_reason"

    # 6. Double-speaker / stripped leading `\>` / literal Tab corruption guard
    if ("\n>【" in final_text and "\n>【" not in old_text) or ("\n\\>【" in final_text and "\n\\>【" not in old_text):
        return False, "", "double_speaker_corrupt"
    if old_text.startswith("\\>") and final_text.startswith(">"):
        return False, "", "lost_leading_backslash"
    if "\t" in final_text and "\t" not in old_text and "\t" not in unit.source:
        return False, "", "literal_tab_corrupt"

    # 7. Structural integrity: non-empty line count, speaker/quote markers, newline merge
    b_lines = [ln for ln in old_text.splitlines() if ln.strip()]
    a_lines = [ln for ln in final_text.splitlines() if ln.strip()]
    if len(a_lines) < len(b_lines):
        return False, "", "line_count_drop"
    if ("】\n「" in old_text and "】「" in final_text) or ("】\n『" in old_text and "】『" in final_text):
        return False, "", "merged_speaker_newline"
    for sym in ("「", "『", "【"):
        if sym in old_text and sym not in final_text:
            return False, "", f"lost_marker_{sym}"
    # Preserve bare speaker line (e.g. `菲法\n「...`)
    if len(b_lines) >= 2 and not any(ch in b_lines[0] for ch in "「『【。！？…") and len(b_lines[0].strip()) <= 16:
        if b_lines[1].lstrip().startswith(("「", "『")) and a_lines[0].lstrip().startswith(("「", "『")):
            return False, "", "lost_bare_speaker_line"

    # 8. Markdown / URL hallucination & critical control token parity guard
    if MARKDOWN_URL_POLLUTION_RE.search(final_text) and not MARKDOWN_URL_POLLUTION_RE.search(unit.source):
        return False, "", "markdown_url_pollution"

    tdiff = diff_tokens(unit.source, final_text, profile=doc.token_profile)
    if tdiff.has_critical_mismatch:
        return False, "", "critical_token_mismatch"

    return True, final_text, ""


def _chunk_units(
    units: List[TextUnit],
    max_chars: int = DEFAULT_CHUNK_CHARS,
    *,
    per_unit_overhead: int = 24,
) -> List[List[TextUnit]]:
    """Split DocumentIR units into safe chunks on [#0001] anchor boundaries."""
    chunks: List[List[TextUnit]] = []
    cur: List[TextUnit] = []
    cur_len = 0
    for u in units:
        est = len(u.source) + len(u.speaker or "") + len(u.field_name or "") + per_unit_overhead
        if cur and (cur_len + est > max_chars):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(u)
        cur_len += est
    if cur:
        chunks.append(cur)
    return chunks


def _extract_common_event_segments(doc: DocumentIR) -> List[Tuple[str, str, List[TextUnit]]]:
    """
    Split a CommonEvents DocumentIR strictly along `公共事件 #xxxx` markers.
    Returns `[(event_group_id, title, units), ...]`. Returns empty list if doc has no CommonEvent markers.
    """
    if not doc.units or not doc.markers:
        return []
    ce_starts: Dict[str, Tuple[str, str]] = {}
    for m in doc.markers:
        if not m.before_uid:
            continue
        hit = _COMMON_EVENT_MARKER_RE.search(m.text or "")
        if hit:
            ce_id = f"CE#{int(hit.group(1)):04d}"
            ce_title = (hit.group(2) or "").strip()
            ce_starts[m.before_uid] = (ce_id, ce_title)
    if not ce_starts:
        return []

    segments: List[Tuple[str, str, List[TextUnit]]] = []
    cur_id = "CE#0000"
    cur_title = ""
    cur_units: List[TextUnit] = []
    for u in doc.units:
        if u.uid in ce_starts:
            if cur_units:
                segments.append((cur_id, cur_title, cur_units))
            cur_id, cur_title = ce_starts[u.uid]
            cur_units = [u]
        else:
            cur_units.append(u)
    if cur_units:
        segments.append((cur_id, cur_title, cur_units))
    return segments


def _chunk_units_event_aware(
    doc: DocumentIR,
    max_chars: int = DEFAULT_CHUNK_CHARS,
    *,
    per_unit_overhead: int = 24,
) -> List[Tuple[List[TextUnit], str]]:
    """
    Chunk a DocumentIR while strictly respecting CommonEvent boundaries (so unrelated
    CommonEvents are never bisected or mixed into the same chunk / story_state).
    Returns list of `(chunk_units, event_group)`.
    """
    segments = _extract_common_event_segments(doc)
    if not segments:
        return [(cu, "") for cu in _chunk_units(doc.units, max_chars=max_chars, per_unit_overhead=per_unit_overhead)]

    out: List[Tuple[List[TextUnit], str]] = []
    for ce_id, _title, seg_units in segments:
        for cu in _chunk_units(seg_units, max_chars=max_chars, per_unit_overhead=per_unit_overhead):
            out.append((cu, ce_id))
    return out


def _load_map_display_names(all_docs: List[DocumentIR]) -> Dict[str, str]:
    """Build `MapXXX` -> display/editor name mapping from `db_MapInfos`."""
    mapping: Dict[str, str] = {}
    for d in all_docs:
        if d.doc_id.removeprefix("db_").lower() != "mapinfos":
            continue
        for u in d.units:
            ctx = u.context or ""
            m = re.search(r"MapInfos#0*(\d+)", ctx)
            if m and u.source.strip():
                map_id = int(m.group(1))
                mapping[f"script_Map{map_id:03d}"] = u.source.strip()
    return mapping


def _infer_map_region_bucket(doc: DocumentIR, map_names: Dict[str, str]) -> str:
    """Cluster tiny maps into semantic region buckets (e.g. dungeon floors, town, inn, test)."""
    raw = map_names.get(doc.doc_id, "").strip()
    if not raw and doc.units:
        first = doc.units[0]
        if first.field_name in ("display_name", "displayName"):
            raw = first.source.strip()
    if not raw:
        return doc.doc_id.split("_", 1)[0]
    cleaned = raw
    for _ in range(3):
        nxt = _MAP_REGION_SUFFIX_RE.sub("", cleaned).strip()
        if not nxt or nxt == cleaned:
            break
        cleaned = nxt
    return cleaned or raw[:6]


def _build_chunk_prompt(
    doc: DocumentIR,
    chunk_units: List[TextUnit],
    target_lang: str,
    glossary_pairs: List[Tuple[str, str]],
    style_guide_text: str = "",
    exemplar_text: str = "",
    term_graph: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Construct strict system & user prompts preserving [#0001] anchors, rules, exemplar, 1-hop terms & tokens."""
    chunk_doc = DocumentIR(
        doc_id=doc.doc_id,
        doc_kind=doc.doc_kind,
        rel_txt_path=doc.rel_txt_path,
        source_file=doc.source_file,
        encoding=doc.encoding,
        token_profile=doc.token_profile,
        units=chunk_units,
    )
    chunk_text = format_anchored_text(chunk_doc, include_header=False)

    matched_terms: List[str] = []
    if glossary_pairs:
        haystack = "\n".join(u.source for u in chunk_units)
        matched_items = match_terms_with_chain(
            haystack,
            glossary_pairs,
            term_graph,
            max_direct=40,
            max_chained=20,
        )
        matched_terms = format_matched_terms(matched_items)

    sys_lines = [
        f"你是一名专业游戏本地化译者，请将下方带锚点的游戏文本精准翻译为{target_lang}。",
        "必须严格遵守以下硬性规则：",
        "1. 严禁删改、合并、拆分或重排任何 `[#xxxx]` 锚点行；译文必须保留完全一致的锚点编号。",
        "2. 说话人前缀 `【...】` 或字段前缀 `[field]` 保持原格式位于译文前（说话人名可按术语表统一）。",
        "3. 严禁修改、删除或翻译任何游戏控制符与占位符（如 `\\V[n]`、`\\N[n]`、`\\C[n]`、`\\I[n]`、`%1`、`{0}`、`<color=...>`、`</color>`、`\\n` 等）。",
        "4. 直接输出翻译后的锚点文本，不要附加任何解释、前言或 Markdown 代码块包裹。",
    ]
    if doc.doc_kind == "database":
        sys_lines.append(
            "5. 【RPG 数据库/UI 铁律】当前为游戏数据库词条（角色名/职业/道具/技能/敌人/状态/菜单），"
            "译文须简洁精炼、贴合界面显示长度、全作术语严格统一，避免冗长书面语。"
        )
    elif doc.token_profile in ("rpg", "rpgmaker"):
        sys_lines.append(
            "5. 【RPG 对话框排版铁律】① 若原文台词只有开头左引号 `「` 或 `『` 而无结尾闭合引号，严禁擅自补全闭合引号；"
            "② 多行台词须尽量保持与原文一致的换行结构与全角缩进，单行尽量不超过 24 个全角字符，避免游戏对话框溢出。"
        )
    if matched_terms:
        sys_lines.append(
            "6. 【术语唯一权威】若下方【本段命中术语表（含 1-hop 连锁关联词条）】与上方规范正文存在译名差异，一律以【本段命中术语表】为最高权威。"
        )
    if style_guide_text.strip():
        if doc.doc_kind == "database":
            eff_guide_for_prompt = build_database_style_guide(style_guide_text.strip())
        else:
            eff_guide_for_prompt = clean_style_guide_for_prompt(
                style_guide_text.strip(), fold_tables=bool(glossary_pairs)
            )
        if eff_guide_for_prompt:
            guide_title = (
                "【数据库本地化背景规范（仅保留世界观与基调）】"
                if doc.doc_kind == "database"
                else "【权威翻译规范（全局规范 + 作品规范，必须严格遵守）】"
            )
            sys_lines.append(f"\n{guide_title}\n" + eff_guide_for_prompt)

    user_parts: List[str] = []
    if exemplar_text.strip():
        user_parts.append("【领航模型标杆译文范例（请严格对齐此文风、称谓与标点习惯）】\n" + exemplar_text.strip())
    if matched_terms:
        user_parts.append("【本段命中术语表（含 1-hop 连锁关联词条，请严格遵守）】\n" + "\n".join(matched_terms))
    user_parts.append("【待翻译锚点文本】\n" + chunk_text)
    return "\n".join(sys_lines), "\n\n".join(user_parts)


def _merge_glossary_pairs(
    work_pairs: Optional[List[Tuple[str, str]]],
    workspace_pairs: List[Tuple[str, str]],
    global_pairs: Optional[List[Tuple[str, str]]],
) -> List[Tuple[str, str]]:
    """
    Merge glossaries in strict priority order:
      1. Work manual glossary (highest)
      2. RPG workspace database glossary (middle)
      3. Global guide glossary (lowest)
    """
    merged: Dict[str, str] = {}
    for layer in (work_pairs or [], workspace_pairs or [], global_pairs or []):
        for src, dst in layer:
            s = (src or "").strip()
            d = (dst or "").strip()
            if s and d and s not in merged:
                merged[s] = d
    pairs = list(merged.items())
    pairs.sort(key=lambda x: len(x[0]), reverse=True)
    return pairs


def _absorb_chunk_into_glossary_pairs(
    chunk_units: List[TextUnit],
    cleaned_map: Dict[str, str],
    glossary_pairs: List[Tuple[str, str]],
) -> List[Tuple[str, str]]:
    """
    Incrementally fold newly translated core database names from a finished Lead chunk
    into `glossary_pairs` so the very next Lead chunk/table immediately inherits them.
    Existing locked entries take precedence (never overwritten).
    """
    existing = {src for src, _ in glossary_pairs}
    added: List[Tuple[str, str]] = []
    for u in chunk_units:
        if u.field_name and u.field_name not in GLOSSARY_FIELD_NAMES:
            continue
        src = u.source.strip()
        dst = (cleaned_map.get(u.uid) or "").strip()
        if not src or not dst or src == dst or len(src) > 60 or "\n" in src:
            continue
        if src not in existing:
            existing.add(src)
            added.append((src, dst))
        # Also fold engine-prefix-stripped bare term (`Lv4 ゾンビ` -> `ゾンビ`, `✖ジュリア` -> `ジュリア`)
        bare_src = strip_engine_prefix(src)
        bare_dst = strip_engine_prefix_target(dst)
        if bare_src and bare_src != src and bare_dst and len(bare_src) >= 2 and bare_src not in existing:
            existing.add(bare_src)
            added.append((bare_src, bare_dst))
        # Also fold colon-prefixed skill/category bare suffix (`特能：チェインスペル` -> `チェインスペル`)
        m_src = re.match(r"^[^:：]{1,8}[:：](.+)$", src)
        m_dst = re.match(r"^[^:：]{1,8}[:：](.+)$", dst)
        if m_src and m_dst:
            sub_src = m_src.group(1).strip()
            sub_dst = m_dst.group(1).strip()
            if sub_src and sub_dst and len(sub_src) >= 2 and sub_src not in existing:
                existing.add(sub_src)
                added.append((sub_src, sub_dst))
    if not added:
        return glossary_pairs
    combined = list(glossary_pairs) + added
    combined.sort(key=lambda x: len(x[0]), reverse=True)
    return combined


def _load_glossary_pairs(workspace: GameWorkspace) -> List[Tuple[str, str]]:
    """Load (source, target) pairs from 02_extracted/glossary.json if available."""
    g_path = workspace.extracted_dir / "glossary.json"
    if not g_path.is_file():
        return []
    try:
        raw = json.loads(g_path.read_text(encoding="utf-8"))
        entries = raw if isinstance(raw, list) else (raw.get("entries") if isinstance(raw, dict) else [])
        pairs: List[Tuple[str, str]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or "").strip()
            dst = str(item.get("target") or item.get("translation") or "").strip()
            if src and dst:
                pairs.append((src, dst))
        pairs.sort(key=lambda x: len(x[0]), reverse=True)
        return pairs
    except Exception:
        return []


def _load_db_core_cache(workspace: GameWorkspace) -> Dict[str, Dict[str, str]]:
    path = workspace.extracted_dir / DB_CORE_CACHE_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_db_core_cache(workspace: GameWorkspace, cache: Dict[str, Dict[str, str]]) -> Path:
    path = workspace.extracted_dir / DB_CORE_CACHE_FILENAME
    workspace.extracted_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _is_full_lead_database_doc(doc: DocumentIR) -> bool:
    """Return True if this database doc should be translated 100% by Lead in Stage 1."""
    stem = doc.doc_id.removeprefix("db_").lower()
    if stem in CORE_DATABASE_STEMS:
        return True
    total_chars = sum(len(u.source) for u in doc.units)
    return len(doc.units) <= BULK_DB_SPLIT_THRESHOLD_UNITS and total_chars <= BULK_DB_SPLIT_THRESHOLD_CHARS


def _partition_database_units(doc: DocumentIR) -> Tuple[List[TextUnit], List[TextUnit]]:
    """Split a bulky database document into (core_name_units, bulk_description_units)."""
    core_units: List[TextUnit] = []
    bulk_units: List[TextUnit] = []
    for u in doc.units:
        if not u.field_name or u.field_name in GLOSSARY_FIELD_NAMES:
            core_units.append(u)
        else:
            bulk_units.append(u)
    return core_units, bulk_units


def _enrich_glossary_from_translated_database(workspace: GameWorkspace) -> int:
    _, _, count = export_workspace_glossary(workspace)
    build_workspace_term_graph(workspace)
    return count


def _write_document_units(workspace: GameWorkspace, doc: DocumentIR, translated_map: Dict[str, str]) -> Path:
    rebuilt_units: List[TextUnit] = []
    for u in doc.units:
        rebuilt_units.append(
            TextUnit(
                uid=u.uid,
                source=translated_map.get(u.uid, u.source),
                speaker=u.speaker,
                field_name=u.field_name,
                context=u.context,
                tokens=list(u.tokens),
                meta=dict(u.meta),
            )
        )
    out_doc = DocumentIR(
        doc_id=doc.doc_id,
        doc_kind=doc.doc_kind,
        rel_txt_path=doc.rel_txt_path,
        source_file=doc.source_file,
        encoding=doc.encoding,
        token_profile=doc.token_profile,
        units=rebuilt_units,
        markers=list(doc.markers),
    )
    t_path = workspace.translated_path(doc)
    atomic_write_text(t_path, format_anchored_text(out_doc, include_header=True), encoding="utf-8")
    return t_path


# ---------------------------------------------------------------------------
# Lead Model: Auto-Extract Work Style Guide (Dual-Quota Smart Sampling)
# ---------------------------------------------------------------------------

_GUIDE_DB_PRIORITY = {
    "actors": 0,
    "names": 0,
    "name": 0,
    "classes": 1,
    "system": 2,
    "mapinfos": 3,
    "skills": 4,
    "states": 5,
    "enemies": 6,
    "weapons": 7,
    "armors": 8,
    "items": 9,
}

_GUIDE_DB_CORE_NAME_FIELDS = {
    "name",
    "speaker_name",
    "nickname",
    "displayName",
    "display_name",
    "gameTitle",
    "currencyUnit",
    "elements",
    "skillTypes",
    "skill_types",
    "weaponTypes",
    "weapon_types",
    "armorTypes",
    "armor_types",
    "terms.basic",
    "terms.params",
    "terms.commands",
}

_H_SAMPLE_PENALTY_RE = re.compile(
    r"(脱がす|前褌|精液|白い精|お尻|ぬるぬる|ちんぽ|チンポ|おまんこ|オマンコ|セックス|射精|フェラ|愛液|乳首|秘部|秘所|秘裂|"
    r"絶頂|陰核|陰部|肉棒|ペニス|亀頭|膣内|中出し|びゅく|どくっ|あぁぁぁ|んんんっ|イクっ|勃起|勃っ|挿入|快感|喘ぎ|舐め|しゃぶ|"
    r"愛撫|潮吹|妊娠|調教|凌辱|痴漢|おっぱい|揉み|裸|下着|パンツ|腰を振|突き上|アソコ|性器|いやらしい|懐紙|蜜が)"
)

_DIALOGUE_HINT_RE = re.compile(
    r"(「|」|『|』|俺|僕|私|あたし|わし|あなた|お前|貴方|くん|ちゃん|さん|様|だよ|だね|です|ます|なの|！？|……)"
)
_NOISE_LINE_RE = re.compile(r"^[\s\-=_━─★☆■□◆◇●○\[\]【】0-9A-Za-z:/.,!?]+$")
_SPEAKER_PREFIX_STRIP_RE = re.compile(r"^(?:\\>)?【[^】]+】")
_CTRL_STRIP_RE = re.compile(r"\\[A-Za-z]+\[[^\]]*\]|\\>|\\!")
_PUNCT_SPACE_STRIP_RE = re.compile(r"[「」『』（）()…・。、！？!?―─ー\s　]+")
_PICEX_TAG_RE = re.compile(r"<PICEX[^>]*>")
_SPEAKER_LABEL_RE = re.compile(r"【([^】]+)】")


def _is_meaningful_sample_text(text: str) -> bool:
    s = text.strip()
    if len(s) < 2:
        return False
    if _NOISE_LINE_RE.match(s):
        return False
    if "改造" in s and "サポート" in s:
        return False
    return True


def _sample_database_quota(db_docs: List[DocumentIR], char_budget: int = 3800) -> str:
    """Sample compact worldbuilding anchors from database/ within an isolated char budget."""
    if not db_docs or char_budget <= 0:
        return ""

    ordered = sorted(
        db_docs,
        key=lambda d: (_GUIDE_DB_PRIORITY.get(d.doc_id.removeprefix("db_").lower(), 50), d.doc_id),
    )

    sections: List[str] = []
    used = 0

    for doc in ordered:
        if used >= char_budget:
            break
        stem = doc.doc_id.removeprefix("db_").lower()

        if stem == "actors":
            # Actors are highest value: include name + nickname + concise description/profile
            lines: List[str] = [f"--- {doc.rel_txt_path} (角色设定) ---"]
            doc_budget = min(1300, char_budget - used)
            doc_used = len(lines[0])
            for u in doc.units:
                fname = u.field_name or ""
                if fname and fname not in ("name", "nickname", "description", "profile"):
                    continue
                txt = " ".join(u.source.strip().splitlines())
                if not _is_meaningful_sample_text(txt):
                    continue
                if len(txt) > 90:
                    txt = txt[:90] + "…"
                line = f"[{fname or 'text'}] {txt}"
                if doc_used + len(line) + 1 > doc_budget:
                    break
                lines.append(line)
                doc_used += len(line) + 1
            if len(lines) > 1:
                block = "\n".join(lines)
                sections.append(block)
                used += len(block) + 2
            continue

        # Other database tables: collect deduplicated short canonical names only (skip verbose descriptions)
        per_table_cap = 35 if stem in ("classes", "system", "mapinfos") else 24
        terms: List[str] = []
        seen: set[str] = set()
        for u in doc.units:
            fname = u.field_name or ""
            if fname and fname not in _GUIDE_DB_CORE_NAME_FIELDS:
                continue
            txt = " ".join(u.source.strip().splitlines())
            if not _is_meaningful_sample_text(txt) or len(txt) > 36:
                continue
            if txt in seen:
                continue
            seen.add(txt)
            terms.append(txt)
            if len(terms) >= per_table_cap:
                break

        if not terms:
            continue

        header = f"--- {doc.rel_txt_path} (核心词名) ---"
        joined = " / ".join(terms)
        remain = char_budget - used - len(header) - 4
        if remain <= 20:
            break
        if len(joined) > remain:
            joined = joined[:remain].rsplit(" / ", 1)[0]
        if not joined:
            continue
        block = f"{header}\n{joined}"
        sections.append(block)
        used += len(block) + 2

    return "\n\n".join(sections)


def _effective_dialogue_body(text: str) -> str:
    """Strip inline speaker header, RPG control codes, quotes, punctuation and whitespace."""
    s = (text or "").strip()
    s = _SPEAKER_PREFIX_STRIP_RE.sub("", s)
    s = _CTRL_STRIP_RE.sub("", s)
    s = _PUNCT_SPACE_STRIP_RE.sub("", s)
    return s


def _score_dialogue_unit(unit: TextUnit) -> float:
    s = unit.source.strip()
    if not s or not _is_meaningful_sample_text(s):
        return -2.0
    body_len = len(_effective_dialogue_body(s))
    if body_len < 4:
        return -1.5
    score = 0.0
    if unit.speaker:
        score += 3.0
    if ("「" in s or "」" in s or "『" in s or "』" in s) and body_len >= 6:
        score += 3.0
    if _DIALOGUE_HINT_RE.search(s) and body_len >= 6:
        score += 2.0
    if 6 <= body_len <= 160:
        score += 1.0
    # Strongly penalize status/UI/plugin-tag lines (e.g. <PICEX100B>\n\}\A[0]\n\v[438]) without dialogue quotes
    if _UI_TAG_NOISE_RE.search(s) and ("「" not in s and "『" not in s):
        score -= 4.0
    # Deprioritize explicit H-scene fragments during Stage 0 style-guide sampling (prefer clean character dialogue & avoid API safety blocks)
    if _H_SAMPLE_PENALTY_RE.search(s):
        score -= 6.0
    return score


def _extract_core_actor_names(db_docs: List[DocumentIR], limit: int = 12) -> List[str]:
    """Extract top core character names from db_Actors or ADV db_names (stripping ✖ prefix, ignoring placeholders)."""
    names: List[str] = []
    seen: set[str] = set()
    skip_exact = {"主人公", "？？？", "???", "？？", "??", "カスタムマジック", "追加キャラ用確保"}
    for doc in db_docs:
        stem = doc.doc_id.removeprefix("db_").lower()
        if stem not in ("actors", "names", "name"):
            continue
        for u in doc.units:
            fname = u.field_name or ""
            if stem == "actors" and fname != "name":
                continue
            if stem in ("names", "name") and fname not in ("", "name", "speaker_name"):
                continue
            raw = strip_engine_prefix(u.source)
            if not raw or len(raw) < 2 or raw in skip_exact or "確保" in raw or "テスト" in raw:
                continue
            if not _is_meaningful_sample_text(raw):
                continue
            if raw not in seen:
                seen.add(raw)
                names.append(raw)
            if len(names) >= limit:
                return names
    return names


def _rank_protagonists_by_script_frequency(
    db_docs: List[DocumentIR],
    script_docs: List[DocumentIR],
    top_k: int = 5,
) -> List[str]:
    """Rank true protagonists by speaker-label frequency across all script documents."""
    actors = _extract_core_actor_names(db_docs, limit=40)
    if not actors:
        return []
    if not script_docs:
        return actors[:top_k]

    counts: Dict[str, int] = {a: 0 for a in actors}
    for doc in script_docs:
        for u in doc.units:
            spk = (u.speaker or "").strip()
            if spk:
                for a in actors:
                    if a in spk:
                        counts[a] += 1
            elif "【" in u.source:
                for m in _SPEAKER_LABEL_RE.finditer(u.source):
                    label = m.group(1)
                    for a in actors:
                        if a in label:
                            counts[a] += 1

    ranked = sorted(actors, key=lambda a: (-counts[a], actors.index(a)))
    if all(counts[a] == 0 for a in ranked):
        return actors[:top_k]
    return ranked[:top_k]


def _clean_encyclopedia_text(raw: str) -> str:
    txt = _PICEX_TAG_RE.sub("", raw or "")
    txt = _CTRL_STRIP_RE.sub("", txt)
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    return " ".join(lines).strip()


def _sample_encyclopedia_quota(script_docs: List[DocumentIR], char_budget: int = 1800) -> str:
    """
    Detect built-in character encyclopedia / archive / lore events (e.g. `アーカイブス`, `図鑑`, `人物紹介`)
    via document markers and extract atomic entries (title + continuation) deduplicated by character name.
    """
    if not script_docs or char_budget <= 0:
        return ""

    sections: List[str] = []
    used = 0

    for doc in script_docs:
        if used >= char_budget:
            break
        segments = _extract_common_event_segments(doc)
        if not segments:
            continue
        for ce_id, title, seg_units in segments:
            if used >= char_budget:
                break
            if not _ENCYCLOPEDIA_MARKER_RE.search(title):
                continue

            # Group into atomic character entries: <PICEX31B> title + following <PICEX32B> continuation; skip <PICEX33B> page numbers
            entries: List[str] = []
            seen_names: set[str] = set()
            cur_name = ""
            cur_parts: List[str] = []

            def _flush_entry() -> None:
                nonlocal cur_name, cur_parts
                if not cur_parts:
                    return
                merged = " ".join(cur_parts).strip()
                if len(merged) > 220:
                    merged = merged[:220] + "…"
                if cur_name and cur_name in seen_names:
                    cur_name = ""
                    cur_parts = []
                    return
                if cur_name:
                    seen_names.add(cur_name)
                if merged:
                    entries.append(merged)
                cur_name = ""
                cur_parts = []

            for u in seg_units:
                raw = (u.source or "").strip()
                if not raw:
                    continue
                if "<PICEX33B>" in raw:
                    continue
                cleaned = _clean_encyclopedia_text(raw)
                if not cleaned or not _is_meaningful_sample_text(cleaned):
                    continue
                # Extract first non-empty line AFTER stripping <PICEX..> tags (in VX Ace, <PICEX31B> often occupies line 1 alone)
                raw_no_tags = _CTRL_STRIP_RE.sub("", _PICEX_TAG_RE.sub("", raw))
                non_empty_lines = [ln.strip() for ln in raw_no_tags.splitlines() if ln.strip()]
                first_line = non_empty_lines[0] if non_empty_lines else cleaned

                if "<PICEX31B>" in raw:
                    _flush_entry()
                    cur_name = first_line[:30].strip()
                    cur_parts = [cleaned]
                elif "<PICEX32B>" in raw:
                    if cur_parts:
                        cur_parts.append(cleaned)
                    else:
                        cur_parts = [cleaned]
                else:
                    if _UI_TAG_NOISE_RE.search(raw) and len(cleaned) < 20:
                        continue
                    _flush_entry()
                    cur_name = first_line.split("：", 1)[0].split(":", 1)[0][:30].strip()
                    cur_parts = [cleaned]
            _flush_entry()

            # Skip pure menu-button archives (e.g. `【アイテム図鑑】`, `【人物図鑑】`, `【終了】`)
            if entries:
                menu_like = sum(1 for e in entries if e.startswith("【") and e.endswith("】") and len(e) <= 16)
                if menu_like / len(entries) >= 0.6:
                    continue

            if not entries:
                continue

            header = f"--- {doc.rel_txt_path} ({ce_id}: {title} · 内置图鉴/档案) ---"
            lines: List[str] = [header]
            seg_used = len(header) + 1
            for ent in entries:
                if used + seg_used + len(ent) + 2 > char_budget:
                    break
                lines.append(ent)
                seg_used += len(ent) + 1
            if len(lines) > 1:
                block = "\n".join(lines)
                sections.append(block)
                used += len(block) + 2

    return "\n\n".join(sections)


def _select_pilot_candidates(
    script_docs: List[DocumentIR],
    *,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    max_units: int = 12,
    max_candidates: int = 2,
    core_actor_names: Optional[List[str]] = None,
    top_protagonists: Optional[List[str]] = None,
    min_unique_ratio: float = 0.85,
) -> List[Tuple[DocumentIR, int, int, List[TextUnit]]]:
    r"""
    Score script chunks by dialogue quality and return Top-K representative candidates
    `(doc, chunk_index, chunk_total, sample_units)`:
      - Respects CommonEvent & Map event boundaries (never bleeds across unrelated events)
      - Rejects repetitive branch blocks (`unique_ratio < 0.85`, e.g. 3x repeated NPC warning)
      - Penalizes `<PICEX>` / `\A[]` / `\v[]` UI code noise
      - Tiered protagonist weighting: Top-5 protagonists (3.0/each) vs secondary actors (0.6/each)
      - Prefers candidates containing >= 2 Top-5 protagonists (falls back only if none exist)
    """
    actors = list(core_actor_names or [])
    protags = list(top_protagonists or actors[:5])
    protag_set = set(protags)
    secondary = [a for a in actors if a not in protag_set]

    preferred: List[Tuple[float, str, int, DocumentIR, int, List[TextUnit]]] = []
    passed: List[Tuple[float, str, int, DocumentIR, int, List[TextUnit]]] = []
    fallback_all: List[Tuple[float, str, int, DocumentIR, int, List[TextUnit]]] = []

    for doc in script_docs:
        if not doc.units:
            continue
        event_chunks = _chunk_units_event_aware(doc, max_chars=chunk_chars)
        total = len(event_chunks)

        # Map event boundary uids (so a MapXXX pilot sample also stops before an unrelated Map event if >=6 units)
        map_event_starts: set[str] = set()
        if doc.markers and not any(_COMMON_EVENT_MARKER_RE.search(m.text or "") for m in doc.markers):
            for m in doc.markers:
                if m.before_uid and _MAP_EVENT_MARKER_RE.search(m.text or ""):
                    map_event_starts.add(m.before_uid)

        for c_idx, (chunk_units, _ev_group) in enumerate(event_chunks, start=1):
            sample = chunk_units[: min(max_units, len(chunk_units))]
            if map_event_starts and len(sample) > 6:
                trimmed: List[TextUnit] = []
                for idx_u, u in enumerate(sample):
                    if idx_u >= 6 and u.uid in map_event_starts:
                        break
                    trimmed.append(u)
                sample = trimmed
            if not sample:
                continue

            norm_lines = [u.source.strip() for u in sample if u.source.strip()]
            unique_ratio = (len(set(norm_lines)) / len(norm_lines)) if norm_lines else 0.0
            avg_score = sum(_score_dialogue_unit(u) for u in sample) / max(1, len(sample))
            quote_cnt = sum(1 for u in sample if ("「" in u.source or "『" in u.source or u.speaker))
            noise_cnt = sum(
                1
                for u in sample
                if _UI_TAG_NOISE_RE.search(u.source) and ("「" not in u.source and "『" not in u.source)
            )
            avg_len = sum(len(u.source.strip()) for u in sample) / max(1, len(sample))
            len_bonus = min(1.5, len(sample) * 0.15) + (1.2 if avg_len >= 20 else 0.0)

            joined_sample = "\n".join((u.speaker or "") + u.source for u in sample)
            protag_hits = sum(1 for a in protags if a in joined_sample) if protags else 0
            secondary_hits = sum(1 for a in secondary if a in joined_sample) if secondary else 0
            actor_bonus = protag_hits * 3.0 + secondary_hits * 0.6

            total_score = (
                avg_score
                + min(3.5, quote_cnt * 0.45)
                + len_bonus
                + actor_bonus
                - noise_cnt * 1.5
            )
            entry = (total_score, doc.doc_id, c_idx, doc, total, sample)
            fallback_all.append(entry)
            if unique_ratio >= min_unique_ratio:
                passed.append(entry)
                if protag_hits >= 2:
                    preferred.append(entry)

    pool = preferred if preferred else (passed if passed else fallback_all)
    pool.sort(key=lambda x: (-x[0], x[1], x[2]))
    picked: List[Tuple[DocumentIR, int, int, List[TextUnit]]] = []
    seen_keys: set[Tuple[str, int]] = set()
    for _score, doc_id, c_idx, doc, total, sample in pool:
        if (doc_id, c_idx) in seen_keys:
            continue
        seen_keys.add((doc_id, c_idx))
        picked.append((doc, c_idx, total, sample))
        if len(picked) >= max_candidates:
            break
    return picked


def _sample_scripts_quota(
    script_docs: List[DocumentIR],
    char_budget: int = 6200,
    *,
    core_actor_names: Optional[List[str]] = None,
) -> str:
    """
    Sample high-dialogue-density script windows across multiple files/events
    within an isolated char budget so scripts are never crowded out by database/.
    Applies greedy core-actor coverage weighting and down-weights generic unnamed NPCs.
    """
    if not script_docs or char_budget <= 0:
        return ""

    actors = list(core_actor_names or [])
    window_size = 16
    candidates: List[Tuple[float, str, int, DocumentIR, List[TextUnit], set[str]]] = []

    for doc in script_docs:
        n = len(doc.units)
        if n == 0:
            continue
        if n <= window_size:
            starts = [0]
        else:
            max_windows = 24 if n > 400 else 6
            step = max(window_size, (n - window_size) // max(1, max_windows - 1))
            starts = list(range(0, n, step))[:max_windows]

        for st in starts:
            seg = doc.units[st : st + window_size]
            if len(seg) < 2 and n >= 4:
                continue
            effective_cnt = sum(1 for u in seg if len(_effective_dialogue_body(u.source)) >= 6)
            if (effective_cnt / max(1, len(seg))) < 0.4:
                continue
            avg_score = sum(_score_dialogue_unit(u) for u in seg) / max(1, len(seg))
            quote_cnt = sum(
                1
                for u in seg
                if (("「" in u.source or "『" in u.source or u.speaker) and len(_effective_dialogue_body(u.source)) >= 6)
            )
            generic_npc_cnt = sum(1 for u in seg if _GENERIC_NPC_SPEAKER_RE.search(u.source))
            seg_text = "\n".join((u.speaker or "") + u.source for u in seg)
            hit_actors = {a for a in actors if a in seg_text} if actors else set()
            h_penalty = -100.0 if _H_SAMPLE_PENALTY_RE.search(seg_text) else 0.0
            base_score = avg_score + min(3.0, quote_cnt * 0.35) - min(2.0, generic_npc_cnt * 0.25) + h_penalty
            candidates.append((base_score, doc.doc_id, st, doc, seg, hit_actors))

    sections: List[str] = []
    used = 0
    per_doc_picked: Dict[str, int] = {}
    covered_actors: set[str] = set()
    remaining = list(candidates)

    while remaining and used < char_budget:
        best_idx = -1
        best_eff_score = -1e9
        for idx, (base_score, doc_id, st, doc, _seg, hit_actors) in enumerate(remaining):
            doc_limit = 3 if len(doc.units) >= 500 else 1
            if per_doc_picked.get(doc_id, 0) >= doc_limit:
                continue
            new_actors = len(hit_actors - covered_actors)
            eff = base_score + new_actors * 2.2 + len(hit_actors) * 0.35
            if eff > best_eff_score:
                best_eff_score = eff
                best_idx = idx
        if best_idx < 0:
            break

        _base, doc_id, st, doc, seg, hit_actors = remaining.pop(best_idx)

        header = f"--- {doc.rel_txt_path} (片段 #{st + 1}~#{st + len(seg)}) ---"
        lines: List[str] = [header]
        seg_used = len(header) + 1
        for u in seg:
            spk = f"【{u.speaker}】" if u.speaker else (f"[{u.field_name}]" if u.field_name else "")
            txt = " ".join(u.source.strip().splitlines())
            if not txt:
                continue
            if len(txt) > 160:
                txt = txt[:160] + "…"
            line = f"{spk}{txt}"
            if used + seg_used + len(line) + 2 > char_budget:
                break
            lines.append(line)
            seg_used += len(line) + 1

        if len(lines) > 1:
            block = "\n".join(lines)
            sections.append(block)
            used += len(block) + 2
            per_doc_picked[doc_id] = per_doc_picked.get(doc_id, 0) + 1
            covered_actors |= hit_actors

    return "\n\n".join(sections)


def build_work_style_guide_prompts(
    workspace: GameWorkspace,
    *,
    global_guide_text: str = "",
    target_lang: str = "简体中文",
    db_char_budget: int = 3800,
    script_char_budget: int = 6200,
) -> Tuple[str, str, Dict[str, int]]:
    """
    Build (sys_prompt, user_prompt, stats) for Lead model Work Style Guide extraction
    using isolated quotas:
      1. Database setting anchors (`Actors` + short canonical names)
      2. Built-in character archive / encyclopedia events (when present, highest authority)
      3. High-dialogue-density scripts weighted by core `Actors` coverage
    """
    manifest = workspace.load_manifest()
    docs = workspace.load_all_document_maps()
    db_docs = [d for d in docs if d.doc_kind == "database"]
    script_docs = [d for d in docs if d.doc_kind != "database"]

    eff_db_budget = db_char_budget if db_docs else 0
    eff_script_total = script_char_budget + (min(2000, db_char_budget) if not db_docs else 0)
    core_actors = _extract_core_actor_names(db_docs, limit=12)

    db_sample = _sample_database_quota(db_docs, char_budget=eff_db_budget)
    encyclopedia_budget = min(2600, (eff_script_total * 2) // 5) if script_docs else 0
    encyclopedia_sample = _sample_encyclopedia_quota(script_docs, char_budget=encyclopedia_budget)
    dialogue_budget = max(1000, eff_script_total - len(encyclopedia_sample))
    script_sample = _sample_scripts_quota(
        script_docs,
        char_budget=dialogue_budget,
        core_actor_names=core_actors,
    )

    sys_prompt = (
        f"你是资深游戏本地化领航总监。请根据下方「设定锚点抽样（Database）」"
        f"{'、「内置人物图鉴/档案抽样」' if encyclopedia_sample else ''}与「剧情对白抽样（Scripts）」，"
        f"为《{manifest.project_name}》提炼一份精炼、可直接指导批翻的「作品翻译规范」（目标语言：{target_lang}，总字数尽量控制在 2,000 字以内）。\n"
        "请严格按照以下 Markdown 结构输出：\n"
        "## 一、作品背景与基调\n"
        "## 二、主要角色性格与口吻把控（优先聚焦入队主役与关键反派，标题请采用 `### 日文名（中文译名 / 身份）` 格式，次要路人可略写或不写）\n"
        "## 三、核心称谓矩阵（使用多列表格：说话人 \\ 称呼对象，或三列表：说话人 | 称呼对象 | 称谓/译法）\n"
        "## 四、高优先级叙事专名（仅限 10~25 条核心人名/昵称/短名/神明/势力/关键地名，必须使用标准三列 Markdown 表格：`| 日文 | 中文译名 | 备注 |`，禁止使用编号列表或项目符号）\n"
        "严格要求：\n"
        "1. 不要重复通用标点、锚点或控制符规则（那些已由全局规范承担），只提炼本作品专属内容。\n"
        "2. 严禁臆造抽样中未出现的自称或人设（例如不得把其他角色说的话张冠李戴）；信息不足的角色直接标注「待正片补充」。\n"
        "3. 【禁止输出全量数据库词表】道具、武器、防具、技能、状态、怪物列表将由后续 Stage 1 领航数据库锁词统一产出，第四节严禁罗列这些词条；"
        "严禁输出斜杠合并缩写（如 `赤/青/黄/黒`、`20/40/60`）、带具体数额的台词片段（如 `100万ゴールド`）或与中文零歧义同形的常见词（如 `攻撃→攻击`、`神殿→神殿`、`神界→神界`、`魔界→魔界`、`学園→学园`）。\n"
        "4. 【严禁假名残留与译名自洽】所有中文译名（含正文、第三节与第四节）严禁残留日文假名（如不可出现 `基尔シュ二世`）；"
        "正文首次提及核心角色/专名请使用 `日文（中文译名）` 或统一中文译名，且全篇同一人名/专名必须与第四节完全一致。"
    )

    user_parts: List[str] = []
    if global_guide_text.strip():
        user_parts.append("【已有全局规范参考（无需重复）】\n" + global_guide_text.strip())
    if db_sample:
        user_parts.append("【一、设定锚点抽样（Database 核心角色与词名）】\n" + db_sample)
    if encyclopedia_sample:
        user_parts.append("【二、内置人物图鉴/档案抽样（最高设定权威）】\n" + encyclopedia_sample)
    if script_sample:
        sec_no = "三" if encyclopedia_sample else "二"
        user_parts.append(f"【{sec_no}、剧情对白抽样（Scripts 高对话密度片段）】\n" + script_sample)

    user_prompt = "\n\n".join(user_parts)
    stats = {
        "db_chars": len(db_sample),
        "encyclopedia_chars": len(encyclopedia_sample),
        "script_chars": len(script_sample),
        "sys_chars": len(sys_prompt),
        "user_chars": len(user_prompt),
    }
    return sys_prompt, user_prompt, stats


def extract_work_style_guide(
    workspace: GameWorkspace,
    lead_translator_fn: TranslatorFn,
    *,
    global_guide_text: str = "",
    target_lang: str = "简体中文",
) -> str:
    """
    Sample database + script excerpts from workspace using dual isolated quotas
    and ask the Lead model to draft a structured Work Style Guide.
    """
    sys_prompt, user_prompt, _ = build_work_style_guide_prompts(
        workspace,
        global_guide_text=global_guide_text,
        target_lang=target_lang,
    )
    return _strip_markdown_fence(lead_translator_fn(sys_prompt, user_prompt)).strip()


# ---------------------------------------------------------------------------
# Post-Translation Dual-Model Proofread (Main Critiques -> Lead Reviews -> Write)
# ---------------------------------------------------------------------------

def _format_context_window(
    doc: DocumentIR,
    translated_map: Dict[str, str],
    target_idx: int,
    window: int = PROOFREAD_CONTEXT_WINDOW,
) -> str:
    start = max(0, target_idx - window)
    end = min(len(doc.units), target_idx + window + 1)
    lines: List[str] = []
    for i in range(start, end):
        u = doc.units[i]
        mark = ">>>" if i == target_idx else "   "
        spk = f"【{u.speaker}】" if u.speaker else ""
        fld_note = f"（字段:{u.field_name}）" if (not u.speaker and u.field_name) else ""
        tr = translated_map.get(u.uid, "")
        lines.append(f"{mark} [#{u.uid}] {spk}{fld_note}原文：{u.source}")
        lines.append(f"    [#{u.uid}] {spk}现译：{tr}")
    return "\n".join(lines)


DATABASE_PROOFREAD_BATCH_SIZE = 100

DATABASE_PROOFREAD_CRITIQUE_PROMPT_TEMPLATE = (
    "你是游戏数据库（道具/技能/UI/状态/系统表）专项质检员（目标语言：{target_lang}）。\n"
    "数据库词条极短且强调功能准确与前后一致，**严禁做文学润色或花哨改写**。\n\n"
    "【仅排查以下 4 类硬伤（除此之外一律放行）】\n"
    "1. 角色名与核心专名是否与【本批命中权威术语表】或作品设定一致；\n"
    "2. 同词根 / 同系列道具、技能、状态译名是否前后统一——**若报出此类分裂，`issue` 中必须明确引用对照条目及译法**（如：`同系列分裂：[#D1:0003] 译作「人偶」，此处译作「玩偶」`），以便终审直接裁决；\n"
    "3. 是否存在明显误译、反义、漏译或与角色名撞车；\n"
    "4. 是否存在生硬的日文汉字直抄（如「早业」「骂倒」）或假名残留。\n\n"
    "【严禁上报（一律放行）】\n"
    "- 已经准确简洁的标准译名（如「火焰」「皮甲+1」「回复药」），禁止嫌普通而改得花哨；\n"
    "- 原文前缀/后缀标记（如 `[GEM]`、`[特性]`、`[捕获]`、`★`、`+1/+3`、`Lv1`、`（上）/（下）`、`×`）必须与原文保持严格一致，禁止擅自删改；\n"
    "- 禁止破坏控制符、占位符、换行与字段结构。\n\n"
    "要求：\n"
    "1. 宁缺毋滥；若无上述硬伤，直接返回空数组 `[]`。\n"
    '2. 严格只输出 JSON 数组，每项格式：`{"uid": "D1:0001（必须与原文 [#...] 内编号完全一致，含多文档前缀如 D1: 时原样保留）", "issue": "硬伤类别与简短原因（同系列分裂需附对照条目引用）", "suggested": "完整建议译文（去掉 [#...] 锚点，严格保留所有前后缀标记与控制符）"}`。'
)

DATABASE_PROOFREAD_REVIEW_PROMPT_TEMPLATE = (
    "你是游戏数据库领航审校官（终审官，目标语言：{target_lang}）。请对照原文、字段类型（`字段:name/description`）、作品设定与权威术语表，对数据库质检意见做保守裁决。\n"
    "裁决铁律：\n"
    "1. **严防过度润色**：若现译已准确简洁，仅因质检员想改得更华丽/书面而提出修改，**必须判定 `reject` 且 `final_text` 为空字符串**。\n"
    "2. **术语与同系列统一优先**：若确实存在角色名/核心专名冲突、同系列道具技能译名分裂（特别是挑刺理由中已附带同系列对照条目证据时）、明显误译、假名残留或日文汉字直抄，判定 `accept` 或 `revise`；并结合字段类型把握篇幅（`name` 力求简洁直观，`description` 保持通顺准确）。\n"
    "3. **符号与结构红线**：`final_text` 必须严格保留原文的 `[GEM]`、`[特性]`、`[捕获]`、`★`、`+1`、`Lv1`、`（上）/（下）`、`×` 等前后缀标记、换行与所有控制符。\n"
    "4. 严格只输出 JSON 数组，每项格式：\n"
    '   `{"uid": "D1:0001（必须与待审条目 [#...] 内编号完全一致，含 D1: 等前缀时原样保留）", "decision": "accept|revise|reject", "final_text": "最终完整定稿正文（reject 时必须为空字符串）", "reason": "简短理由"}`'
)

_DB_JUNK_PLACEHOLDER_RE = re.compile(
    r"^(?:[-=_*─━■□●○◆◇★☆~～・·/\\|+#\s]+|"
    r"(?:map|ev|event|test|debug|dummy|tmp|temp|none|null|sample|unused|reserve|空白|予備)[_\-\s]*\d*|"
    r"([ぁ-んァ-ヶ])\1{2,}|てすと|テスト)$",
    flags=re.IGNORECASE,
)
_DB_BRACKET_TAG_RE = re.compile(r"(?<!\\[A-Za-z])\[([^\[\]\r\n]{1,14})\]")
_DB_SYMBOL_GUARD_RES: List[Tuple[str, re.Pattern]] = [
    ("等级/强化标记", re.compile(r"(?<!\w)(?:Lv\.?\s*\d+|\+\d+)", flags=re.IGNORECASE)),
    ("分卷/方位括号", re.compile(r"[（(][上中下前后左右][）)]")),
    ("特殊星标/乘号", re.compile(r"[★☆×]")),
]
_HALFWIDTH_KANA_RE = re.compile(r"[\uff66-\uff9f]")


def _db_is_junk_unit(source: str) -> bool:
    """Return True if a database entry is an internal divider/placeholder that needs no proofreading."""
    s = str(source or "").strip()
    if not s:
        return True
    # Divider-wrapped labels like ---分隔符--- or ===武器===
    if re.fullmatch(r"[-=─━_*]{2,}.*?[-=─━_*]{2,}", s):
        return True
    return bool(_DB_JUNK_PLACEHOLDER_RE.fullmatch(s))


def _db_deterministic_hard_checks(
    units: List[TextUnit],
    cleaned_map: Dict[str, str],
    glossary_pairs: List[Tuple[str, str]],
) -> Tuple[List[Dict[str, Any]], List[TextUnit]]:
    """
    Layer 1 (0-Token) deterministic database proofread guard:
      1. Skip internal junk/placeholder rows (---分隔符---, MAP001, test1, ああああ, etc.).
      2. Prefix/suffix structural marker guard ([GEM], [特性], ★, +1/+3, Lv1, （上）/（下）, ×).
      3. NFKC normalized consistency check against core glossary (catches half-width katakana).
    Returns (deterministic_flags, non_junk_units_for_llm).
    """
    nfkc_glossary: List[Tuple[str, str, str]] = []
    seen_k: set[str] = set()
    for src_term, dst_term in glossary_pairs or []:
        s_clean = str(src_term or "").strip()
        d_clean = str(dst_term or "").strip()
        if not s_clean or not d_clean:
            continue
        k_nfkc = unicodedata.normalize("NFKC", s_clean)
        if len(k_nfkc) < 2 or k_nfkc in seen_k:
            continue
        seen_k.add(k_nfkc)
        nfkc_glossary.append((k_nfkc, s_clean, d_clean))
    nfkc_glossary.sort(key=lambda x: len(x[0]), reverse=True)

    flags: List[Dict[str, Any]] = []
    candidates: List[TextUnit] = []

    for u in units:
        if _db_is_junk_unit(u.source):
            continue
        candidates.append(u)
        src = u.source
        tr = cleaned_map.get(u.uid, "")
        tr_nfkc = unicodedata.normalize("NFKC", tr)
        reasons: List[str] = []

        # 1. Square-bracket tag guard: [GEM], [特性], [捕获], etc.
        src_brackets = _DB_BRACKET_TAG_RE.findall(src)
        if src_brackets:
            tr_brackets = _DB_BRACKET_TAG_RE.findall(tr)
            if len(tr_brackets) < len(src_brackets):
                reasons.append(f"前缀/标签 `[{' / '.join(src_brackets)}]` 数量与原文不一致")
            else:
                for tag in src_brackets:
                    # Pure ASCII/numeric tags like [GEM], [HP] must stay exact
                    if re.fullmatch(r"[A-Za-z0-9_+\-]+", tag) and f"[{tag}]" not in tr_nfkc:
                        reasons.append(f"英文/编号标记 `[{tag}]` 在译文中缺失或被改写")

        # 2. Symbol / rank / level / part marker guard
        for label, pat in _DB_SYMBOL_GUARD_RES:
            for m in pat.finditer(src):
                tok = m.group(0)
                tok_nfkc = unicodedata.normalize("NFKC", tok)
                if tok not in tr and tok_nfkc not in tr_nfkc:
                    reasons.append(f"{label} `{tok}` 在译文中缺失或变形")

        # 3. NFKC normalized glossary check (specifically targets half-width katakana or full/half mismatch)
        if _HALFWIDTH_KANA_RE.search(src) and nfkc_glossary:
            src_nfkc = unicodedata.normalize("NFKC", src)
            for k_nfkc, orig_src, dst_term in nfkc_glossary:
                if k_nfkc in src_nfkc and dst_term not in tr:
                    reasons.append(
                        f"NFKC 归一化命中核心词库「{orig_src} => {dst_term}」（半角假名漏翻/不一致），但译文未体现「{dst_term}」"
                    )
                    break

        if reasons:
            flags.append(
                {
                    "uid": u.uid,
                    "issue": "[代码硬检] " + "；".join(reasons),
                    "suggested": "",
                    "deterministic": True,
                }
            )

    return flags, candidates


def _script_deterministic_hard_checks(
    units: List[TextUnit],
    cleaned_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """
    Layer 1 (0-Token) deterministic hard-check for script units during Stage 4 proofread:
      1. Residual Japanese Hiragana / Katakana (including isolated `っ`/`ッ` and `ー`).
      2. Hallucinated Markdown image/link or raw URL absent from source.
      3. Duplicate leading `【speaker】` prefix on units that already carry `unit.speaker`.
      4. Unexpected newline in translation when source is single-line.
    """
    flags: List[Dict[str, Any]] = []
    for u in units:
        tr = cleaned_map.get(u.uid, "")
        if not tr:
            continue
        reasons: List[str] = []

        if u.speaker and _LEADING_SPEAKER_TAG_RE.match(tr.lstrip()):
            reasons.append("译文正文开头重复携带【说话人】标签")

        if "\n" not in u.source and "\n" in tr:
            reasons.append("单行原文对应译文出现异常换行/双行污染")

        if MARKDOWN_URL_POLLUTION_RE.search(tr) and not MARKDOWN_URL_POLLUTION_RE.search(u.source):
            reasons.append("译文包含原文不存在的 Markdown/URL 幻觉污染")

        body_for_kana = _LEADING_SPEAKER_TAG_RE.sub("", tr.lstrip()) if u.speaker else tr
        kana_hits = RESIDUAL_KANA_RE.findall(body_for_kana)
        if kana_hits:
            sample = list(dict.fromkeys(kana_hits))[:5]
            reasons.append(f"译文正文残留日文假名/长音/促音：{sample}")

        if reasons:
            flags.append(
                {
                    "uid": u.uid,
                    "issue": "[代码硬检] " + "；".join(reasons),
                    "suggested": "",
                    "deterministic": True,
                }
            )
    return flags


def _build_proofread_chunks_for_doc(
    doc: DocumentIR,
    checkpoint: FlywheelCheckpoint,
    *,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
) -> List[Tuple[str, List[TextUnit]]]:
    """
    Build proofread chunk list aligned 1-to-1 with FlywheelCheckpoint chunk keys when available,
    so the UI chunk matrix reflects live proofread status per cell.
    Falls back to event-aware chunking if no checkpoint entries exist for this doc.
    """
    unit_by_uid = {u.uid: u for u in doc.units}
    is_db = doc.doc_kind == "database"
    cp_entries = [
        v
        for v in checkpoint.data.get("chunks", {}).values()
        if isinstance(v, dict)
        and v.get("doc_id") == doc.doc_id
        and (is_db or "__core#" not in str(v.get("chunk_key") or ""))
    ]
    if cp_entries:
        cp_entries.sort(
            key=lambda x: (
                0 if "__core#" in str(x.get("chunk_key") or "") else 1,
                int(x.get("chunk_index") or 0),
            )
        )
        aligned: List[Tuple[str, List[TextUnit]]] = []
        covered: set[str] = set()
        for entry in cp_entries:
            ck = str(entry.get("chunk_key") or "")
            uids = [
                str(uid)
                for uid in (entry.get("uids") or [])
                if str(uid) in unit_by_uid and str(uid) not in covered
            ]
            if ck and uids:
                aligned.append((ck, [unit_by_uid[uid] for uid in uids]))
                covered.update(uids)
        if aligned:
            remaining = [u for u in doc.units if u.uid not in covered]
            if remaining:
                # Some units (e.g. pre-locked via db_core_translated.json cache or glossary)
                # may not appear in checkpoint chunk uid lists. Keep all existing checkpoint
                # chunk keys intact so proofread_status writes back to the real UI matrix cells.
                if is_db:
                    target_idx = len(aligned) - 1
                    for idx in range(len(aligned) - 1, -1, -1):
                        if "__core#" in aligned[idx][0]:
                            target_idx = idx
                            break
                    t_ck, t_units = aligned[target_idx]
                    merged_uids = {u.uid for u in t_units} | {u.uid for u in remaining}
                    aligned[target_idx] = (t_ck, [u for u in doc.units if u.uid in merged_uids])
                else:
                    extra_raw = _chunk_units(remaining, max_chars=chunk_chars)
                    base_idx = len(aligned)
                    for offset, extra_u in enumerate(extra_raw, start=1):
                        aligned.append((make_chunk_key(doc.doc_id, base_idx + offset), extra_u))
            return aligned

    raw_chunks = _chunk_units_event_aware(doc, max_chars=chunk_chars)
    return [(make_chunk_key(doc.doc_id, idx), ch[0]) for idx, ch in enumerate(raw_chunks, start=1)]


def run_proofread(
    workspace: GameWorkspace,
    *,
    main_translator_fn: TranslatorFn,
    lead_translator_fn: TranslatorFn,
    selected_doc_ids: Optional[List[str]] = None,
    style_guide_text: str = "",
    target_lang: str = "简体中文",
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    concurrency: int = 1,
    include_database: bool = False,
    scope: Optional[str] = None,
    resume: bool = True,
    pause_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    checkpoint: Optional[FlywheelCheckpoint] = None,
) -> Dict[str, Any]:
    """
    Concurrent, checkpointed two-stage proofread:
      1. For `script` docs: Critique model scans chunks with 1-hop matched glossary terms.
         For `database` docs: Two-layer specialized pipeline — Layer 1 (0-Token deterministic
         prefix/suffix + NFKC glossary + junk filter) + Layer 2 (80~120-unit batch LLM critique
         with minimalist 4-hard-flaw database prompt).
      2. Lead model reviews flagged items WITH surrounding context (+/- 3 units) in concurrent batches
         and decides accept / revise / reject (mandatory Lead review).
      3. Only Lead-approved revisions that pass control-token & encoding guards are written
         back to 04_translated/ and recorded into FlywheelCheckpoint. If any database doc is
         revised, 03_glossary.json & term graph are automatically refreshed.
      4. Supports cooperative smooth pause (`pause_event`) and chunk-level resume (`resume=True`).
    """
    manifest = workspace.load_manifest()
    all_docs = workspace.load_all_document_maps()
    selected_set = set(selected_doc_ids) if selected_doc_ids else None
    docs = [d for d in all_docs if (selected_set is None or d.doc_id in selected_set)]
    eff_scope = str(scope or "").strip().lower()
    if eff_scope == "database":
        docs = [d for d in docs if d.doc_kind == "database"]
    elif eff_scope == "script":
        docs = [d for d in docs if d.doc_kind != "database"]
    elif eff_scope == "all":
        pass
    else:
        # Backward-compatible default: skip database docs whenever script docs are present
        if not include_database and any(d.doc_kind != "database" for d in docs):
            docs = [d for d in docs if d.doc_kind != "database"]
        eff_scope = "all" if include_database else "script"

    eff_conc = max(1, min(MAX_CONCURRENCY, int(concurrency or 1)))
    glossary_pairs = _load_glossary_pairs(workspace)
    term_graph = load_workspace_term_graph(workspace)
    checkpoint = checkpoint if checkpoint is not None else FlywheelCheckpoint.load(workspace)
    checkpoint.reset_stale_proofread_checking()

    cleaned_guide = build_proofread_style_guide(style_guide_text.strip()) if style_guide_text.strip() else ""
    base_critique_sys = (
        f"你是游戏本地化硬伤质检员。请对照原文、作品人设与权威术语表，**仅排查必须修改的硬性错误**（目标语言：{target_lang}）：\n"
        "【必须上报（仅限以下 6 类）】\n"
        "1. 明显错译、漏译、主语/施受关系颠倒、语义反转或严重病句；\n"
        "2. 专名、称谓或核心术语与【本批命中权威术语表】冲突（仅当原文确为该词条语境时适用，禁止把战斗技能名机械硬套进普通旁白）；\n"
        "3. 角色自称或核心人设明显串台；\n"
        "4. 译文残留日文假名、日文生僻汉字（如「膣」「乳首」「隷属」）或控制符/占位符损坏；\n"
        "5. 台词引号内用动作词冒充拟声词（如引号内出现「舔舔」「含住」）；\n"
        "6. 严重机翻腔导致无法正常阅读。\n\n"
        "【严禁上报（一律放行）】\n"
        "- 现译已经自然通顺，仅存在同义词或语气词偏好差异（如「呢/啊/呐」「怎么了/什么事」「很/挺」）；\n"
        "- 轻喘气音细节差异（如「呼啊」与「哈啊」），除非出现假名残留或明显违和；\n"
        "- 旁白、系统菜单或选项中的「胸部」「阴道内」「心头一紧」等正常书面描写；\n"
        "- 禁止擅自补全原文不存在的闭合引号 `」`/`』`，禁止合并或删减原文行数。\n\n"
        "要求：\n"
        "1. 宁缺毋滥；若无上述硬性错误，直接返回空数组 `[]`。\n"
        '2. 严格只输出 JSON 数组，每项格式：`{"uid": "0001", "issue": "硬伤类型与简短原因", "suggested": "完整建议译文（仅去掉 [#xxxx] 锚点；必须完整保留整条所有行、控制符如 \\\\V[n]/\\\\t[n]/if(s[n])、缩进、换行与 \\\\>【角色名】 标签，严禁输出 [choice_x] 等内部字段名）"}`。'
    )
    if cleaned_guide:
        base_critique_sys += "\n\n【作品人设与口吻参考】\n" + cleaned_guide

    base_review_sys = (
        f"你是游戏本地化领航审校官（终审官），请结合上下文、原文、作品人设与术语表，对质检员提出的修改意见做保守裁决（目标语言：{target_lang}）。\n"
        "裁决铁律：\n"
        "1. **严格区分 `reject` 与 `accept`**：只要认为现译已经准确通顺、无需修改（包括质检员意见属于同义替换、主观润色偏好、过度改写或误套规则），"
        '**必须判定为 `"decision": "reject"` 且 `"final_text": ""`**；**严禁**在无需改动时输出 `accept`！\n'
        "2. **严防反向劣化**：禁止采纳把旁白「心头一紧」改「咯噔」、把旁白/选项「胸部」强改「胸」、或把战斗术语机械套进普通叙事的意见。\n"
        "3. **结构完整性红线**：若判定为 `accept` 或 `revise`，`final_text` 必须包含该条目的**全部行**（严禁只输出修改的那一行而丢掉其余行），"
        "严格保留原文的 `\\\\>【角色名】`、裸说话人行、全角缩进、换行、半开放引号（原文无 `」`/`』` 则严禁补全）及所有控制符（`\\\\V[n]`、`\\\\t[n]`、`if(s[n])` 等），严禁输出 `[choice_x]` 等内部字段名。\n"
        "4. 严格只输出 JSON 数组，每项格式：\n"
        '   `{"uid": "0001", "decision": "accept|revise|reject", "final_text": "最终完整定稿正文（reject 时必须为空字符串）", "reason": "简短理由"}`'
    )
    if cleaned_guide:
        base_review_sys += "\n\n【作品人设与口吻参考】\n" + cleaned_guide

    db_guide = build_database_style_guide(style_guide_text.strip()) if style_guide_text.strip() else ""
    db_critique_sys = DATABASE_PROOFREAD_CRITIQUE_PROMPT_TEMPLATE.replace("{target_lang}", target_lang)
    if db_guide:
        db_critique_sys += "\n\n【作品核心设定与专名参考】\n" + db_guide
    db_review_sys = DATABASE_PROOFREAD_REVIEW_PROMPT_TEMPLATE.replace("{target_lang}", target_lang)
    if db_guide:
        db_review_sys += "\n\n【作品核心设定与专名参考】\n" + db_guide

    def _build_terms_block(source_blob: str, max_terms: int = 45) -> str:
        if term_graph is not None or glossary_pairs:
            matched = match_terms_with_chain(
                source_blob,
                glossary_pairs,
                term_graph,
                max_direct=max_terms,
                max_chained=15,
            )
            if matched:
                formatted = format_matched_terms(matched)
                return "\n".join(formatted) if isinstance(formatted, list) else str(formatted)
        if glossary_pairs:
            chosen = glossary_pairs[:min(40, max_terms)]
            if chosen:
                return "\n".join(f"- {s} => {t}" for s, t in chosen)
        return ""

    # Prepare valid documents & flatten pending chunk tasks
    doc_contexts: Dict[str, Dict[str, Any]] = {}
    doc_reports: List[Dict[str, Any]] = []
    pending_chunks: List[Tuple[str, str, int, int, List[TextUnit]]] = []
    skipped_resumed = 0

    for doc in docs:
        t_path = workspace.translated_path(doc)
        if not t_path.is_file():
            continue
        raw_tr = t_path.read_text(encoding="utf-8")
        issues, cleaned_map = validate_document(doc, raw_tr, target_encoding=doc.encoding or manifest.encoding)
        if any(i.severity == "error" for i in issues):
            doc_reports.append({"doc_id": doc.doc_id, "skipped": True, "reason": "基础校验未通过，跳过校对"})
            continue

        uid_to_idx = {u.uid: idx for idx, u in enumerate(doc.units)}
        aligned_chunks = _build_proofread_chunks_for_doc(doc, checkpoint, chunk_chars=chunk_chars)
        doc_contexts[doc.doc_id] = {
            "doc": doc,
            "cleaned_map": cleaned_map,
            "uid_to_idx": uid_to_idx,
            "flagged_items": [],
            "flagged_by_chunk": {},
            "applied": [],
        }
        total_for_doc = len(aligned_chunks)
        for c_idx, (chunk_key, chunk_units) in enumerate(aligned_chunks, start=1):
            if (
                chunk_key in checkpoint.data.get("chunks", {})
                and checkpoint.get_chunk_status(chunk_key) in ("abnormal", "running")
            ):
                continue
            if resume:
                pr_st = checkpoint.get_proofread_status(chunk_key)
                if pr_st in ("passed", "fixed"):
                    skipped_resumed += 1
                    continue
                if pr_st == "flagged":
                    locked_uids = checkpoint.get_locked_manual_uids(chunk_key)
                    saved_flags = checkpoint.get_proofread_flags(chunk_key)
                    valid_flags = [
                        f for f in saved_flags
                        if str(f.get("uid") or "") in uid_to_idx and str(f.get("uid") or "") not in locked_uids
                    ]
                    if valid_flags:
                        doc_contexts[doc.doc_id]["flagged_items"].extend(valid_flags)
                        doc_contexts[doc.doc_id]["flagged_by_chunk"][chunk_key] = valid_flags
                        skipped_resumed += 1
                        continue
                    elif saved_flags:
                        checkpoint.mark_proofread_done(chunk_key, fixes=0, changes=[])
                        skipped_resumed += 1
                        continue
            pending_chunks.append((doc.doc_id, chunk_key, c_idx, total_for_doc, chunk_units))

    total_chunks_to_check = len(pending_chunks)
    checked_done = 0
    failed_chunks = 0
    deterministic_flagged_total = 0
    progress_lock = threading.Lock()
    paused = False

    # Build critique batches:
    # - Database chunks: pack up to ~100 units (80~120) together so LLM spots cross-entry term splits
    # - Small-pool script chunks (<1000 chars): pack up to ~3000 chars / 12 chunks
    # - Large script chunks: 1-by-1
    SMALL_BATCH_CHARS = 3000
    SMALL_BATCH_MAX_CHUNKS = 12
    critique_batches: List[List[Tuple[str, str, int, int, List[TextUnit]]]] = []
    small_buf: List[Tuple[str, str, int, int, List[TextUnit]]] = []
    small_buf_chars = 0
    db_buf: List[Tuple[str, str, int, int, List[TextUnit]]] = []
    db_buf_units = 0

    def _flush_small_buf() -> None:
        nonlocal small_buf, small_buf_chars
        if small_buf:
            critique_batches.append(small_buf)
            small_buf = []
            small_buf_chars = 0

    def _flush_db_buf() -> None:
        nonlocal db_buf, db_buf_units
        if db_buf:
            critique_batches.append(db_buf)
            db_buf = []
            db_buf_units = 0

    for item in pending_chunks:
        _doc_id, _ck, _ci, _ct, _units = item
        is_db_doc = doc_contexts[_doc_id]["doc"].doc_kind == "database"
        if is_db_doc:
            _flush_small_buf()
            u_cnt = len(_units)
            if db_buf and (db_buf_units + u_cnt > DATABASE_PROOFREAD_BATCH_SIZE):
                _flush_db_buf()
            db_buf.append(item)
            db_buf_units += u_cnt
            continue
        _flush_db_buf()
        c_chars = sum(len(u.source) for u in _units)
        is_small = (checkpoint.get_chunk_pool(_ck) == "small") and (c_chars < 1000)
        if not is_small:
            _flush_small_buf()
            critique_batches.append([item])
        else:
            if small_buf and (small_buf_chars + c_chars > SMALL_BATCH_CHARS or len(small_buf) >= SMALL_BATCH_MAX_CHUNKS):
                _flush_small_buf()
            small_buf.append(item)
            small_buf_chars += c_chars
    _flush_small_buf()
    _flush_db_buf()

    # Stage 1: Concurrent Critique (Database = Layer 1 hard-check + Layer 2 batch LLM; Script = standard LLM)
    def _critique_batch(
        batch: List[Tuple[str, str, int, int, List[TextUnit]]]
    ) -> Tuple[List[Tuple[str, str, int, int, List[TextUnit]]], bool, Dict[str, Tuple[str, List[Dict[str, Any]]]], str]:
        nonlocal deterministic_flagged_total
        if pause_event is not None and pause_event.is_set():
            return batch, False, {}, "paused"

        batch_keys = [it[1] for it in batch]
        checkpoint.mark_proofread_checking_batch(batch_keys, throttle_sec=2.0)

        is_db_batch = all(doc_contexts[it[0]]["doc"].doc_kind == "database" for it in batch)
        distinct_docs: List[str] = []
        for it in batch:
            if it[0] not in distinct_docs:
                distinct_docs.append(it[0])
        multi_doc = len(distinct_docs) > 1
        doc_prefix_map = {d_id: f"D{i + 1}" for i, d_id in enumerate(distinct_docs)}

        pairs_lines: List[str] = []
        src_parts: List[str] = []
        tag_lookup: Dict[str, Tuple[str, str, str]] = {}  # parsed_uid_key -> (doc_id, chunk_key, real_uid)
        bare_uid_lookup: Dict[str, List[Tuple[str, str, str]]] = {}
        det_flags_by_ck: Dict[str, List[Dict[str, Any]]] = {it[1]: [] for it in batch}

        for doc_id, chunk_key, _c_idx, _c_total, chunk_units in batch:
            ctx = doc_contexts[doc_id]
            cleaned_map = ctx["cleaned_map"]
            pfx = doc_prefix_map[doc_id]
            eff_units = chunk_units
            if is_db_batch:
                det_flags, eff_units = _db_deterministic_hard_checks(chunk_units, cleaned_map, glossary_pairs)
                if det_flags:
                    for df in det_flags:
                        df["chunk_key"] = chunk_key
                    det_flags_by_ck[chunk_key].extend(det_flags)
                    with progress_lock:
                        deterministic_flagged_total += len(det_flags)
            else:
                det_flags = _script_deterministic_hard_checks(chunk_units, cleaned_map)
                if det_flags:
                    for df in det_flags:
                        df["chunk_key"] = chunk_key
                    det_flags_by_ck[chunk_key].extend(det_flags)
                    with progress_lock:
                        deterministic_flagged_total += len(det_flags)
            for u in eff_units:
                spk = f"【{u.speaker}】" if u.speaker else ""
                fld_note = f"（字段:{u.field_name}）" if (not u.speaker and u.field_name) else ""
                tag_id = f"{pfx}:{u.uid}" if multi_doc else u.uid
                rec = (doc_id, chunk_key, u.uid)
                tag_lookup[tag_id] = rec
                bare_uid_lookup.setdefault(u.uid, []).append(rec)
                pairs_lines.append(
                    f"[#{tag_id}] {spk}{fld_note}原文：{u.source}\n[#{tag_id}] {spk}译文：{cleaned_map.get(u.uid, '')}"
                )
                src_parts.append(u.source)

        user_sections: List[str] = []
        terms_block = _build_terms_block("\n".join(src_parts), max_terms=60 if (len(batch) > 1 or is_db_batch) else 45)
        if terms_block:
            user_sections.append("【本批命中权威术语表】\n" + terms_block)
        if multi_doc:
            user_sections.append('（注：本批合并了多个文档/短场景，输出 JSON 的 uid 请原样保留前缀，例如 "D1:0001"。）')
        user_sections.append("\n\n".join(pairs_lines))
        user_payload = "\n\n".join(user_sections)

        try:
            flags_by_ck: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {it[1]: (it[0], []) for it in batch}
            # Seed with Layer 1 deterministic flags (for database batches)
            det_by_ck_uid: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for ck, d_list in det_flags_by_ck.items():
                for df in d_list:
                    det_by_ck_uid[(ck, df["uid"])] = df
                    flags_by_ck[ck][1].append(df)

            if pairs_lines:
                sys_prompt = db_critique_sys if is_db_batch else base_critique_sys
                raw_crit = main_translator_fn(sys_prompt, user_payload)
                parsed_crit = _extract_json_payload(raw_crit)
            else:
                parsed_crit = []

            if isinstance(parsed_crit, list):
                for entry in parsed_crit:
                    if not isinstance(entry, dict):
                        continue
                    raw_uid = str(entry.get("uid") or "").lstrip("#").strip()
                    hit = tag_lookup.get(raw_uid)
                    if hit is None:
                        bare = raw_uid.split(":")[-1].strip()
                        cands = bare_uid_lookup.get(bare) or []
                        if len(cands) == 1:
                            hit = cands[0]
                        elif len(cands) > 1:
                            sug = str(entry.get("suggested") or "")
                            if sug:
                                sug_set = set(sug)
                                scored = [
                                    (len(sug_set & set(doc_contexts[c[0]]["cleaned_map"].get(c[2], ""))), c)
                                    for c in cands
                                ]
                                scored.sort(key=lambda x: x[0], reverse=True)
                                if scored[0][0] > scored[1][0]:
                                    hit = scored[0][1]
                    if hit is not None:
                        h_doc_id, h_ck, real_uid = hit
                        llm_issue = str(entry.get("issue") or "").strip()
                        llm_sug = str(entry.get("suggested") or "").strip()
                        existing_det = det_by_ck_uid.get((h_ck, real_uid))
                        if existing_det is not None:
                            if llm_issue:
                                existing_det["issue"] = existing_det["issue"] + " | " + llm_issue
                            if llm_sug:
                                existing_det["suggested"] = llm_sug
                        else:
                            flags_by_ck[h_ck][1].append(
                                {
                                    "uid": real_uid,
                                    "chunk_key": h_ck,
                                    "issue": llm_issue,
                                    "suggested": llm_sug,
                                }
                            )
            settled: List[Dict[str, Any]] = []
            for doc_id, chunk_key, _c_idx, _c_total, _chunk_units in batch:
                locked_uids = checkpoint.get_locked_manual_uids(chunk_key)
                c_flags = [
                    f for f in flags_by_ck[chunk_key][1]
                    if str(f.get("uid") or "") not in locked_uids
                ]
                flags_by_ck[chunk_key] = (doc_id, c_flags)
                if not c_flags:
                    settled.append({"chunk_key": chunk_key, "status": "passed", "fixes": 0, "changes": []})
                else:
                    settled.append({"chunk_key": chunk_key, "status": "flagged", "flagged_items": c_flags})
            checkpoint.mark_proofread_batch_settled(settled)
            return batch, True, flags_by_ck, ""
        except Exception as exc:
            err_msg = str(exc)
            checkpoint.mark_proofread_batch_settled(
                [{"chunk_key": it[1], "status": "failed", "error": err_msg} for it in batch]
            )
            return batch, False, {}, err_msg

    def _record_batch_result(
        batch: List[Tuple[str, str, int, int, List[TextUnit]]],
        ok_c: bool,
        flags_by_ck: Dict[str, Tuple[str, List[Dict[str, Any]]]],
    ) -> int:
        nonlocal checked_done, failed_chunks
        with progress_lock:
            checked_done += len(batch)
            if not ok_c:
                failed_chunks += len(batch)
            cur_done = checked_done
        if ok_c:
            for ck, (d_id, c_flags) in flags_by_ck.items():
                if c_flags:
                    doc_contexts[d_id]["flagged_items"].extend(c_flags)
                    doc_contexts[d_id]["flagged_by_chunk"][ck] = c_flags
        return cur_done

    try:
        if critique_batches:
            if eff_conc <= 1:
                for batch in critique_batches:
                    if pause_event is not None and pause_event.is_set():
                        paused = True
                        break
                    b_items, ok_c, flags_by_ck, err = _critique_batch(batch)
                    if err == "paused":
                        paused = True
                        break
                    cur_done = _record_batch_result(b_items, ok_c, flags_by_ck)
                    if progress_cb:
                        label = b_items[0][0] if len(b_items) == 1 else f"碎片合批×{len(b_items)}"
                        progress_cb(
                            {
                                "phase": "proofread_critique",
                                "detail": f"[校对·主力挑刺] {label}（{cur_done}/{total_chunks_to_check} 块）",
                                "completed_chunks": cur_done,
                                "total_chunks": total_chunks_to_check,
                            }
                        )
            else:
                with ThreadPoolExecutor(max_workers=eff_conc) as pool:
                    batch_iter = iter(critique_batches)
                    in_flight: Dict[Any, List[Tuple[str, str, int, int, List[TextUnit]]]] = {}

                    def _submit_more() -> None:
                        while len(in_flight) < eff_conc:
                            if pause_event is not None and pause_event.is_set():
                                return
                            try:
                                nxt = next(batch_iter)
                            except StopIteration:
                                return
                            fut = pool.submit(_critique_batch, nxt)
                            in_flight[fut] = nxt

                    _submit_more()
                    while in_flight:
                        done_futs = []
                        for fut in as_completed(list(in_flight.keys())):
                            done_futs.append(fut)
                            break
                        for fut in done_futs:
                            in_flight.pop(fut, None)
                            b_items, ok_c, flags_by_ck, err = fut.result()
                            if err == "paused":
                                paused = True
                                continue
                            cur_done = _record_batch_result(b_items, ok_c, flags_by_ck)
                            if progress_cb:
                                label = b_items[0][0] if len(b_items) == 1 else f"碎片合批×{len(b_items)}"
                                progress_cb(
                                    {
                                        "phase": "proofread_critique",
                                        "detail": f"[校对·主力并发挑刺×{eff_conc}] {label}（{cur_done}/{total_chunks_to_check} 块）",
                                        "completed_chunks": cur_done,
                                        "total_chunks": total_chunks_to_check,
                                    }
                                )
                        if pause_event is not None and pause_event.is_set():
                            paused = True
                        else:
                            _submit_more()

        # Stage 2: Global concurrent Lead-model contextual review
        # Pack flagged chunks across all docs (up to 18 items / 5000 chars per Lead call, up to 4 concurrent)
        # Settle chunks & write translated files immediately after each batch finishes (real-time matrix & pause safety)
        LEAD_BATCH_MAX_ITEMS = 18
        LEAD_BATCH_MAX_CHARS = 5000
        total_flagged = sum(len(ctx["flagged_items"]) for ctx in doc_contexts.values())
        total_applied = 0
        total_rejected = 0
        lead_workers = min(4, eff_conc)

        applied_by_doc: Dict[str, List[Dict[str, Any]]] = {d_id: [] for d_id in doc_contexts}
        changes_by_chunk: Dict[str, List[Dict[str, Any]]] = {}
        updated_tr_by_chunk: Dict[str, Dict[str, str]] = {}
        failed_by_chunk: Dict[str, str] = {}
        chunk_pending_batches: Dict[str, int] = {}

        # Each entry in a lead batch: (doc_id, chunk_key, flag_dict, estimated_chars)
        lead_batches: List[List[Tuple[str, str, Dict[str, Any], int]]] = []

        if total_flagged > 0 and not paused:
            cur_batch: List[Tuple[str, str, Dict[str, Any], int]] = []
            cur_chars = 0

            def _flush_lead_batch() -> None:
                nonlocal cur_batch, cur_chars
                if cur_batch:
                    lead_batches.append(cur_batch)
                    for ck in {x[1] for x in cur_batch}:
                        chunk_pending_batches[ck] = chunk_pending_batches.get(ck, 0) + 1
                    cur_batch = []
                    cur_chars = 0

            for doc_id, ctx in doc_contexts.items():
                doc_obj: DocumentIR = ctx["doc"]
                cleaned_map: Dict[str, str] = ctx["cleaned_map"]
                uid_to_idx: Dict[str, int] = ctx["uid_to_idx"]
                for ck, c_flags in ctx["flagged_by_chunk"].items():
                    if not c_flags:
                        continue
                    changes_by_chunk.setdefault(ck, [])
                    updated_tr_by_chunk.setdefault(ck, {})
                    chunk_entries: List[Tuple[str, str, Dict[str, Any], int]] = []
                    for item in c_flags:
                        idx = uid_to_idx.get(item["uid"])
                        if idx is None:
                            continue
                        est = len(doc_obj.units[idx].source) + len(cleaned_map.get(item["uid"], "")) + len(item.get("issue", "")) + len(item.get("suggested", "")) + 180
                        chunk_entries.append((doc_id, ck, item, est))
                    if not chunk_entries:
                        continue
                    chunk_total_chars = sum(x[3] for x in chunk_entries)
                    # Keep whole chunk together when it fits in one batch
                    if len(chunk_entries) <= LEAD_BATCH_MAX_ITEMS and chunk_total_chars <= LEAD_BATCH_MAX_CHARS:
                        if cur_batch and (
                            len(cur_batch) + len(chunk_entries) > LEAD_BATCH_MAX_ITEMS
                            or cur_chars + chunk_total_chars > LEAD_BATCH_MAX_CHARS
                        ):
                            _flush_lead_batch()
                        cur_batch.extend(chunk_entries)
                        cur_chars += chunk_total_chars
                    else:
                        # Large single chunk: flush previous and split across batches
                        _flush_lead_batch()
                        for entry in chunk_entries:
                            if cur_batch and (
                                len(cur_batch) >= LEAD_BATCH_MAX_ITEMS
                                or cur_chars + entry[3] > LEAD_BATCH_MAX_CHARS
                            ):
                                _flush_lead_batch()
                            cur_batch.append(entry)
                            cur_chars += entry[3]
                        _flush_lead_batch()
            _flush_lead_batch()

        total_review_batches = len(lead_batches)
        done_review_batches = 0

        def _review_lead_batch(
            batch: List[Tuple[str, str, Dict[str, Any], int]]
        ) -> Tuple[List[Tuple[str, str, Dict[str, Any], int]], List[Dict[str, Any]], Dict[str, Tuple[str, str, Dict[str, Any]]], Dict[str, List[Tuple[str, str, Dict[str, Any]]]], str]:
            if pause_event is not None and pause_event.is_set():
                return batch, [], {}, {}, "paused"

            batch_cks = list(dict.fromkeys(x[1] for x in batch))
            checkpoint.mark_proofread_reviewing_batch(batch_cks, throttle_sec=2.0)

            distinct_docs = list(dict.fromkeys(x[0] for x in batch))
            multi_doc = len(distinct_docs) > 1
            doc_pfx = {d_id: f"D{i + 1}" for i, d_id in enumerate(distinct_docs)}

            review_blocks: List[str] = []
            src_parts: List[str] = []
            tag_lookup: Dict[str, Tuple[str, str, Dict[str, Any]]] = {}
            bare_lookup: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {}

            for d_id, ck, item, _est in batch:
                ctx = doc_contexts[d_id]
                d_obj: DocumentIR = ctx["doc"]
                c_map: Dict[str, str] = ctx["cleaned_map"]
                u_idx = ctx["uid_to_idx"][item["uid"]]
                src_parts.append(d_obj.units[u_idx].source)
                ctx_txt = _format_context_window(d_obj, c_map, u_idx)
                tag_id = f"{doc_pfx[d_id]}:{item['uid']}" if multi_doc else item["uid"]
                rec = (d_id, ck, item)
                tag_lookup[tag_id] = rec
                bare_lookup.setdefault(item["uid"], []).append(rec)
                review_blocks.append(
                    f"=== 待审条目 [#{tag_id}] ===\n"
                    f"挑刺原因：{item['issue']}\n"
                    f"主力建议：{item['suggested']}\n"
                    f"上下文对照：\n{ctx_txt}"
                )

            user_parts: List[str] = []
            terms_block = _build_terms_block("\n".join(src_parts), max_terms=60 if len(batch) > 6 else 40)
            if terms_block:
                user_parts.append("【本批命中核心术语】\n" + terms_block)
            if multi_doc:
                user_parts.append('（注：本批合并了多个场景的待审条目，输出 JSON 的 uid 请原样保留前缀，例如 "D1:0001"。）')
            user_parts.append("\n\n".join(review_blocks))

            try:
                is_db_rev = all(doc_contexts[x[0]]["doc"].doc_kind == "database" for x in batch)
                rev_sys = db_review_sys if is_db_rev else base_review_sys
                raw_rev = lead_translator_fn(rev_sys, "\n\n".join(user_parts))
                parsed_rev = _extract_json_payload(raw_rev)
                if not isinstance(parsed_rev, list):
                    return batch, [], tag_lookup, bare_lookup, ""
                return batch, [r for r in parsed_rev if isinstance(r, dict)], tag_lookup, bare_lookup, ""
            except Exception as exc:
                return batch, [], tag_lookup, bare_lookup, str(exc)

        def _apply_lead_batch_result(
            batch: List[Tuple[str, str, Dict[str, Any], int]],
            parsed_rev: List[Dict[str, Any]],
            tag_lookup: Dict[str, Tuple[str, str, Dict[str, Any]]],
            bare_lookup: Dict[str, List[Tuple[str, str, Dict[str, Any]]]],
            err: str,
        ) -> None:
            nonlocal total_applied, total_rejected, done_review_batches, failed_chunks
            done_review_batches += 1
            batch_cks = list(dict.fromkeys(x[1] for x in batch))
            dirty_docs: set = set()

            if err:
                for ck in batch_cks:
                    failed_by_chunk[ck] = err
            else:
                for r_item in parsed_rev:
                    raw_uid = str(r_item.get("uid") or "").lstrip("#").strip()
                    decision = str(r_item.get("decision") or "reject").strip().lower()
                    hit = tag_lookup.get(raw_uid)
                    if hit is None:
                        bare = raw_uid.split(":")[-1].strip()
                        cands = bare_lookup.get(bare) or []
                        if len(cands) == 1:
                            hit = cands[0]
                        elif len(cands) > 1:
                            ft_probe = str(r_item.get("final_text") or "")
                            if ft_probe:
                                probe_set = set(ft_probe)
                                scored = [
                                    (len(probe_set & set(doc_contexts[c[0]]["cleaned_map"].get(c[2]["uid"], ""))), c)
                                    for c in cands
                                ]
                                scored.sort(key=lambda x: x[0], reverse=True)
                                if scored[0][0] > scored[1][0]:
                                    hit = scored[0][1]
                    if hit is None:
                        continue
                    d_id, ck, orig_flag = hit
                    real_uid = orig_flag["uid"]
                    if real_uid in checkpoint.get_locked_manual_uids(ck):
                        total_rejected += 1
                        continue
                    ctx = doc_contexts[d_id]
                    d_obj: DocumentIR = ctx["doc"]
                    c_map: Dict[str, str] = ctx["cleaned_map"]
                    u_idx = ctx["uid_to_idx"][real_uid]

                    if decision not in ("accept", "revise"):
                        total_rejected += 1
                        continue
                    final_text = str(r_item.get("final_text") or "").rstrip()
                    if not final_text.strip() and decision == "accept":
                        final_text = str(orig_flag.get("suggested") or "").rstrip()
                    if not final_text.strip():
                        total_rejected += 1
                        continue
                    unit = d_obj.units[u_idx]
                    old_text = c_map.get(real_uid, "")
                    reason_str = str(r_item.get("reason") or "")
                    ok_guard, guarded_text, _guard_err = _validate_and_normalize_proofread_revision(
                        unit, d_obj, old_text, final_text, reason=reason_str
                    )
                    if not ok_guard:
                        total_rejected += 1
                        continue
                    final_text = guarded_text
                    c_map[real_uid] = final_text
                    total_applied += 1
                    dirty_docs.add(d_id)
                    change_rec = {
                        "uid": real_uid,
                        "decision": decision,
                        "before": old_text,
                        "after": final_text,
                        "reason": reason_str,
                    }
                    applied_by_doc[d_id].append(change_rec)
                    changes_by_chunk.setdefault(ck, []).append(change_rec)
                    updated_tr_by_chunk.setdefault(ck, {})[real_uid] = final_text

            # Immediately write updated translated files for any doc modified in this batch
            for d_id in dirty_docs:
                _write_document_units(workspace, doc_contexts[d_id]["doc"], doc_contexts[d_id]["cleaned_map"])

            # Immediately settle any chunk whose pending Lead batches have all finished
            ready_settled: List[Dict[str, Any]] = []
            for ck in batch_cks:
                chunk_pending_batches[ck] = max(0, chunk_pending_batches.get(ck, 1) - 1)
                if chunk_pending_batches[ck] == 0:
                    if ck in failed_by_chunk:
                        failed_chunks += 1
                        ready_settled.append({"chunk_key": ck, "status": "failed", "error": failed_by_chunk[ck]})
                    else:
                        c_changes = changes_by_chunk.get(ck) or []
                        ready_settled.append(
                            {
                                "chunk_key": ck,
                                "status": "fixed" if c_changes else "passed",
                                "fixes": len(c_changes),
                                "changes": c_changes,
                                "updated_translations": updated_tr_by_chunk.get(ck) or None,
                            }
                        )
            if ready_settled:
                checkpoint.mark_proofread_batch_settled(ready_settled)

            if progress_cb:
                progress_cb(
                    {
                        "phase": "proofread_review",
                        "detail": f"[校对·领航并发审阅×{lead_workers}] 批 {done_review_batches}/{total_review_batches}（已采纳 {total_applied} / 驳回 {total_rejected}）",
                        "completed_chunks": done_review_batches,
                        "total_chunks": total_review_batches,
                    }
                )

        if lead_batches and not paused:
            if progress_cb:
                progress_cb(
                    {
                        "phase": "proofread_review",
                        "detail": f"[校对·领航并发审阅×{lead_workers}] 启动审阅（共 {total_flagged} 条 / {total_review_batches} 批）...",
                        "completed_chunks": 0,
                        "total_chunks": total_review_batches,
                    }
                )
            if lead_workers <= 1 or total_review_batches <= 1:
                for batch in lead_batches:
                    if pause_event is not None and pause_event.is_set():
                        paused = True
                        break
                    b_items, parsed_rev, tag_lk, bare_lk, err = _review_lead_batch(batch)
                    if err == "paused":
                        paused = True
                        break
                    _apply_lead_batch_result(b_items, parsed_rev, tag_lk, bare_lk, err)
            else:
                with ThreadPoolExecutor(max_workers=lead_workers) as rpool:
                    r_iter = iter(lead_batches)
                    r_in_flight: Dict[Any, List[Tuple[str, str, Dict[str, Any], int]]] = {}

                    def _submit_more_lead() -> None:
                        while len(r_in_flight) < lead_workers:
                            if pause_event is not None and pause_event.is_set():
                                return
                            try:
                                nxt = next(r_iter)
                            except StopIteration:
                                return
                            fut = rpool.submit(_review_lead_batch, nxt)
                            r_in_flight[fut] = nxt

                    _submit_more_lead()
                    while r_in_flight:
                        done_futs = []
                        for fut in as_completed(list(r_in_flight.keys())):
                            done_futs.append(fut)
                            break
                        for fut in done_futs:
                            r_in_flight.pop(fut, None)
                            b_items, parsed_rev, tag_lk, bare_lk, err = fut.result()
                            if err == "paused":
                                paused = True
                                continue
                            _apply_lead_batch_result(b_items, parsed_rev, tag_lk, bare_lk, err)
                        if pause_event is not None and pause_event.is_set():
                            paused = True
                        else:
                            _submit_more_lead()

        db_revised_any = False
        for doc_id, ctx in doc_contexts.items():
            revs = applied_by_doc.get(doc_id) or []
            if revs and ctx["doc"].doc_kind == "database":
                db_revised_any = True
            doc_reports.append(
                {
                    "doc_id": doc_id,
                    "doc_kind": ctx["doc"].doc_kind,
                    "flagged": len(ctx["flagged_items"]),
                    "applied": len(revs),
                    "revisions": revs,
                }
            )
        if db_revised_any:
            _enrich_glossary_from_translated_database(workspace)
    finally:
        if paused:
            checkpoint.reset_stale_proofread_checking()
            checkpoint.save()
        else:
            checkpoint.flush()

    report = {
        "ok": failed_chunks == 0,
        "paused": paused,
        "scope": eff_scope,
        "updated_at": _now_iso(),
        "concurrency": eff_conc,
        "skipped_resumed_chunks": skipped_resumed,
        "checked_chunks": checked_done,
        "failed_chunks": failed_chunks,
        "total_chunks": total_chunks_to_check,
        "deterministic_flagged": deterministic_flagged_total,
        "total_flagged": total_flagged,
        "total_applied": total_applied,
        "total_rejected": total_rejected,
        "documents": doc_reports,
    }
    atomic_write_text(
        workspace.root / PROOFREAD_REPORT_FILENAME,
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
    )
    return report


# ---------------------------------------------------------------------------
# Pipeline State & Overview Helpers
# ---------------------------------------------------------------------------

@dataclass
class PipelineRunResult:
    ok: bool
    mode: str
    state: str
    workspace: str
    translated_docs: int = 0
    skipped_docs: int = 0
    total_chunks: int = 0
    abnormal_chunks: List[Dict[str, Any]] = field(default_factory=list)
    validation_errors: int = 0
    outputs: List[str] = field(default_factory=list)
    circuit_broken: bool = False
    awaiting_pilot_approval: bool = False
    pilot_preview: Optional[Dict[str, Any]] = None
    proofread_summary: Optional[Dict[str, Any]] = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "state": self.state,
            "workspace": self.workspace,
            "translated_docs": self.translated_docs,
            "skipped_docs": self.skipped_docs,
            "total_chunks": self.total_chunks,
            "abnormal_chunks": self.abnormal_chunks,
            "validation_errors": self.validation_errors,
            "outputs": self.outputs,
            "circuit_broken": self.circuit_broken,
            "awaiting_pilot_approval": self.awaiting_pilot_approval,
            "pilot_preview": self.pilot_preview,
            "proofread_summary": self.proofread_summary,
            "message": self.message,
        }


def save_pipeline_state(workspace: GameWorkspace, payload: Dict[str, Any]) -> Path:
    path = workspace.root / PIPELINE_STATE_FILENAME
    data = dict(payload)
    data["updated_at"] = _now_iso()
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def load_pipeline_state(workspace: GameWorkspace) -> Optional[Dict[str, Any]]:
    path = workspace.root / PIPELINE_STATE_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(safe_read_text(path, encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_pilot_exemplar(workspace: GameWorkspace) -> Optional[Dict[str, Any]]:
    path = workspace.root / PILOT_EXEMPLAR_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(safe_read_text(path, encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_pilot_exemplar(workspace: GameWorkspace, payload: Dict[str, Any]) -> Path:
    path = workspace.root / PILOT_EXEMPLAR_FILENAME
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


RESET_SCOPES = frozenset({"pilot", "database", "scripts", "proofread", "all_translation"})


def _remove_files_under(directory: Path) -> int:
    """Remove all files under `directory` (preserving the directory structure). Returns count removed."""
    if not directory.is_dir():
        return 0
    removed = 0
    for p in list(directory.rglob("*")):
        if p.is_file():
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def reset_workspace_translation(workspace: GameWorkspace, scope: str) -> Dict[str, Any]:
    """
    Granularly reset workspace translation artifacts while strictly preserving extraction assets
    (`01_unpacked`, `02_extracted/maps`, `03_to_translate`, `manifest.json`).

    Scopes:
      - `pilot`: clear `pilot_exemplar.json` + pilot marker in checkpoint & pipeline_state.
      - `database`: clear `db_core_translated.json`, `04_translated/database/*`, `pilot_exemplar.json`,
        database chunks in checkpoint, and rebuild clean `glossary.json` + `term_graph.json`.
      - `scripts`: clear `04_translated/scripts/*`, `proofread_report.json`, script chunks & story_states
        in checkpoint (preserves database glossary & pilot exemplar).
      - `all_translation`: clear all of the above + `flywheel_checkpoint.json` + `pipeline_state.json`,
        and rebuild clean `glossary.json` + `term_graph.json`.
    """
    sc = (scope or "").strip().lower()
    if sc not in RESET_SCOPES:
        raise ValueError(f"不支持的重置档位：{scope!r}（可选：{', '.join(sorted(RESET_SCOPES))}）")

    removed_files = 0
    removed_chunks = 0
    glossary_refreshed = False
    translated_root = workspace.root / "04_translated"

    def _unlink_if_exists(p: Path) -> bool:
        nonlocal removed_files
        if p.is_file():
            p.unlink()
            removed_files += 1
            return True
        return False

    def _is_db_chunk(ck: str, entry: Dict[str, Any]) -> bool:
        doc_kind = str(entry.get("doc_kind") or "")
        doc_id = str(entry.get("doc_id") or "")
        return doc_kind == "database" or doc_id.startswith("db_") or "__core#" in ck

    cp = FlywheelCheckpoint.load(workspace)
    cp_existed = cp.path.is_file()

    if sc == "pilot":
        _unlink_if_exists(workspace.root / PILOT_EXEMPLAR_FILENAME)
        if cp_existed:
            cp.data["pilot_chunk_key"] = ""
            for entry in cp.data.get("chunks", {}).values():
                if isinstance(entry, dict) and entry.get("status") == "pilot":
                    entry["status"] = "pending"
            cp.save()
        ps = load_pipeline_state(workspace)
        if isinstance(ps, dict):
            ps["pilot_source_block"] = ""
            ps["pilot_target_block"] = ""
            ps["awaiting_pilot_approval"] = False
            ps["pilot_preview"] = None
            if ps.get("state") == "awaiting_pilot_approval":
                ps["state"] = "idle"
            ps["message"] = "已清除标杆译文，可重新抽取并试翻标杆。"
            save_pipeline_state(workspace, ps)

    elif sc == "database":
        _unlink_if_exists(workspace.extracted_dir / DB_CORE_CACHE_FILENAME)
        _unlink_if_exists(workspace.root / PILOT_EXEMPLAR_FILENAME)
        removed_files += _remove_files_under(translated_root / "database")
        if cp_existed:
            chunks = cp.data.get("chunks", {})
            keep_chunks: Dict[str, Any] = {}
            for ck, entry in chunks.items():
                if isinstance(entry, dict) and _is_db_chunk(ck, entry):
                    removed_chunks += 1
                    continue
                if isinstance(entry, dict) and entry.get("status") == "pilot":
                    entry["status"] = "pending"
                keep_chunks[ck] = entry
            cp.data["chunks"] = keep_chunks
            cp.data["pilot_chunk_key"] = ""
            cp.save()
        guide_terms_restored = 0
        if workspace.manifest_path.is_file():
            export_workspace_glossary(workspace)
            raw_archive = workspace.extracted_dir / "lead_guide_raw.md"
            if raw_archive.is_file():
                try:
                    raw_md = raw_archive.read_text(encoding="utf-8")
                    _, parsed_terms = extract_markdown_glossary_tables(raw_md)
                    if parsed_terms:
                        split_res = split_and_apply_plan_a_glossary(
                            workspace, parsed_terms, overwrite_existing=True
                        )
                        guide_terms_restored = int(split_res.get("db_updated") or 0)
                except Exception:
                    pass
            build_workspace_term_graph(workspace)
            glossary_refreshed = True
        ps = load_pipeline_state(workspace)
        if isinstance(ps, dict):
            ps["pilot_source_block"] = ""
            ps["pilot_target_block"] = ""
            ps["awaiting_pilot_approval"] = False
            ps["pilot_preview"] = None
            ps["state"] = "idle"
            ps["message"] = (
                f"已重置核心数据库译文、术语表与标杆（已自动从作品规范恢复 {guide_terms_restored} 条锁定译名），可重新执行领航锁词。"
                if guide_terms_restored > 0
                else "已重置核心数据库译文、术语表与标杆，可重新执行领航锁词。"
            )
            save_pipeline_state(workspace, ps)

    elif sc == "scripts":
        guide_terms_restored = 0
        removed_files += _remove_files_under(translated_root / "scripts")
        _unlink_if_exists(workspace.root / PROOFREAD_REPORT_FILENAME)
        if cp_existed:
            chunks = cp.data.get("chunks", {})
            keep_chunks = {}
            for ck, entry in chunks.items():
                if isinstance(entry, dict) and not _is_db_chunk(ck, entry):
                    removed_chunks += 1
                    continue
                keep_chunks[ck] = entry
            cp.data["chunks"] = keep_chunks
            cp.data["story_states"] = []
            cp.save()
        ps = load_pipeline_state(workspace)
        if isinstance(ps, dict):
            ps["state"] = "idle"
            ps["message"] = "已重置剧情批翻进度，保留核心数据库与标杆。"
            save_pipeline_state(workspace, ps)

    elif sc == "proofread":
        guide_terms_restored = 0
        reverted_edits = 0
        _unlink_if_exists(workspace.root / PROOFREAD_REPORT_FILENAME)
        if cp_existed:
            # 1) Revert all recorded proofread edits back to their pre-proofread `before` text
            revert_by_doc: Dict[str, Dict[str, str]] = {}
            for entry in cp.data.get("chunks", {}).values():
                if not isinstance(entry, dict):
                    continue
                changes = entry.get("proofread_changes")
                doc_id = str(entry.get("doc_id") or "")
                if isinstance(changes, list) and changes and doc_id:
                    tr_dict = entry.get("translations")
                    mo = entry.get("manual_overrides")
                    locked_uids = {
                        str(k) for k, v in mo.items()
                        if isinstance(v, dict) and bool(v.get("locked", True))
                    } if isinstance(mo, dict) else set()
                    doc_rev = revert_by_doc.setdefault(doc_id, {})
                    # Walk in reverse so if a uid was edited more than once, the earliest `before` wins
                    for chg in reversed(changes):
                        if not isinstance(chg, dict):
                            continue
                        uid = str(chg.get("uid") or "").strip()
                        if uid and "before" in chg and uid not in locked_uids:
                            before_val = str(chg.get("before") or "")
                            doc_rev[uid] = before_val
                            if isinstance(tr_dict, dict):
                                tr_dict[uid] = before_val
                            reverted_edits += 1
                if (
                    entry.get("proofread_status")
                    or entry.get("proofread_fixes")
                    or entry.get("proofread_error")
                    or entry.get("proofread_changes")
                    or entry.get("proofread_flags")
                ):
                    entry["proofread_status"] = ""
                    entry["proofread_fixes"] = 0
                    entry["proofread_error"] = ""
                    entry["proofread_changes"] = []
                    entry["proofread_flags"] = []
                    removed_chunks += 1

            # Flush reverted translations back to 04_translated/ files
            if revert_by_doc and workspace.manifest_path.is_file():
                try:
                    all_docs = workspace.load_all_document_maps()
                    for doc in all_docs:
                        rev_map = revert_by_doc.get(doc.doc_id)
                        if not rev_map:
                            continue
                        t_path = workspace.translated_path(doc)
                        if not t_path.is_file():
                            continue
                        parsed = parse_anchored_text(t_path.read_text(encoding="utf-8"))
                        cur_map: Dict[str, str] = {}
                        for u in doc.units:
                            raw_body = parsed.entries.get(u.uid)
                            cur_map[u.uid] = (
                                extract_unit_text(raw_body, bool(u.speaker), u.field_name)
                                if raw_body is not None
                                else u.source
                            )
                        cur_map.update(rev_map)
                        _write_document_units(workspace, doc, cur_map)
                except Exception:
                    pass
            cp.save()
        ps = load_pipeline_state(workspace)
        if isinstance(ps, dict):
            if ps.get("state") in ("interrupted", "paused") and "校对" in str(ps.get("message") or ps.get("detail") or ""):
                ps["state"] = "done"
            ps["proofread_summary"] = None
            ps["message"] = (
                f"已撤销 {reverted_edits} 条校对修改并重置校对进度，已恢复至 Stage 3 初翻状态。"
                if reverted_edits > 0
                else "已重置校对进度，保留全部数据库、标杆与剧情译文，可重新执行译后双模型校对。"
            )
            save_pipeline_state(workspace, ps)

    elif sc == "all_translation":
        guide_terms_restored = 0
        _unlink_if_exists(workspace.extracted_dir / DB_CORE_CACHE_FILENAME)
        _unlink_if_exists(workspace.root / PILOT_EXEMPLAR_FILENAME)
        _unlink_if_exists(workspace.root / PROOFREAD_REPORT_FILENAME)
        _unlink_if_exists(workspace.root / PIPELINE_STATE_FILENAME)
        if cp_existed:
            removed_chunks = len(cp.data.get("chunks", {}))
            _unlink_if_exists(cp.path)
        removed_files += _remove_files_under(translated_root / "database")
        removed_files += _remove_files_under(translated_root / "scripts")
        if workspace.manifest_path.is_file():
            export_workspace_glossary(workspace)
            raw_archive = workspace.extracted_dir / "lead_guide_raw.md"
            if raw_archive.is_file():
                try:
                    raw_md = raw_archive.read_text(encoding="utf-8")
                    _, parsed_terms = extract_markdown_glossary_tables(raw_md)
                    if parsed_terms:
                        split_res = split_and_apply_plan_a_glossary(
                            workspace, parsed_terms, overwrite_existing=True
                        )
                        guide_terms_restored = int(split_res.get("db_updated") or 0)
                except Exception:
                    pass
            build_workspace_term_graph(workspace)
            glossary_refreshed = True

    return {
        "ok": True,
        "scope": sc,
        "removed_files": removed_files,
        "removed_chunks": removed_chunks,
        "reverted_edits": locals().get("reverted_edits", 0),
        "glossary_refreshed": glossary_refreshed,
        "guide_terms_restored": locals().get("guide_terms_restored", 0),
    }


_PROGRAM_PATCH_EXTS = {".exe", ".dll", ".so", ".dylib"}
_FONT_PATCH_EXTS = {".ttf", ".otf", ".ttc", ".woff", ".woff2"}


def classify_patch_files(
    patch_files: List[str],
    adapter_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Classify 05_patch_output/ relative POSIX paths into three buckets:
    - text: translated script/database/asset archives (.arc, .bin, .rvdata2, .assets, .json, etc.)
    - program: executable/binary runtime patches (.exe, .dll, etc.)
    - font: font-injection patches (recorded font output_files, gamefont.css, .ttf/.otf/.woff*, etc.)
    """
    explicit_font: set[str] = set()
    if isinstance(adapter_meta, dict):
        rf = adapter_meta.get("rpg_font")
        if isinstance(rf, dict):
            raw_outs = rf.get("output_files")
            if isinstance(raw_outs, list):
                for item in raw_outs:
                    norm = str(item or "").replace("\\", "/").strip().lower()
                    if norm:
                        explicit_font.add(norm)

    text_files: List[str] = []
    program_files: List[str] = []
    font_files: List[str] = []

    for rel in patch_files:
        norm = str(rel or "").replace("\\", "/").strip()
        low = norm.lower()
        suffix = Path(low).suffix
        if low in explicit_font or suffix in _FONT_PATCH_EXTS or low.endswith("/gamefont.css") or low == "gamefont.css":
            font_files.append(norm)
        elif suffix in _PROGRAM_PATCH_EXTS:
            program_files.append(norm)
        else:
            text_files.append(norm)

    return {
        "text": text_files,
        "program": program_files,
        "font": font_files,
        "text_count": len(text_files),
        "program_count": len(program_files),
        "font_count": len(font_files),
    }


def get_workspace_overview(workspace: GameWorkspace) -> Dict[str, Any]:
    """Build a detailed document-by-document progress snapshot for CLI / MCP UI."""
    manifest = workspace.load_manifest()
    docs = workspace.load_all_document_maps()

    doc_items: List[Dict[str, Any]] = []
    ready_docs = 0
    total_units = 0
    translated_units = 0

    for doc in docs:
        total_units += len(doc.units)
        t_path = workspace.translated_path(doc)
        t_exists = t_path.is_file()
        t_count = 0
        if t_exists:
            try:
                parsed = parse_anchored_text(t_path.read_text(encoding="utf-8"))
                t_count = len(parsed.entries)
            except Exception:
                t_count = 0
            if t_count >= len(doc.units) and len(doc.units) > 0:
                ready_docs += 1
            translated_units += min(t_count, len(doc.units))

        doc_items.append(
            {
                "doc_id": doc.doc_id,
                "doc_kind": doc.doc_kind,
                "rel_txt_path": doc.rel_txt_path,
                "unit_count": len(doc.units),
                "translated_exists": t_exists,
                "translated_units": t_count,
                "to_translate_path": str(workspace.to_translate_path(doc)),
                "translated_path": str(t_path),
            }
        )

    patch_files = (
        [
            str(p.relative_to(workspace.patch_output_dir).as_posix())
            for p in sorted(workspace.patch_output_dir.rglob("*"))
            if p.is_file()
        ]
        if workspace.patch_output_dir.is_dir()
        else []
    )
    patch_breakdown = classify_patch_files(patch_files, manifest.adapter_meta)

    proofread_path = workspace.root / PROOFREAD_REPORT_FILENAME
    proofread_report = None
    if proofread_path.is_file():
        try:
            proofread_report = json.loads(proofread_path.read_text(encoding="utf-8"))
        except Exception:
            proofread_report = None

    return {
        "workspace": str(workspace.root),
        "manifest": manifest.to_dict(),
        "progress": {
            "total_docs": len(docs),
            "ready_docs": ready_docs,
            "total_units": total_units,
            "translated_units": translated_units,
            "patch_files": patch_files,
            "patch_breakdown": patch_breakdown,
        },
        "documents": doc_items,
        "pipeline_state": load_pipeline_state(workspace),
        "pilot_exemplar": load_pilot_exemplar(workspace),
        "proofread_report": proofread_report,
    }


# ---------------------------------------------------------------------------
# Core Chunk Translator Helper (with Main Retry + Lead Fallback)
# ---------------------------------------------------------------------------

def _translate_single_chunk(
    doc: DocumentIR,
    chunk_units: List[TextUnit],
    *,
    primary_fn: TranslatorFn,
    fallback_fn: Optional[TranslatorFn],
    target_lang: str,
    glossary_pairs: List[Tuple[str, str]],
    style_guide_text: str,
    exemplar_text: str,
    target_encoding: str,
    term_graph: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Dict[str, str], str]:
    sys_prompt, user_prompt = _build_chunk_prompt(
        doc,
        chunk_units,
        target_lang,
        glossary_pairs,
        style_guide_text=style_guide_text,
        exemplar_text=exemplar_text,
        term_graph=term_graph,
    )
    chunk_doc = DocumentIR(
        doc_id=doc.doc_id,
        doc_kind=doc.doc_kind,
        rel_txt_path=doc.rel_txt_path,
        source_file=doc.source_file,
        encoding=doc.encoding,
        token_profile=doc.token_profile,
        units=chunk_units,
    )

    last_errors: List[ValidationIssue] = []
    last_exc: Optional[str] = None

    for attempt in range(MAX_CHUNK_RETRIES + 1):
        retry_note = ""
        if attempt > 0 and last_errors:
            err_summary = "; ".join(f"[#{e.uid or '?'}] {e.message}" for e in last_errors[:6])
            retry_note = f"\n\n【上次输出校验失败，请严格修正以下问题后重新完整输出本块】\n{err_summary}"
        try:
            raw_out = primary_fn(sys_prompt, user_prompt + retry_note)
            cleaned_out = _strip_markdown_fence(raw_out)
            issues, cleaned_map = validate_document(chunk_doc, cleaned_out, target_encoding=target_encoding)
            errs = [i for i in issues if i.severity == "error"]
            if not errs:
                return True, cleaned_map, ""
            last_errors = errs
            last_exc = None
        except Exception as exc:
            last_exc = str(exc)

    # Optional Lead model fallback before tripping circuit breaker
    if fallback_fn is not None and fallback_fn is not primary_fn:
        try:
            err_summary = last_exc or "; ".join(f"[#{e.uid or '?'}] {e.message}" for e in last_errors[:6])
            retry_note = f"\n\n【主力模型输出校验未通过（{err_summary}），请由领航模型兜底严格按锚点与控制符完整输出】"
            raw_out = fallback_fn(sys_prompt, user_prompt + retry_note)
            cleaned_out = _strip_markdown_fence(raw_out)
            issues, cleaned_map = validate_document(chunk_doc, cleaned_out, target_encoding=target_encoding)
            errs = [i for i in issues if i.severity == "error"]
            if not errs:
                return True, cleaned_map, ""
            last_errors = errs
        except Exception as exc:
            last_exc = str(exc)

    err_msg = last_exc or "; ".join(e.message for e in last_errors[:5])
    return False, {}, err_msg


# ---------------------------------------------------------------------------
# Mode B Main Orchestrator
# ---------------------------------------------------------------------------

def _chat_fn_to_translator_fn(chat_fn: ChatFn) -> TranslatorFn:
    def _tr(sys_p: str, usr_p: str) -> str:
        return chat_fn([{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}])
    return _tr


def run_mode_b(
    workspace: GameWorkspace,
    *,
    game_dir: Optional[Path | str] = None,
    adapter_name: Optional[str] = None,
    api_config: Optional[ApiConfig] = None,
    lead_api_config: Optional[ApiConfig] = None,
    db_api_config: Optional[ApiConfig] = None,
    pilot_api_config: Optional[ApiConfig] = None,
    critique_api_config: Optional[ApiConfig] = None,
    review_api_config: Optional[ApiConfig] = None,
    translator_fn: Optional[TranslatorFn] = None,
    lead_translator_fn: Optional[TranslatorFn] = None,
    db_translator_fn: Optional[TranslatorFn] = None,
    pilot_translator_fn: Optional[TranslatorFn] = None,
    critique_translator_fn: Optional[TranslatorFn] = None,
    review_translator_fn: Optional[TranslatorFn] = None,
    chat_fn: Optional[ChatFn] = None,
    lead_chat_fn: Optional[ChatFn] = None,
    db_chat_fn: Optional[ChatFn] = None,
    target_lang: str = "简体中文",
    style_hint: str = "",
    style_guide_text: str = "",
    extra_glossary_work: Optional[List[Tuple[str, str]]] = None,
    extra_glossary_global: Optional[List[Tuple[str, str]]] = None,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    epoch_max_chars: int = DEFAULT_EPOCH_MAX_CHARS,
    epoch_max_chunks: int = DEFAULT_EPOCH_MAX_CHUNKS,
    concurrency: int = 1,
    selected_doc_ids: Optional[List[str]] = None,
    direct_through: bool = False,
    pilot_approved: bool = False,
    enable_proofread: bool = False,
    proofread_database: bool = False,
    auto_inject: bool = True,
    resume: bool = True,
    pause_event: Optional[threading.Event] = None,
    extract_options: Optional[ExtractOptions] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> PipelineRunResult:
    """
    Execute Mode B dual-model pipeline (Phase 5 Multi-Lane KV-Cache Flywheel):
      1. Extract (if workspace not initialized yet and game_dir is given)
      2. Stage 1 (Lead model): Core database lock-in (skips already-locked units in
         db_core_translated.json, dense [name] chunking, short flywheel) -> refresh glossary & term_graph
      3. Stage 2 (Lead model): High-dialogue-density Top-2 Pilot Exemplar selection
         (avoids UI/control-code noise) -> saved to pilot_exemplar.json & flywheel_checkpoint.json
         -> If `direct_through=False` and `pilot_approved=False`: PAUSE (`awaiting_pilot_approval`)
      4. Stage 3A (Main model): Bulk database descriptions/messages via short flywheel
      5. Stage 3B (Main model): Scripts via Multi-Lane KV-Cache Flywheel (Layer 0 immutable prefix,
         Lane 1 warmup fork, single Epoch-level 1-hop pre-scan, tiny-map shared KV epochs,
         strict contiguous-run resume, timeline story_state, bidirectional routing, cooperative pause)
      6. Optional Stage 4 Proofread (`enable_proofread=True`)
      7. Stage 5 Validation Gate & Optional Auto-Inject
    """
    registry = create_default_registry()

    if not workspace.exists():
        if not game_dir:
            raise ValueError("工作区尚未提取，运行模式 B 时必须提供 game_dir。")
        g_path = Path(game_dir).resolve()
        if adapter_name:
            adapter = registry.get(adapter_name)
        else:
            best = registry.detect_best(g_path)
            if best is None:
                raise RuntimeError(f"未能自动识别引擎：{g_path}")
            adapter = best[0]
        adapter.extract(g_path, workspace, options=extract_options or ExtractOptions())
        mf = workspace.load_manifest()
        if mf.stats.get("database_documents", 0) > 0:
            export_workspace_glossary(workspace)
            build_workspace_term_graph(workspace)

    manifest = workspace.load_manifest()

    # Resolve multi-turn ChatFn & legacy 2-arg TranslatorFn seamlessly
    if chat_fn is not None:
        main_chat_fn = chat_fn
        if translator_fn is None:
            translator_fn = _chat_fn_to_translator_fn(chat_fn)
    elif translator_fn is not None:
        main_chat_fn = wrap_translator_as_chat_fn(translator_fn)
    else:
        if api_config is None or not api_config.is_ready:
            raise RuntimeError("模式 B 需要已配置的主力模型 API（或传入 translator_fn / chat_fn）。")
        main_chat_fn = make_api_chat_client(api_config)
        translator_fn = make_api_translator(api_config)

    if lead_chat_fn is not None:
        eff_lead_chat_fn = lead_chat_fn
        if lead_translator_fn is None:
            lead_translator_fn = _chat_fn_to_translator_fn(lead_chat_fn)
    elif lead_translator_fn is not None:
        eff_lead_chat_fn = wrap_translator_as_chat_fn(lead_translator_fn)
    elif lead_api_config is not None and lead_api_config.is_ready:
        eff_lead_chat_fn = make_api_chat_client(lead_api_config)
        lead_translator_fn = make_api_translator(lead_api_config)
    else:
        eff_lead_chat_fn = main_chat_fn
        lead_translator_fn = translator_fn

    main_model_name = (api_config.model if api_config and api_config.model else "main")
    lead_model_name = (lead_api_config.model if lead_api_config and lead_api_config.model else "lead")

    # Resolve optional per-stage model overrides (backward compatible when omitted)
    if db_chat_fn is not None:
        eff_db_stage1_chat_fn = db_chat_fn
        eff_db_stage3a_chat_fn = db_chat_fn
        db_model_name = (db_api_config.model if db_api_config and db_api_config.model else "db")
    elif db_translator_fn is not None:
        eff_db_stage1_chat_fn = wrap_translator_as_chat_fn(db_translator_fn)
        eff_db_stage3a_chat_fn = eff_db_stage1_chat_fn
        db_model_name = (db_api_config.model if db_api_config and db_api_config.model else "db")
    elif db_api_config is not None and db_api_config.is_ready:
        eff_db_stage1_chat_fn = make_api_chat_client(db_api_config)
        eff_db_stage3a_chat_fn = eff_db_stage1_chat_fn
        db_model_name = db_api_config.model or "db"
    else:
        eff_db_stage1_chat_fn = eff_lead_chat_fn
        eff_db_stage3a_chat_fn = main_chat_fn
        db_model_name = lead_model_name

    if pilot_translator_fn is not None:
        eff_pilot_translator_fn = pilot_translator_fn
    elif pilot_api_config is not None and pilot_api_config.is_ready:
        eff_pilot_translator_fn = make_api_translator(pilot_api_config)
    else:
        eff_pilot_translator_fn = lead_translator_fn

    if critique_translator_fn is not None:
        eff_critique_translator_fn = critique_translator_fn
    elif critique_api_config is not None and critique_api_config.is_ready:
        eff_critique_translator_fn = make_api_translator(critique_api_config)
    else:
        eff_critique_translator_fn = translator_fn

    if review_translator_fn is not None:
        eff_review_translator_fn = review_translator_fn
    elif review_api_config is not None and review_api_config.is_ready:
        eff_review_translator_fn = make_api_translator(review_api_config)
    else:
        eff_review_translator_fn = lead_translator_fn

    eff_style_guide = style_guide_text.strip() or style_hint.strip()
    eff_concurrency = max(1, min(MAX_CONCURRENCY, int(concurrency or 1)))

    all_docs = workspace.load_all_document_maps()
    selected_set = set(selected_doc_ids) if selected_doc_ids else None
    target_docs = [d for d in all_docs if (selected_set is None or d.doc_id in selected_set)]
    if not target_docs:
        raise ValueError("未勾选任何待翻译文档。")

    db_docs = sorted(
        [d for d in target_docs if d.doc_kind == "database"],
        key=lambda d: (_GUIDE_DB_PRIORITY.get(d.doc_id.removeprefix("db_").lower(), 50), d.doc_id),
    )
    script_docs = sorted([d for d in target_docs if d.doc_kind != "database"], key=lambda d: d.doc_id)

    checkpoint = FlywheelCheckpoint.load(workspace)
    state_lock = threading.Lock()
    abnormal_chunks: List[Dict[str, Any]] = []
    translated_docs_count = 0
    skipped_docs_count = 0
    total_chunks = 0

    def _report_progress(phase: str, detail: str, extra: Optional[Dict[str, Any]] = None) -> None:
        with state_lock:
            payload: Dict[str, Any] = {
                "mode": "B",
                "phase": phase,
                "detail": detail,
                "concurrency": eff_concurrency,
                "direct_through": direct_through,
                "translated_docs": translated_docs_count,
                "skipped_docs": skipped_docs_count,
                "total_docs": len(target_docs),
                "total_chunks": total_chunks,
                "abnormal_chunks": list(abnormal_chunks),
                "circuit_broken": False,
            }
            if extra:
                payload.update(extra)
            save_pipeline_state(workspace, payload)
        if progress_cb:
            progress_cb(payload)

    large_l, small_l = resolve_dual_pool_lanes(eff_concurrency, enable_dual_pool=True)
    _report_progress(
        "running",
        f"启动模式 B 飞轮（总并发={eff_concurrency}路，初始分池 大{large_l}/小{small_l}·动态支援，直通={direct_through}，目标文档={len(target_docs)}）",
    )

    # ------------------------------------------------------------------
    # Stage 1: Database Core Terminology Lock-in (Lead model, Short Flywheel)
    #   - Skips units already locked in `02_extracted/db_core_translated.json`
    #   - Dense [name] chunking (3600 chars, overhead 8) + short flywheel (12k chars / 5 chunks)
    #   - Incrementally absorbs newly translated names into `glossary_pairs`
    # ------------------------------------------------------------------
    glossary_pairs = _merge_glossary_pairs(
        extra_glossary_work, _load_glossary_pairs(workspace), extra_glossary_global
    )
    term_graph = load_workspace_term_graph(workspace)
    db_core_cache = _load_db_core_cache(workspace)
    db_core_cache_dirty = False
    pending_bulk_db_docs: List[Tuple[DocumentIR, List[TextUnit], List[TextUnit]]] = []

    def _build_lead_db_tasks(
        doc: DocumentIR,
        units_to_translate: List[TextUnit],
        *,
        dense: bool,
    ) -> List[ChunkTask]:
        if not units_to_translate:
            return []
        c_max = DB_CORE_DENSE_CHUNK_CHARS if dense else chunk_chars
        c_ov = DB_CORE_DENSE_OVERHEAD if dense else 24
        chunks = _chunk_units(units_to_translate, max_chars=c_max, per_unit_overhead=c_ov)
        return [
            ChunkTask(
                chunk_key=make_chunk_key(f"{doc.doc_id}__core", c_idx),
                doc=doc,
                chunk_index=c_idx,
                chunk_total=len(chunks),
                units=cu,
                char_count=sum(len(u.source) for u in cu),
                target_encoding=doc.encoding or manifest.encoding,
                is_tiny_doc=False,
            )
            for c_idx, cu in enumerate(chunks, start=1)
        ]

    # Pre-register ALL Stage 1 core database slices upfront so the matrix & progress bar
    # show the exact total slice count from chunk 0 (no 2 -> 3 -> 4 growing denominator!).
    pre_stage1_tasks: List[ChunkTask] = []
    for doc in db_docs:
        t_path = workspace.translated_path(doc)
        if resume and t_path.is_file() and not checkpoint.has_incomplete_chunks(doc.doc_id):
            existing_issues, _ = validate_document(
                doc, t_path.read_text(encoding="utf-8"), target_encoding=doc.encoding or manifest.encoding
            )
            if not any(i.severity == "error" for i in existing_issues):
                continue
        cached_doc_core = dict(db_core_cache.get(doc.doc_id) or {}) if isinstance(db_core_cache.get(doc.doc_id), dict) else {}
        if _is_full_lead_database_doc(doc):
            unlocked = [u for u in doc.units if not (resume and u.uid in cached_doc_core)]
            all_names = all((not u.field_name or u.field_name in GLOSSARY_FIELD_NAMES) for u in unlocked)
            pre_stage1_tasks.extend(_build_lead_db_tasks(doc, unlocked, dense=all_names))
        else:
            core_u, bulk_u = _partition_database_units(doc)
            target_u = doc.units if not bulk_u else core_u
            unlocked = [u for u in target_u if not (resume and u.uid in cached_doc_core)]
            pre_stage1_tasks.extend(_build_lead_db_tasks(doc, unlocked, dense=True))
    if pre_stage1_tasks:
        checkpoint.register_chunks(pre_stage1_tasks, reset_stale_running=True)

    glossary_lock = threading.Lock()

    def _run_lead_db_wave_flywheel(
        wave_tasks: List[ChunkTask],
        *,
        wave_concurrency: int,
        phase_label: str,
    ) -> Tuple[Dict[str, Dict[str, str]], List[Dict[str, Any]], int, bool]:
        nonlocal glossary_pairs
        if not wave_tasks:
            return {}, [], 0, False

        executor_ref: List[FlywheelExecutor] = []

        def _on_lead_chunk_done(task: ChunkTask, cleaned_map: Dict[str, str]) -> None:
            nonlocal glossary_pairs
            with glossary_lock:
                glossary_pairs = _absorb_chunk_into_glossary_pairs(task.units, cleaned_map, glossary_pairs)
                cur = list(glossary_pairs)
            if executor_ref:
                executor_ref[0].update_glossary_pairs(cur)

        with glossary_lock:
            init_pairs = list(glossary_pairs)

        # Stage 1 fallback: prefer Lead model if DB uses a different model, else Main
        db_fallback_fn = (
            eff_lead_chat_fn
            if (eff_lead_chat_fn is not eff_db_stage1_chat_fn)
            else (main_chat_fn if (main_chat_fn is not eff_db_stage1_chat_fn) else None)
        )
        db_fallback_name = lead_model_name if db_fallback_fn is eff_lead_chat_fn else main_model_name

        executor = FlywheelExecutor(
            workspace,
            primary_chat_fn=eff_db_stage1_chat_fn,
            fallback_chat_fn=db_fallback_fn,
            primary_model_name=db_model_name,
            fallback_model_name=db_fallback_name,
            target_lang=target_lang,
            doc_kind="database",
            token_profile=(wave_tasks[0].doc.token_profile if wave_tasks else manifest.engine_family),
            style_guide_text=eff_style_guide,
            glossary_pairs=init_pairs,
            term_graph=term_graph,
            concurrency=max(1, wave_concurrency),
            enable_dual_pool=False,
            epoch_max_chars=DB_FLYWHEEL_EPOCH_CHARS,
            epoch_max_chunks=DB_FLYWHEEL_EPOCH_CHUNKS,
            allow_tiny_shared=False,
            enable_story_summary=False,
            resume=resume,
            pause_event=pause_event,
            checkpoint=checkpoint,
            on_chunk_done=_on_lead_chunk_done,
            progress_cb=lambda _ph, dt: _report_progress("pilot_database", f"[{phase_label}] {dt}"),
        )
        executor_ref.append(executor)
        fw_res = executor.run(wave_tasks)
        return fw_res.doc_translations, fw_res.abnormal_chunks, fw_res.completed_chunks + len(fw_res.abnormal_chunks), fw_res.paused

    # Partition db_docs into 4 dependency-ordered waves:
    #   Wave 1 (strict serial):   actors -> classes -> system -> mapinfos
    #   Wave 2 (parallel <=3):    skills || states || enemies
    #   Wave 3A (parallel <=2):   weapons || armors
    #   Wave 3B (parallel <=3):   items & any other remaining database tables
    wave_buckets: List[Tuple[str, int, List[DocumentIR]]] = [
        ("领航·Wave1 核心底座", 1, []),
        ("领航·Wave2 战斗词根", min(eff_concurrency, 3), []),
        ("领航·Wave3A 装备词根", min(eff_concurrency, 2), []),
        ("领航·Wave3B 道具收尾", min(eff_concurrency, 3), []),
    ]
    for doc in db_docs:
        stem = doc.doc_id.removeprefix("db_").lower()
        if stem in STAGE1_WAVE1_STEMS:
            wave_buckets[0][2].append(doc)
        elif stem in STAGE1_WAVE2_STEMS:
            wave_buckets[1][2].append(doc)
        elif stem in STAGE1_WAVE3A_STEMS:
            wave_buckets[2][2].append(doc)
        else:
            wave_buckets[3][2].append(doc)

    for wave_label, wave_conc, wave_docs in wave_buckets:
        if not wave_docs:
            continue

        # Prepare per-doc metadata & tasks for this wave
        wave_plan: List[Tuple[DocumentIR, str, Dict[str, str], List[TextUnit], List[TextUnit], List[ChunkTask]]] = []
        wave_all_tasks: List[ChunkTask] = []

        for doc in wave_docs:
            t_path = workspace.translated_path(doc)
            if resume and t_path.is_file() and not checkpoint.has_incomplete_chunks(doc.doc_id):
                existing_issues, _ = validate_document(
                    doc, t_path.read_text(encoding="utf-8"), target_encoding=doc.encoding or manifest.encoding
                )
                if not any(i.severity == "error" for i in existing_issues):
                    skipped_docs_count += 1
                    continue

            cached_doc_core = (
                dict(db_core_cache.get(doc.doc_id) or {})
                if isinstance(db_core_cache.get(doc.doc_id), dict)
                else {}
            )

            if _is_full_lead_database_doc(doc):
                unlocked_units = [u for u in doc.units if not (resume and u.uid in cached_doc_core)]
                all_names = all((not u.field_name or u.field_name in GLOSSARY_FIELD_NAMES) for u in unlocked_units)
                doc_tasks = _build_lead_db_tasks(doc, unlocked_units, dense=all_names)
                wave_plan.append((doc, "full", cached_doc_core, doc.units, [], doc_tasks))
                wave_all_tasks.extend(doc_tasks)
            else:
                core_units, bulk_units = _partition_database_units(doc)
                if not bulk_units:
                    unlocked_units = [u for u in doc.units if not (resume and u.uid in cached_doc_core)]
                    doc_tasks = _build_lead_db_tasks(doc, unlocked_units, dense=True)
                    wave_plan.append((doc, "core_only", cached_doc_core, doc.units, [], doc_tasks))
                    wave_all_tasks.extend(doc_tasks)
                else:
                    unlocked_core = [u for u in core_units if not (resume and u.uid in cached_doc_core)]
                    doc_tasks = _build_lead_db_tasks(doc, unlocked_core, dense=True)
                    wave_plan.append((doc, "split", cached_doc_core, core_units, bulk_units, doc_tasks))
                    wave_all_tasks.extend(doc_tasks)

        if not wave_plan:
            continue

        # Wave 1 runs strictly doc-by-doc serial so each table's locked terms immediately feed the next table;
        # Waves 2 / 3A / 3B run all wave tasks in one multi-lane FlywheelExecutor (layer-0 warmup fork + wave barrier).
        if wave_conc <= 1:
            for doc, mode_kind, cached_doc_core, core_units, bulk_units, doc_tasks in wave_plan:
                doc_tr_map: Dict[str, str] = {}
                doc_abn: List[Dict[str, Any]] = []
                if doc_tasks:
                    tr_by_doc, doc_abn, c_cnt, paused = _run_lead_db_wave_flywheel(
                        doc_tasks, wave_concurrency=1, phase_label=wave_label
                    )
                    total_chunks += c_cnt
                    abnormal_chunks.extend(doc_abn)
                    doc_tr_map = tr_by_doc.get(doc.doc_id) or {}
                    if mode_kind == "split" and doc_tr_map:
                        db_core_cache[doc.doc_id] = {**cached_doc_core, **doc_tr_map}
                        db_core_cache_dirty = True
                    if paused:
                        if db_core_cache_dirty:
                            _save_db_core_cache(workspace, db_core_cache)
                        res = PipelineRunResult(
                            ok=True,
                            mode="B",
                            state="paused",
                            workspace=str(workspace.root),
                            translated_docs=translated_docs_count,
                            skipped_docs=skipped_docs_count,
                            total_chunks=total_chunks,
                            abnormal_chunks=abnormal_chunks,
                            message="模式 B 已在核心数据库阶段安全暂停，断点已原子落盘。",
                        )
                        save_pipeline_state(workspace, res.to_dict())
                        return res

                if mode_kind in ("full", "core_only"):
                    doc_map = {**cached_doc_core, **doc_tr_map}
                    for u in doc.units:
                        doc_map.setdefault(u.uid, u.source)
                    _write_document_units(workspace, doc, doc_map)
                    if not doc_abn:
                        translated_docs_count += 1
                else:
                    pending_bulk_db_docs.append((doc, core_units, bulk_units))
        else:
            tr_by_doc: Dict[str, Dict[str, str]] = {}
            wave_abn: List[Dict[str, Any]] = []
            paused = False
            if wave_all_tasks:
                tr_by_doc, wave_abn, c_cnt, paused = _run_lead_db_wave_flywheel(
                    wave_all_tasks, wave_concurrency=wave_conc, phase_label=wave_label
                )
                total_chunks += c_cnt
                abnormal_chunks.extend(wave_abn)

            abn_doc_ids = {str(a.get("doc_id") or "") for a in wave_abn}
            for doc, mode_kind, cached_doc_core, core_units, bulk_units, _doc_tasks in wave_plan:
                doc_tr_map = tr_by_doc.get(doc.doc_id) or {}
                if mode_kind == "split":
                    if doc_tr_map:
                        db_core_cache[doc.doc_id] = {**cached_doc_core, **doc_tr_map}
                        db_core_cache_dirty = True
                    if not paused:
                        pending_bulk_db_docs.append((doc, core_units, bulk_units))
                elif not paused:
                    doc_map = {**cached_doc_core, **doc_tr_map}
                    for u in doc.units:
                        doc_map.setdefault(u.uid, u.source)
                    _write_document_units(workspace, doc, doc_map)
                    if doc.doc_id not in abn_doc_ids:
                        translated_docs_count += 1

            if paused:
                if db_core_cache_dirty:
                    _save_db_core_cache(workspace, db_core_cache)
                res = PipelineRunResult(
                    ok=True,
                    mode="B",
                    state="paused",
                    workspace=str(workspace.root),
                    translated_docs=translated_docs_count,
                    skipped_docs=skipped_docs_count,
                    total_chunks=total_chunks,
                    abnormal_chunks=abnormal_chunks,
                    message=f"模式 B 已在 {wave_label} 阶段安全暂停，断点已原子落盘。",
                )
                save_pipeline_state(workspace, res.to_dict())
                return res

    if db_core_cache_dirty:
        _save_db_core_cache(workspace, db_core_cache)

    if db_docs or manifest.stats.get("database_documents", 0) > 0:
        _enrich_glossary_from_translated_database(workspace)
        pending_bulk_ids = {d.doc_id for d, _, _ in pending_bulk_db_docs}
        stage1_ready_db_ids = [d.doc_id for d in db_docs if d.doc_id not in pending_bulk_ids]
        if proofread_database and script_docs:
            seen_db_ids = set(stage1_ready_db_ids) | pending_bulk_ids
            for d in all_docs:
                if d.doc_kind == "database" and d.doc_id not in seen_db_ids and workspace.translated_path(d).is_file():
                    stage1_ready_db_ids.append(d.doc_id)
                    seen_db_ids.add(d.doc_id)
        if proofread_database and stage1_ready_db_ids and not abnormal_chunks:
            _report_progress("proofread", "启动核心数据库双模型校对（代码硬检 + 挑刺 → 终审复核）")
            db_pr_res = run_proofread(
                workspace,
                main_translator_fn=eff_critique_translator_fn,
                lead_translator_fn=eff_review_translator_fn,
                selected_doc_ids=stage1_ready_db_ids,
                style_guide_text=eff_style_guide,
                target_lang=target_lang,
                chunk_chars=chunk_chars,
                concurrency=eff_concurrency,
                scope="database",
                resume=resume,
                pause_event=pause_event,
                progress_cb=lambda st: _report_progress(st["phase"], st["detail"]),
                checkpoint=checkpoint,
            )
            db_pr_failed = int(db_pr_res.get("failed_chunks") or 0)
            if db_pr_res.get("paused") or db_pr_failed > 0:
                is_failed = db_pr_failed > 0 and not db_pr_res.get("paused")
                res = PipelineRunResult(
                    ok=not is_failed,
                    mode="B",
                    state="circuit_broken" if is_failed else "paused",
                    workspace=str(workspace.root),
                    translated_docs=translated_docs_count,
                    skipped_docs=skipped_docs_count,
                    total_chunks=total_chunks,
                    abnormal_chunks=abnormal_chunks,
                    circuit_broken=is_failed,
                    message=(
                        f"核心数据库校对/审核未全部完成（失败 {db_pr_failed} 块），已暂停进入后续翻译。"
                        if is_failed
                        else "模式 B 已在核心数据库校对阶段安全暂停，断点已原子落盘。"
                    ),
                )
                save_pipeline_state(workspace, res.to_dict())
                return res
            _enrich_glossary_from_translated_database(workspace)
        glossary_pairs = _merge_glossary_pairs(
            extra_glossary_work, _load_glossary_pairs(workspace), extra_glossary_global
        )
        term_graph = load_workspace_term_graph(workspace)

    # ------------------------------------------------------------------
    # Stage 2: Lead Pilot Exemplar (High-Dialogue-Density Top-2 Selection)
    # ------------------------------------------------------------------
    exemplar_data = load_pilot_exemplar(workspace)
    exemplar_text = str(exemplar_data.get("exemplar_text") or "") if exemplar_data else ""
    pilot_source_block = str(exemplar_data.get("pilot_source_block") or "") if exemplar_data else ""
    pilot_target_block = str(exemplar_data.get("pilot_target_block") or "") if exemplar_data else ""

    if script_docs and not exemplar_text:
        db_docs_all = [d for d in all_docs if d.doc_kind == "database"]
        core_actors = _extract_core_actor_names(db_docs_all, limit=12)
        top_protags = _rank_protagonists_by_script_frequency(db_docs_all, script_docs, top_k=5)
        candidates = _select_pilot_candidates(
            script_docs,
            chunk_chars=chunk_chars,
            max_units=12,
            max_candidates=2,
            core_actor_names=core_actors,
            top_protagonists=top_protags,
        )
        if not candidates:
            sample_doc = script_docs[0]
            candidates = [(sample_doc, 1, 1, sample_doc.units[: min(12, len(sample_doc.units))])]

        ok_p = False
        pilot_map: Dict[str, str] = {}
        err_msg = ""
        chosen_doc = candidates[0][0]
        chosen_c_idx = candidates[0][1]
        chosen_units = candidates[0][3]

        for cand_rank, (cand_doc, cand_c_idx, _cand_total, cand_units) in enumerate(candidates, start=1):
            total_chunks += 1
            _report_progress(
                "pilot_exemplar",
                f"[领航·标杆精选 #{cand_rank}] 抽样 {cand_doc.doc_id} 块#{cand_c_idx}（{len(cand_units)} 条高对白密度文本）",
            )
            ok_p, pilot_map, err_msg = _translate_single_chunk(
                cand_doc,
                cand_units,
                primary_fn=eff_pilot_translator_fn,
                fallback_fn=translator_fn if (translator_fn is not eff_pilot_translator_fn) else None,
                target_lang=target_lang,
                glossary_pairs=glossary_pairs,
                style_guide_text=eff_style_guide,
                exemplar_text="",
                target_encoding=cand_doc.encoding or manifest.encoding,
                term_graph=term_graph,
            )
            chosen_doc = cand_doc
            chosen_c_idx = cand_c_idx
            chosen_units = cand_units
            if ok_p:
                break

        if not ok_p:
            abnormal_chunks.append(
                {
                    "doc_id": chosen_doc.doc_id,
                    "rel_txt_path": chosen_doc.rel_txt_path,
                    "chunk_index": chosen_c_idx,
                    "chunk_total": 1,
                    "uids": [u.uid for u in chosen_units],
                    "error": f"领航试翻失败：{err_msg}",
                }
            )
            res = PipelineRunResult(
                ok=False,
                mode="B",
                state="circuit_broken",
                workspace=str(workspace.root),
                translated_docs=translated_docs_count,
                skipped_docs=skipped_docs_count,
                total_chunks=total_chunks,
                abnormal_chunks=abnormal_chunks,
                circuit_broken=True,
                message=f"领航试翻阶段触发熔断：{err_msg}",
            )
            save_pipeline_state(workspace, res.to_dict())
            return res

        spk_tr_map: Dict[str, str] = {}
        for item in glossary_pairs or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                s_k, s_v = str(item[0] or "").strip(), str(item[1] or "").strip()
            elif isinstance(item, dict):
                s_k, s_v = str(item.get("src") or "").strip(), str(item.get("dst") or "").strip()
            else:
                continue
            if s_k and s_v and s_k not in spk_tr_map:
                spk_tr_map[s_k] = s_v

        sample_pairs: List[Dict[str, str]] = []
        ex_lines: List[str] = []
        target_units: List[TextUnit] = []
        for u in chosen_units:
            src_spk = f"【{u.speaker}】" if u.speaker else ""
            tr_spk_name = spk_tr_map.get(u.speaker, u.speaker) if u.speaker else None
            tr_spk = f"【{tr_spk_name}】" if tr_spk_name else ""
            tr = pilot_map.get(u.uid, u.source)
            sample_pairs.append(
                {
                    "uid": u.uid,
                    "speaker": u.speaker or "",
                    "target_speaker": tr_spk_name or "",
                    "source": u.source,
                    "target": tr,
                }
            )
            ex_lines.append(f"原文：[#{u.uid}] {src_spk}{u.source}\n译文：[#{u.uid}] {tr_spk}{tr}")
            target_units.append(
                TextUnit(
                    uid=u.uid,
                    source=tr,
                    speaker=tr_spk_name,
                    field_name=u.field_name,
                    context=u.context,
                    tokens=list(u.tokens),
                    meta=dict(u.meta),
                )
            )

        src_doc_ir = DocumentIR(
            doc_id=chosen_doc.doc_id,
            doc_kind=chosen_doc.doc_kind,
            rel_txt_path=chosen_doc.rel_txt_path,
            source_file=chosen_doc.source_file,
            encoding=chosen_doc.encoding,
            token_profile=chosen_doc.token_profile,
            units=chosen_units,
        )
        tgt_doc_ir = DocumentIR(
            doc_id=chosen_doc.doc_id,
            doc_kind=chosen_doc.doc_kind,
            rel_txt_path=chosen_doc.rel_txt_path,
            source_file=chosen_doc.source_file,
            encoding=chosen_doc.encoding,
            token_profile=chosen_doc.token_profile,
            units=target_units,
        )
        pilot_source_block = format_anchored_text(src_doc_ir, include_header=False)
        pilot_target_block = format_anchored_text(tgt_doc_ir, include_header=False)
        pilot_chunk_key = make_chunk_key(chosen_doc.doc_id, chosen_c_idx)
        checkpoint.set_pilot_chunk_key(pilot_chunk_key)

        exemplar_text = "\n\n".join(ex_lines)
        exemplar_data = {
            "doc_id": chosen_doc.doc_id,
            "rel_txt_path": chosen_doc.rel_txt_path,
            "chunk_index": chosen_c_idx,
            "pilot_chunk_key": pilot_chunk_key,
            "approved": bool(direct_through or pilot_approved),
            "created_at": _now_iso(),
            "pairs": sample_pairs,
            "exemplar_text": exemplar_text,
            "pilot_source_block": pilot_source_block,
            "pilot_target_block": pilot_target_block,
        }
        save_pilot_exemplar(workspace, exemplar_data)

    # Anti-burnout gate: pause after Lead pilot unless direct_through or explicitly approved
    if (script_docs or pending_bulk_db_docs) and not direct_through and not pilot_approved:
        if (exemplar_data and not exemplar_data.get("approved")) or (not script_docs and pending_bulk_db_docs):
            msg = (
                "领航试翻与核心词名锁死已完成（防呆模式默认不直通）。请在面板预览标杆译文与术语表，"
                "确认文风无误后点击「批准标杆并继续全量翻译」。"
            )
            res = PipelineRunResult(
                ok=True,
                mode="B",
                state="awaiting_pilot_approval",
                workspace=str(workspace.root),
                translated_docs=translated_docs_count,
                skipped_docs=skipped_docs_count,
                total_chunks=total_chunks,
                awaiting_pilot_approval=True,
                pilot_preview=exemplar_data,
                message=msg,
            )
            save_pipeline_state(workspace, res.to_dict())
            return res

    if exemplar_data and (direct_through or pilot_approved) and not exemplar_data.get("approved"):
        exemplar_data["approved"] = True
        save_pilot_exemplar(workspace, exemplar_data)

    # ------------------------------------------------------------------
    # Stage 3A: Main Model Bulk Database Descriptions/Messages (Short Flywheel)
    # ------------------------------------------------------------------
    if pending_bulk_db_docs:
        bulk_tasks: List[ChunkTask] = []
        bulk_core_maps: Dict[str, Dict[str, str]] = {}
        bulk_doc_by_id: Dict[str, DocumentIR] = {}
        for doc, _core_units, bulk_units in pending_bulk_db_docs:
            bulk_core_maps[doc.doc_id] = dict(db_core_cache.get(doc.doc_id) or {})
            bulk_doc_by_id[doc.doc_id] = doc
            chunks = _chunk_units(bulk_units, max_chars=chunk_chars)
            for c_idx, cu in enumerate(chunks, start=1):
                bulk_tasks.append(
                    ChunkTask(
                        chunk_key=make_chunk_key(doc.doc_id, c_idx),
                        doc=doc,
                        chunk_index=c_idx,
                        chunk_total=len(chunks),
                        units=cu,
                        char_count=sum(len(u.source) for u in cu),
                        target_encoding=doc.encoding or manifest.encoding,
                        is_tiny_doc=False,
                    )
                )

        flushed_bulk_ids: set[str] = set()

        def _on_bulk_doc_complete(doc: DocumentIR, bulk_map: Dict[str, str]) -> None:
            merged_map = {**bulk_core_maps.get(doc.doc_id, {}), **bulk_map}
            _write_document_units(workspace, doc, merged_map)
            flushed_bulk_ids.add(doc.doc_id)

        db_executor = FlywheelExecutor(
            workspace,
            primary_chat_fn=eff_db_stage3a_chat_fn,
            fallback_chat_fn=eff_lead_chat_fn if (eff_lead_chat_fn is not eff_db_stage3a_chat_fn) else None,
            primary_model_name=db_model_name if db_api_config is not None else main_model_name,
            fallback_model_name=lead_model_name,
            target_lang=target_lang,
            doc_kind="database",
            token_profile=(bulk_tasks[0].doc.token_profile if bulk_tasks else manifest.engine_family),
            style_guide_text=eff_style_guide,
            glossary_pairs=glossary_pairs,
            term_graph=term_graph,
            concurrency=eff_concurrency,
            epoch_max_chars=DB_FLYWHEEL_EPOCH_CHARS,
            epoch_max_chunks=DB_FLYWHEEL_EPOCH_CHUNKS,
            allow_tiny_shared=False,
            enable_story_summary=False,
            resume=resume,
            pause_event=pause_event,
            checkpoint=checkpoint,
            on_doc_complete=_on_bulk_doc_complete,
            progress_cb=lambda ph, dt: _report_progress(ph, dt),
        )
        db_fw_res = db_executor.run(bulk_tasks)
        total_chunks += db_fw_res.completed_chunks + len(db_fw_res.abnormal_chunks)
        abnormal_chunks.extend(db_fw_res.abnormal_chunks)
        translated_docs_count += len(flushed_bulk_ids)

        if db_fw_res.paused:
            res = PipelineRunResult(
                ok=True,
                mode="B",
                state="paused",
                workspace=str(workspace.root),
                translated_docs=translated_docs_count,
                skipped_docs=skipped_docs_count,
                total_chunks=total_chunks,
                abnormal_chunks=abnormal_chunks,
                message="模式 B 已在数据库描述飞轮阶段安全暂停，断点已原子落盘。",
            )
            save_pipeline_state(workspace, res.to_dict())
            return res

        # Write partial fallback for any bulk doc that had abnormal chunks so Mode A can fix it
        for did, doc in bulk_doc_by_id.items():
            if did not in flushed_bulk_ids:
                partial = db_fw_res.doc_translations.get(did) or {}
                merged_map = {**bulk_core_maps.get(did, {}), **partial}
                for u in doc.units:
                    merged_map.setdefault(u.uid, u.source)
                _write_document_units(workspace, doc, merged_map)

        _enrich_glossary_from_translated_database(workspace)
        if proofread_database and bulk_doc_by_id and not abnormal_chunks:
            _report_progress("proofread", "启动批量数据库双模型校对（代码硬检 + 挑刺 → 终审复核）")
            bulk_pr_res = run_proofread(
                workspace,
                main_translator_fn=eff_critique_translator_fn,
                lead_translator_fn=eff_review_translator_fn,
                selected_doc_ids=list(bulk_doc_by_id.keys()),
                style_guide_text=eff_style_guide,
                target_lang=target_lang,
                chunk_chars=chunk_chars,
                concurrency=eff_concurrency,
                scope="database",
                resume=resume,
                pause_event=pause_event,
                progress_cb=lambda st: _report_progress(st["phase"], st["detail"]),
                checkpoint=checkpoint,
            )
            bulk_pr_failed = int(bulk_pr_res.get("failed_chunks") or 0)
            if bulk_pr_res.get("paused") or bulk_pr_failed > 0:
                is_failed = bulk_pr_failed > 0 and not bulk_pr_res.get("paused")
                res = PipelineRunResult(
                    ok=not is_failed,
                    mode="B",
                    state="circuit_broken" if is_failed else "paused",
                    workspace=str(workspace.root),
                    translated_docs=translated_docs_count,
                    skipped_docs=skipped_docs_count,
                    total_chunks=total_chunks,
                    abnormal_chunks=abnormal_chunks,
                    circuit_broken=is_failed,
                    message=(
                        f"批量数据库校对/审核未全部完成（失败 {bulk_pr_failed} 块），已暂停进入正式剧情翻译。"
                        if is_failed
                        else "模式 B 已在批量数据库校对阶段安全暂停，断点已原子落盘。"
                    ),
                )
                save_pipeline_state(workspace, res.to_dict())
                return res
            _enrich_glossary_from_translated_database(workspace)
        glossary_pairs = _merge_glossary_pairs(
            extra_glossary_work, _load_glossary_pairs(workspace), extra_glossary_global
        )
        term_graph = load_workspace_term_graph(workspace)

    # ------------------------------------------------------------------
    # Stage 3B: Main Model Script Batch Translation (Multi-Lane KV Flywheel)
    # ------------------------------------------------------------------
    script_tasks: List[ChunkTask] = []
    pending_script_docs: Dict[str, DocumentIR] = {}
    map_display_names = _load_map_display_names(all_docs)

    for doc in script_docs:
        t_path = workspace.translated_path(doc)
        if resume and t_path.is_file() and not checkpoint.has_incomplete_chunks(doc.doc_id):
            existing_issues, _ = validate_document(
                doc, t_path.read_text(encoding="utf-8"), target_encoding=doc.encoding or manifest.encoding
            )
            if not any(i.severity == "error" for i in existing_issues):
                skipped_docs_count += 1
                continue

        pending_script_docs[doc.doc_id] = doc
        event_chunks = _chunk_units_event_aware(doc, max_chars=chunk_chars)
        has_event_groups = any(bool(eg) for _, eg in event_chunks)
        ev_chunk_counts: Dict[str, int] = {}
        if has_event_groups:
            for _, eg in event_chunks:
                ev_chunk_counts[eg] = ev_chunk_counts.get(eg, 0) + 1

        total_doc_chars = sum(len(u.source) for u in doc.units)
        doc_region = _infer_map_region_bucket(doc, map_display_names)

        for c_idx, (cu, ev_group) in enumerate(event_chunks, start=1):
            c_chars = sum(len(u.source) for u in cu)
            if has_event_groups:
                is_tiny = (ev_chunk_counts.get(ev_group, 0) == 1 and c_chars < DEFAULT_TINY_DOC_THRESHOLD_CHARS)
                region = "__ce_tiny__" if is_tiny else ev_group
            else:
                is_tiny = (len(event_chunks) == 1 and total_doc_chars < DEFAULT_TINY_DOC_THRESHOLD_CHARS)
                region = doc_region
            script_tasks.append(
                ChunkTask(
                    chunk_key=make_chunk_key(doc.doc_id, c_idx),
                    doc=doc,
                    chunk_index=c_idx,
                    chunk_total=len(event_chunks),
                    units=cu,
                    char_count=c_chars,
                    target_encoding=doc.encoding or manifest.encoding,
                    is_tiny_doc=is_tiny,
                    event_group=ev_group,
                    map_region=region,
                    pool="small" if is_tiny else "large",
                )
            )

    if script_tasks:
        flushed_script_ids: set[str] = set()

        def _on_script_doc_complete(doc: DocumentIR, tr_map: Dict[str, str]) -> None:
            _write_document_units(workspace, doc, tr_map)
            flushed_script_ids.add(doc.doc_id)

        script_executor = FlywheelExecutor(
            workspace,
            primary_chat_fn=main_chat_fn,
            fallback_chat_fn=eff_lead_chat_fn if (eff_lead_chat_fn is not main_chat_fn) else None,
            primary_model_name=main_model_name,
            fallback_model_name=lead_model_name,
            target_lang=target_lang,
            doc_kind="script",
            token_profile=(script_tasks[0].doc.token_profile if script_tasks else manifest.engine_family),
            style_guide_text=eff_style_guide,
            glossary_pairs=glossary_pairs,
            term_graph=term_graph,
            pilot_source_block=pilot_source_block,
            pilot_target_block=pilot_target_block,
            exemplar_text=exemplar_text,
            concurrency=eff_concurrency,
            enable_dual_pool=True,
            epoch_max_chars=epoch_max_chars,
            epoch_max_chunks=epoch_max_chunks,
            tiny_doc_threshold_chars=DEFAULT_TINY_DOC_THRESHOLD_CHARS,
            tiny_epoch_max_chars=DEFAULT_TINY_EPOCH_MAX_CHARS,
            allow_tiny_shared=True,
            enable_story_summary=True,
            resume=resume,
            pause_event=pause_event,
            checkpoint=checkpoint,
            on_doc_complete=_on_script_doc_complete,
            progress_cb=lambda ph, dt: _report_progress(ph, dt),
        )
        sc_fw_res = script_executor.run(script_tasks)
        total_chunks += sc_fw_res.completed_chunks + len(sc_fw_res.abnormal_chunks)
        abnormal_chunks.extend(sc_fw_res.abnormal_chunks)
        translated_docs_count += len(flushed_script_ids)

        if sc_fw_res.paused:
            res = PipelineRunResult(
                ok=True,
                mode="B",
                state="paused",
                workspace=str(workspace.root),
                translated_docs=translated_docs_count,
                skipped_docs=skipped_docs_count,
                total_chunks=total_chunks,
                abnormal_chunks=abnormal_chunks,
                message="模式 B 已在剧情飞轮阶段安全暂停，已完成切片与断点已原子落盘。",
            )
            save_pipeline_state(workspace, res.to_dict())
            return res

        # Write partial fallback for any script doc that had abnormal chunks so Mode A can fix it
        for did, doc in pending_script_docs.items():
            if did not in flushed_script_ids:
                partial = sc_fw_res.doc_translations.get(did) or {}
                merged_map = dict(partial)
                for u in doc.units:
                    merged_map.setdefault(u.uid, u.source)
                _write_document_units(workspace, doc, merged_map)

    # ------------------------------------------------------------------
    # Stage 4: Optional Dual-Model Proofread (Main Critiques -> Lead Reviews)
    # ------------------------------------------------------------------
    proofread_summary: Optional[Dict[str, Any]] = None
    if enable_proofread and not abnormal_chunks:
        _report_progress("proofread", "启动正文双模型校对（挑刺 → 领航带上下文复核）")
        proofread_summary = run_proofread(
            workspace,
            main_translator_fn=eff_critique_translator_fn,
            lead_translator_fn=eff_review_translator_fn,
            selected_doc_ids=[d.doc_id for d in target_docs],
            style_guide_text=eff_style_guide,
            target_lang=target_lang,
            chunk_chars=chunk_chars,
            concurrency=eff_concurrency,
            scope="script",
            resume=resume,
            pause_event=pause_event,
            progress_cb=lambda st: _report_progress(st["phase"], st["detail"]),
            checkpoint=checkpoint,
        )

    # ------------------------------------------------------------------
    # Stage 5: Validation Gate & Optional Auto-Inject
    # ------------------------------------------------------------------
    if abnormal_chunks:
        msg = (
            f"模式 B 触发熔断：异常块 {len(abnormal_chunks)} 个。"
            "已暂停自动回封，请切回模式 A 修复 04_translated/ 后执行 validate 与 inject。"
        )
        res = PipelineRunResult(
            ok=False,
            mode="B",
            state="circuit_broken",
            workspace=str(workspace.root),
            translated_docs=translated_docs_count,
            skipped_docs=skipped_docs_count,
            total_chunks=total_chunks,
            abnormal_chunks=abnormal_chunks,
            validation_errors=len(abnormal_chunks),
            circuit_broken=True,
            proofread_summary=proofread_summary,
            message=msg,
        )
        save_pipeline_state(workspace, res.to_dict())
        return res

    # If user only selected a subset of docs, validate selected docs; only auto-inject if full workspace passes
    report, translated_all = validate_workspace(workspace)
    is_partial_selection = selected_set is not None and len(selected_set) < len(all_docs)

    if is_partial_selection and not report.ok:
        # Check whether the selected docs themselves passed validation
        selected_errors = [e for e in report.errors if e.doc_id in selected_set]
        if selected_errors:
            msg = f"所选路线翻译校验发现 {len(selected_errors)} 处错误，已熔断暂停。"
            res = PipelineRunResult(
                ok=False,
                mode="B",
                state="circuit_broken",
                workspace=str(workspace.root),
                translated_docs=translated_docs_count,
                skipped_docs=skipped_docs_count,
                total_chunks=total_chunks,
                validation_errors=len(selected_errors),
                circuit_broken=True,
                proofread_summary=proofread_summary,
                message=msg,
            )
            save_pipeline_state(workspace, res.to_dict())
            return res

        msg = (
            f"已勾选的 {len(target_docs)} 份文档翻译与校验全部通过（翻译 {translated_docs_count} 份，跳过 {skipped_docs_count} 份）；"
            "因其余未勾选路线尚未翻译，暂未执行全量回封。"
        )
        res = PipelineRunResult(
            ok=True,
            mode="B",
            state="extracted",
            workspace=str(workspace.root),
            translated_docs=translated_docs_count,
            skipped_docs=skipped_docs_count,
            total_chunks=total_chunks,
            validation_errors=0,
            proofread_summary=proofread_summary,
            message=msg,
        )
        save_pipeline_state(workspace, res.to_dict())
        return res

    if not report.ok:
        msg = f"全量校验发现 {len(report.errors)} 处错误，已熔断拦截回封。"
        res = PipelineRunResult(
            ok=False,
            mode="B",
            state="circuit_broken",
            workspace=str(workspace.root),
            translated_docs=translated_docs_count,
            skipped_docs=skipped_docs_count,
            total_chunks=total_chunks,
            validation_errors=len(report.errors),
            circuit_broken=True,
            proofread_summary=proofread_summary,
            message=msg,
        )
        save_pipeline_state(workspace, res.to_dict())
        return res

    workspace.save_manifest(manifest, new_state="validated")
    outputs: List[str] = []
    if auto_inject:
        adapter = registry.get(manifest.adapter_name)
        inject_extra: Dict[str, Any] = {}
        if manifest.adapter_name == "bgi_native":
            rf = manifest.adapter_meta.get("rpg_font") if isinstance(manifest.adapter_meta, dict) else None
            if isinstance(rf, dict):
                from adapters.adv.bgi_native import resolve_bgi_font_name

                inject_extra["font_name"] = resolve_bgi_font_name(
                    font_name=rf.get("font_name"),
                    font_preset=rf.get("preset") or rf.get("ui_preset"),
                    font_custom=rf.get("custom") or rf.get("ui_custom"),
                )
        out_files = adapter.inject(workspace, translated_all, options=InjectOptions(extra=inject_extra))
        outputs = [str(p) for p in out_files]

    final_state = workspace.load_manifest().state
    pr_note = ""
    if proofread_summary:
        pr_note = f"，校对挑刺 {proofread_summary['total_flagged']} 条/领航采纳 {proofread_summary['total_applied']} 条"

    res = PipelineRunResult(
        ok=True,
        mode="B",
        state=final_state,
        workspace=str(workspace.root),
        translated_docs=translated_docs_count,
        skipped_docs=skipped_docs_count,
        total_chunks=total_chunks,
        validation_errors=0,
        outputs=outputs,
        proofread_summary=proofread_summary,
        message=(
            f"模式 B 全链路完成：翻译 {translated_docs_count} 份（跳过 {skipped_docs_count} 份）{pr_note}，"
            f"校验 0 错误，回封产出 {len(outputs)} 个补丁文件。"
            if auto_inject
            else f"模式 B 翻译与校验全部通过（翻译 {translated_docs_count} 份{pr_note}，未自动回封）。"
        ),
    )
    save_pipeline_state(workspace, res.to_dict())
    return res
