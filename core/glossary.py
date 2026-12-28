"""Automatic glossary/terminology index exporter from database documents."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_GLOSSARY_NOISE_RE = re.compile(r"^[\s\-=_━─~*#+./\\|0-9()\[\]{}■□◆◇●○★☆？?！!:：;；,，。]+$")
_ENGINE_PREFIX_RE = re.compile(r"^(?:[Ll][Vv][\d?？]+\s+|✖\s*)")
_CONCRETE_AMOUNT_RE = re.compile(r"^[0-9０-９]+(?:\.[0-9０-９]+)?(?:万|千|百|億|G|ゴールド|円|%|％)")
_KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
_GENERIC_WORK_INFOS = frozenset({"", "通用", "通用词", "常见词", "常用词", "基础词"})

from .ir_codec import extract_unit_text, parse_anchored_text
from .workspace import GameWorkspace


def strip_engine_prefix(text: str) -> str:
    """Strip RPG Maker internal prefixes such as `Lv4 `, `Lv25 `, `✖`."""
    return _ENGINE_PREFIX_RE.sub("", (text or "").strip()).strip()


def strip_engine_prefix_target(text: str) -> str:
    """Strip matching engine prefix from a translated target when deriving a bare term."""
    return _ENGINE_PREFIX_RE.sub("", (text or "").strip()).strip()


def canonical_term_key(text: str) -> str:
    """
    Canonical comparison key for Plan A dedup:
      - strips engine prefixes (`LvXX `, `✖`)
      - normalizes half/fullwidth parentheses `()` -> `（）` and name separators `＝`/`・` -> `=`
      - tolerates VX Ace 16-char truncated unclosed parentheses (`？？？（記憶喪失` == `？？？（記憶喪失）`)
    """
    s = strip_engine_prefix(text)
    s = s.replace("(", "（").replace(")", "）").replace("＝", "=").replace("・", "=")
    if "（" in s and s.endswith("）"):
        s = s[:-1]
    return s.strip()


def is_low_value_work_term(src: str, dst: str, info: str = "") -> bool:
    """
    Identify dead or low-value Stage 0 Work Guide glossary terms that would waste
    dynamic 1-hop epoch quota:
      1. Slash-combined shorthand (`ヘアバンド（赤/青/黄/黒）`, `M変態度20/40/60`)
      2. Concrete numeric-amount phrases (`100万ゴールド`)
      3. Identical pure-CJK/ASCII terms with empty/generic note (`邪神 => 邪神`, `神殿 => 神殿`)
    """
    s = (src or "").strip()
    d = (dst or "").strip()
    inf = (info or "").strip()
    if not s or not d:
        return True
    if _GLOSSARY_NOISE_RE.match(s):
        return True
    if "/" in s or "／" in s:
        return True
    if _CONCRETE_AMOUNT_RE.match(s):
        return True
    if s == d and not _KANA_RE.search(s) and inf in _GENERIC_WORK_INFOS:
        return True
    return False

# Short database fields that represent canonical names (characters, items, skills, maps, enemies)
GLOSSARY_FIELD_NAMES = {
    "name",
    "speaker_name",
    "nickname",
    "displayName",
    "display_name",
    "elements",
    "skillTypes",
    "skill_types",
    "weaponTypes",
    "weapon_types",
    "armorTypes",
    "armor_types",
}


DB_CORE_CACHE_FILENAME = "db_core_translated.json"


def _load_db_core_cache(workspace: GameWorkspace) -> Dict[str, Dict[str, str]]:
    cache_path = workspace.extracted_dir / DB_CORE_CACHE_FILENAME
    if not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def export_workspace_glossary(workspace: GameWorkspace) -> Tuple[Path, Path, int]:
    """
    Build 02_extracted/glossary.json and 02_extracted/glossary.txt from all database documents.
    If 04_translated/ already contains translated database files, pairs source -> target;
    otherwise falls back to 02_extracted/db_core_translated.json (staged Lead core names)
    or exports source terms with empty target slots ready for terminology lock-in.
    """
    docs = workspace.load_all_document_maps()
    core_cache = _load_db_core_cache(workspace)
    entries: List[Dict[str, str]] = []
    seen: set[Tuple[str, str]] = set()

    for doc in docs:
        if doc.doc_kind != "database":
            continue

        translated_map: Dict[str, str] = {}
        t_path = workspace.translated_path(doc)
        if t_path.is_file():
            parsed = parse_anchored_text(t_path.read_text(encoding="utf-8"))
            for unit in doc.units:
                if unit.uid in parsed.entries:
                    translated_map[unit.uid] = extract_unit_text(
                        parsed.entries[unit.uid],
                        has_speaker_prefix=bool(unit.speaker),
                        field_name=unit.field_name,
                    )
        elif doc.doc_id in core_cache and isinstance(core_cache[doc.doc_id], dict):
            for uid, val in core_cache[doc.doc_id].items():
                if isinstance(val, str):
                    translated_map[str(uid)] = val

        category = doc.doc_id.removeprefix("db_")
        for unit in doc.units:
            # Skip long descriptions; keep canonical names or short database terms
            if unit.field_name and unit.field_name not in GLOSSARY_FIELD_NAMES:
                continue
            src = unit.source.strip()
            if not src or len(src) > 60 or "\n" in src:
                continue
            if _GLOSSARY_NOISE_RE.match(src):
                continue
            key = (category, src)
            if key in seen:
                continue
            seen.add(key)
            dst = translated_map.get(unit.uid, "").strip()
            entries.append(
                {
                    "category": category,
                    "source": src,
                    "target": dst,
                    "context": unit.context or "",
                }
            )

    # Second pass: normalize bare keys stripped of RPG Maker prefixes (`LvXX `, `✖`)
    # so story text referencing bare names (`ゾンビ`, `コカトリス`, `ジュリア`) always inherits
    # Stage 1's authoritative database translation instead of falling back to Stage 0 drafts.
    existing_sources: set[str] = {e["source"] for e in entries}
    bare_candidates: Dict[str, Dict[str, str]] = {}
    bare_order: List[str] = []
    for item in entries:
        raw_src = item["source"]
        bare_src = strip_engine_prefix(raw_src)
        if not bare_src or bare_src == raw_src or len(bare_src) < 2:
            continue
        if _GLOSSARY_NOISE_RE.match(bare_src):
            continue
        if bare_src in existing_sources:
            continue
        bare_dst = strip_engine_prefix_target(item["target"]) if item["target"] else ""
        if bare_src not in bare_candidates:
            bare_order.append(bare_src)
            bare_candidates[bare_src] = {
                "category": item["category"],
                "source": bare_src,
                "target": bare_dst,
                "context": f"{item['context']} (归一化自 {raw_src})".strip(),
            }
        elif not bare_candidates[bare_src]["target"] and bare_dst:
            bare_candidates[bare_src]["target"] = bare_dst
            bare_candidates[bare_src]["context"] = f"{item['context']} (归一化自 {raw_src})".strip()

    for bare_src in bare_order:
        entries.append(bare_candidates[bare_src])

    json_path = workspace.extracted_dir / "glossary.json"
    txt_path = workspace.extracted_dir / "glossary.txt"
    workspace.extracted_dir.mkdir(parents=True, exist_ok=True)

    json_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        f"### 术语表自动导出（共 {len(entries)} 条）",
        "### 格式：[分类] 原文 => 译文",
    ]
    for item in entries:
        tgt = item["target"] or "(待定)"
        lines.append(f"[{item['category']}] {item['source']} => {tgt}")
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return json_path, txt_path, len(entries)


def _write_workspace_glossary_files(workspace: GameWorkspace, entries: List[Dict[str, str]]) -> Tuple[Path, Path]:
    json_path = workspace.extracted_dir / "glossary.json"
    txt_path = workspace.extracted_dir / "glossary.txt"
    workspace.extracted_dir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"### 术语表自动导出（共 {len(entries)} 条）",
        "### 格式：[分类] 原文 => 译文",
    ]
    for item in entries:
        tgt = item.get("target") or "(待定)"
        lines.append(f"[{item.get('category') or 'Custom'}] {item.get('source', '')} => {tgt}")
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, txt_path


def _sync_edits_to_db_core_cache(workspace: GameWorkspace, src_to_target: Dict[str, str]) -> int:
    """Propagate user-edited database glossary targets into db_core_translated.json so Mode B locks them."""
    if not src_to_target or not workspace.exists():
        return 0
    cache = _load_db_core_cache(workspace)
    synced = 0
    for doc in workspace.load_all_document_maps():
        if doc.doc_kind != "database":
            continue
        doc_bucket = cache.get(doc.doc_id)
        if not isinstance(doc_bucket, dict):
            doc_bucket = {}
        changed = False
        for unit in doc.units:
            if unit.field_name and unit.field_name not in GLOSSARY_FIELD_NAMES:
                continue
            src = unit.source.strip()
            if src in src_to_target and src_to_target[src]:
                doc_bucket[unit.uid] = src_to_target[src]
                changed = True
                synced += 1
        if changed:
            cache[doc.doc_id] = doc_bucket
    if synced > 0:
        cache_path = workspace.extracted_dir / DB_CORE_CACHE_FILENAME
        workspace.extracted_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return synced


def load_workspace_glossary(workspace: GameWorkspace) -> List[Dict[str, str]]:
    """Load 02_extracted/glossary.json (auto-exporting if workspace exists and file is missing)."""
    json_path = workspace.extracted_dir / "glossary.json"
    if not json_path.is_file():
        if workspace.exists():
            export_workspace_glossary(workspace)
        else:
            return []
    try:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        entries = raw if isinstance(raw, list) else (raw.get("entries") if isinstance(raw, dict) else [])
        out: List[Dict[str, str]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or item.get("src") or "").strip()
            if not src:
                continue
            out.append(
                {
                    "category": str(item.get("category") or "Custom").strip(),
                    "source": src,
                    "target": str(item.get("target") or item.get("dst") or "").strip(),
                    "context": str(item.get("context") or item.get("info") or "").strip(),
                }
            )
        return out
    except Exception:
        return []


def update_workspace_glossary_entry(
    workspace: GameWorkspace,
    *,
    source: str,
    target: str,
    context: Optional[str] = None,
    category: Optional[str] = None,
) -> Dict[str, Any]:
    """Update a single entry in 02_extracted/glossary.json (matched by source + optional category) and sync lock."""
    src = source.strip()
    if not src:
        raise ValueError("词条原文不能为空")
    tgt = target.strip()
    entries = load_workspace_glossary(workspace)
    updated_item: Optional[Dict[str, str]] = None

    for item in entries:
        if item["source"] == src and (not category or item["category"] == category):
            item["target"] = tgt
            if context is not None:
                item["context"] = context.strip()
            updated_item = item
            break

    if updated_item is None:
        updated_item = {
            "category": (category or "Custom").strip(),
            "source": src,
            "target": tgt,
            "context": (context or "").strip(),
        }
        entries.append(updated_item)

    _write_workspace_glossary_files(workspace, entries)
    synced = _sync_edits_to_db_core_cache(workspace, {src: tgt}) if tgt else 0
    return {"ok": True, "entry": updated_item, "total": len(entries), "synced_units": synced}


def batch_upsert_workspace_glossary(
    workspace: GameWorkspace,
    incoming: List[Dict[str, str]],
) -> Dict[str, Any]:
    """
    Batch overwrite/append entries into 02_extracted/glossary.json (handles 2,000+ entries cleanly).
    Matching `source` overwrites `target` (and `context` if provided); new terms append under `Custom`.
    """
    entries = load_workspace_glossary(workspace)
    by_src: Dict[str, List[Dict[str, str]]] = {}
    for item in entries:
        by_src.setdefault(item["source"], []).append(item)

    overwritten = 0
    added = 0
    src_to_target: Dict[str, str] = {}

    for raw in incoming:
        if not isinstance(raw, dict):
            continue
        src = str(raw.get("src") or raw.get("source") or "").strip()
        if not src:
            continue
        dst = str(raw.get("dst") or raw.get("target") or "").strip()
        info = str(raw.get("info") or raw.get("context") or "").strip()
        cat = str(raw.get("category") or "Custom").strip()

        if src in by_src:
            for existing in by_src[src]:
                existing["target"] = dst
                if info:
                    existing["context"] = info
            overwritten += 1
        else:
            new_item = {"category": cat, "source": src, "target": dst, "context": info}
            entries.append(new_item)
            by_src.setdefault(src, []).append(new_item)
            added += 1

        if dst:
            src_to_target[src] = dst

    _write_workspace_glossary_files(workspace, entries)
    synced = _sync_edits_to_db_core_cache(workspace, src_to_target)
    return {
        "ok": True,
        "overwritten": overwritten,
        "added": added,
        "total": len(entries),
        "synced_units": synced,
    }


def split_and_apply_plan_a_glossary(
    workspace: GameWorkspace,
    incoming: List[Dict[str, str]],
    *,
    overwrite_existing: bool = False,
) -> Dict[str, Any]:
    """
    Plan A precision split for Lead-extracted Stage 0 terms:
      - Matches against workspace `02_extracted/glossary.json` using BOTH exact `src` and
        normalized `canonical_term_key(src)` (stripping `LvXX ` / `✖` prefixes and tolerating
        VX Ace truncated unclosed brackets like `？？？（記憶喪失` vs `？？？（記憶喪失）`).
      - Stage 1 Authority Rule (`Stage 1 > Stage 0`): if a matched DB entry already has a
        non-empty target locked by Stage 1 / user edit, keep it intact and discard the Stage 0
        draft (never leak it into `guide_entries`!). Only fill empty DB slots.
      - Non-DB terms are filtered via `is_low_value_work_term()` (drops slash shorthand,
        concrete numeric amounts, and generic identical-CJK words) before returning `guide_entries`.
    """
    db_entries = load_workspace_glossary(workspace) if workspace.exists() else []
    by_src: Dict[str, List[Dict[str, str]]] = {}
    by_norm: Dict[str, List[Dict[str, str]]] = {}
    for item in db_entries:
        by_src.setdefault(item["source"], []).append(item)
        nk = canonical_term_key(item["source"])
        if nk:
            by_norm.setdefault(nk, []).append(item)

    db_updated = 0
    db_kept_existing = 0
    filtered_out = 0
    src_to_target: Dict[str, str] = {}
    guide_entries: List[Dict[str, str]] = []
    seen_guide_srcs: set[str] = set()

    for raw in incoming:
        if not isinstance(raw, dict):
            continue
        src = str(raw.get("src") or raw.get("source") or "").strip()
        dst = str(raw.get("dst") or raw.get("target") or "").strip()
        info = str(raw.get("info") or raw.get("context") or "").strip()
        if not src or not dst:
            continue

        matched_list = by_src.get(src)
        matched_via_norm = False
        if not matched_list:
            nk = canonical_term_key(src)
            if nk and nk in by_norm:
                matched_list = by_norm[nk]
                matched_via_norm = True

        if matched_list:
            filled_any = False
            for existing in matched_list:
                if existing.get("target", "").strip() and not overwrite_existing:
                    # Stage 1 / user-locked DB translation has strictly higher authority than Stage 0 draft
                    continue
                if matched_via_norm:
                    # Preserve original engine prefix if DB key carried one (e.g. `Lv4 `, `✖`)
                    pref_m = _ENGINE_PREFIX_RE.match(existing["source"])
                    eff_dst = f"{pref_m.group(0)}{dst}" if (pref_m and not _ENGINE_PREFIX_RE.match(dst)) else dst
                else:
                    eff_dst = dst
                existing["target"] = eff_dst
                if info and (overwrite_existing or not existing.get("context")):
                    existing["context"] = info
                src_to_target[existing["source"]] = eff_dst
                filled_any = True
            if filled_any:
                db_updated += 1
            else:
                db_kept_existing += 1
            continue

        if is_low_value_work_term(src, dst, info):
            filtered_out += 1
            continue

        if src not in seen_guide_srcs:
            seen_guide_srcs.add(src)
            guide_entries.append({"src": src, "dst": dst, "info": info})

    synced = 0
    if db_updated > 0:
        _write_workspace_glossary_files(workspace, db_entries)
        synced = _sync_edits_to_db_core_cache(workspace, src_to_target)

    return {
        "ok": True,
        "db_updated": db_updated,
        "db_kept_existing": db_kept_existing,
        "filtered_out": filtered_out,
        "db_synced_units": synced,
        "guide_entries": guide_entries,
        "guide_count": len(guide_entries),
    }


def reconcile_work_glossary_with_db(
    workspace: GameWorkspace,
    work_glossary: List[Dict[str, str]],
) -> Dict[str, Any]:
    """
    Clean an existing Work Guide's glossary against the workspace's normalized DB glossary:
      - Drops entries now covered by Stage 1 DB (exact or `canonical_term_key` match)
      - Drops dead/low-value work terms (`is_low_value_work_term`)
    Returns `{kept, dropped_db_overlap, dropped_low_value}`.
    """
    db_entries = load_workspace_glossary(workspace) if workspace.exists() else []
    db_exact = {e["source"] for e in db_entries if e.get("source")}
    db_norms = {canonical_term_key(e["source"]) for e in db_entries if e.get("source")}

    kept: List[Dict[str, str]] = []
    dropped_db: List[str] = []
    dropped_noise: List[str] = []

    for item in work_glossary:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or item.get("source") or "").strip()
        dst = str(item.get("dst") or item.get("target") or "").strip()
        info = str(item.get("info") or item.get("context") or "").strip()
        if not src or not dst:
            continue
        if src in db_exact or canonical_term_key(src) in db_norms:
            dropped_db.append(src)
            continue
        if is_low_value_work_term(src, dst, info):
            dropped_noise.append(src)
            continue
        kept.append({"src": src, "dst": dst, "info": info})

    return {
        "kept": kept,
        "dropped_db_overlap": dropped_db,
        "dropped_low_value": dropped_noise,
    }
