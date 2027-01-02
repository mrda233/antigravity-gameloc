"""
Persistent store for antigravity-gameloc Mode B configuration:
  - Multi-profile API manager (default timeout 120s, lead/main model selection)
  - Translation style guides following translate-helper structure:
      * Global Style Guides (reusable across games, multi-select)
      * Work Style Guides (per-game / per-workspace lore, character voices, honorific matrix)
  - Optional read-only importer from sibling antigravity-translate-helper
    (explicitly lets user choose importing style guides only, API profiles only, or both).
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .api_client import ApiConfig, DEFAULT_TIMEOUT_SEC, normalize_reasoning_effort


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _default_global_guides() -> List[Dict[str, Any]]:
    return [
        {
            "id": "global_adv_rpg_default",
            "name": "通用游戏本地化基础规范（ADV/RPG）",
            "scope": "global",
            "is_default": True,
            "content": (
                "1. 忠实传达原文语义、语气与角色性格，行文自然流畅，避免翻译腔。\n"
                "2. 严格保留所有 `[#xxxx]` 锚点、说话人前缀与游戏控制符/占位符（`\\V[n]`、`%1`、`<color=...>`、`\\n` 等）。\n"
                "3. 对话引号 `「」` 与心声 `『』` 末尾不加多余句号，旁白保持规范中文标点。\n"
                "4. 数据库/UI 词条（道具、技能、状态、菜单）力求简短精准、全作统一。"
            ),
            "updated_at": _now_iso(),
        }
    ]


def normalize_glossary_entries(raw: Any) -> List[Dict[str, str]]:
    """Normalize glossary entries into [{src, dst, info}], deduplicating by src (last wins)."""
    if not isinstance(raw, list):
        return []
    ordered: List[str] = []
    by_src: Dict[str, Dict[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or item.get("source") or "").strip()
        if not src:
            continue
        dst = str(item.get("dst") or item.get("target") or item.get("translation") or "").strip()
        info = str(item.get("info") or item.get("context") or item.get("note") or "").strip()
        if src not in by_src:
            ordered.append(src)
        by_src[src] = {"src": src, "dst": dst, "info": info}
    return [by_src[s] for s in ordered]


def parse_glossary_text(raw_text: str, fmt: str = "auto") -> List[Dict[str, str]]:
    """
    Parse batch glossary input in LinguaGacha JSON array, simple JSON dict,
    or GalTransl TSV / 'src => dst' / 'src = dst' formats.
    """
    text = (raw_text or "").strip()
    if not text:
        return []

    mode = (fmt or "auto").strip().lower()
    if mode in ("auto", "json", "linguagacha", "dict"):
        if text.startswith("[") or text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return normalize_glossary_entries(parsed)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("glossary"), list):
                        return normalize_glossary_entries(parsed["glossary"])
                    if isinstance(parsed.get("entries"), list):
                        return normalize_glossary_entries(parsed["entries"])
                    out = [
                        {"src": str(k).strip(), "dst": str(v).strip(), "info": ""}
                        for k, v in parsed.items()
                        if str(k).strip()
                    ]
                    return normalize_glossary_entries(out)
            except Exception:
                if mode in ("json", "linguagacha", "dict"):
                    raise ValueError("JSON 格式解析失败，请检查括号与引号是否完整。")

    # Fallback / TSV / delimited line format
    entries: List[Dict[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if "\t" in line:
            parts = [p.strip() for p in line.split("\t")]
            src = parts[0]
            dst = parts[1] if len(parts) > 1 else ""
            info = parts[2] if len(parts) > 2 else ""
        elif "=>" in line:
            left, right = line.split("=>", 1)
            src = left.strip().lstrip("-").strip()
            dst = right.strip()
            info = ""
        elif "->" in line:
            left, right = line.split("->", 1)
            src = left.strip().lstrip("-").strip()
            dst = right.strip()
            info = ""
        elif "=" in line:
            left, right = line.split("=", 1)
            src = left.strip()
            dst = right.strip()
            info = ""
        else:
            parts = line.split()
            if len(parts) >= 2:
                src, dst = parts[0], parts[1]
                info = " ".join(parts[2:]) if len(parts) > 2 else ""
            else:
                continue
        if src:
            entries.append({"src": src, "dst": dst, "info": info})
    return normalize_glossary_entries(entries)


_MD_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_SRC_HEADER_HINTS = ("日文", "原文", "原名", "术语", "词条", "src", "source", "jp", "japanese")
_DST_HEADER_HINTS = ("中文", "译名", "译文", "翻译", "统一译名", "dst", "target", "zh", "chinese")


def _split_md_table_row(line: str) -> Optional[List[str]]:
    s = line.strip()
    if not s.startswith("|") or not s.endswith("|"):
        return None
    cells = [c.strip() for c in s[1:-1].split("|")]
    return cells if len(cells) >= 2 else None


def _is_bilingual_table_header(cells: List[str]) -> bool:
    if len(cells) not in (2, 3):
        return False
    c0 = cells[0].lower()
    c1 = cells[1].lower()
    return any(h in c0 for h in _SRC_HEADER_HINTS) and any(h in c1 for h in _DST_HEADER_HINTS)


_CHAR_HEADING_RE = re.compile(
    r"^###\s+([^\s（(]+)\s*[（(]\s*([^/／)）]+?)(?:\s*[/／].*)?[)）]\s*$"
)
_KANA_ANY_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
_CJK_ANY_RE = re.compile(r"[\u4E00-\u9FFF]")
_H2_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_GLOSSARY_SECTION_HINTS = ("专名", "术语", "词表", "词库", "名词")
_GLOSSARY_LIST_ITEM_RE = re.compile(
    r"^\s*(?:\d+[.、)）]|[-*+•])\s+(.+?)\s*(?:→|->|=>|＝|=)\s*(.+?)\s*$"
)
_GLOSSARY_LIST_COLON_RE = re.compile(
    r"^\s*(?:\d+[.、)）]|[-*+•])\s+\*\*([^*]+?)\*\*\s*[：:]\s*(.+?)\s*$"
)
_DST_PAREN_INFO_RE = re.compile(r"^([^（(]+?)\s*[（(]([^）)]+)[）)]\s*$")
_DST_SEP_INFO_RE = re.compile(r"^([^：:—–\-]+?)\s*(?:[：:]|\s+[-—–]\s+)(.+)$")


def _strip_md_inline(text: str) -> str:
    s = (text or "").strip()
    for wrap in ("**", "__", "`"):
        if len(s) >= len(wrap) * 2 and s.startswith(wrap) and s.endswith(wrap):
            s = s[len(wrap) : -len(wrap)].strip()
    return s.strip("`").strip()


def _parse_glossary_list_line(line: str) -> Optional[Tuple[str, str, str]]:
    """Parse a numbered/bullet glossary list line inside Section 4 as (src, dst, info)."""
    m = _GLOSSARY_LIST_ITEM_RE.match(line) or _GLOSSARY_LIST_COLON_RE.match(line)
    if not m:
        return None
    src = _strip_md_inline(m.group(1))
    rhs = (m.group(2) or "").strip()
    if not src or not rhs or len(src) > 36:
        return None
    dst = rhs
    info = ""
    mp = _DST_PAREN_INFO_RE.match(rhs)
    if mp:
        dst = mp.group(1).strip()
        info = mp.group(2).strip()
    else:
        ms = _DST_SEP_INFO_RE.match(rhs)
        if ms:
            dst = ms.group(1).strip()
            info = ms.group(2).strip()
    dst = _strip_md_inline(dst)
    if not dst or len(dst) > 36:
        return None
    return src, dst, info


def extract_markdown_glossary_tables(
    markdown_text: str,
    *,
    min_rows_to_strip: int = 1,
    extract_character_headings: bool = True,
) -> Tuple[str, List[Dict[str, str]]]:
    """
    Extract bilingual Markdown tables (`| 日文 | 中文译名 | 备注 |`) from Lead-generated
    style guide text while leaving multi-column honorific matrices & prose untouched.
    Also falls back to numbered/bulleted lists inside dedicated glossary sections
    (e.g. `## 四、高优先级叙事专名`), drops zero-ambiguity homographs (`src == dst`),
    and optionally extracts core character short-name pairs from `### 日文名（中文译名 / ...）`
    headings (leaving the heading itself untouched in Markdown) so Stage 1 DB lock-in inherits them.

    Returns `(cleaned_markdown, normalized_glossary_entries)`.
    """
    lines = (markdown_text or "").splitlines()
    out_lines: List[str] = []
    extracted: List[Dict[str, str]] = []

    i = 0
    n = len(lines)
    in_glossary_section = False
    while i < n:
        hm = _H2_HEADING_RE.match(lines[i].strip())
        if hm:
            h_title = hm.group(1)
            in_glossary_section = (
                any(k in h_title for k in _GLOSSARY_SECTION_HINTS)
                and ("称谓" not in h_title)
                and ("矩阵" not in h_title)
            )

        header_cells = _split_md_table_row(lines[i])
        if (
            header_cells
            and _is_bilingual_table_header(header_cells)
            and i + 1 < n
        ):
            sep_cells = _split_md_table_row(lines[i + 1])
            if sep_cells and len(sep_cells) == len(header_cells) and all(_MD_SEP_CELL_RE.match(c) for c in sep_cells):
                j = i + 2
                raw_rows = 0
                table_rows: List[Dict[str, str]] = []
                while j < n:
                    row_cells = _split_md_table_row(lines[j])
                    if not row_cells or len(row_cells) < 2:
                        break
                    src = _strip_md_inline(row_cells[0])
                    dst = _strip_md_inline(row_cells[1])
                    info = row_cells[2].strip() if len(row_cells) >= 3 else ""
                    if src and dst:
                        raw_rows += 1
                        if src != dst:
                            table_rows.append({"src": src, "dst": dst, "info": info})
                    j += 1

                if raw_rows >= min_rows_to_strip:
                    extracted.extend(table_rows)
                    out_lines.append(
                        f"> （已自动解析 {len(table_rows)} 条专名并按方案 A 分流至词库/数据库词表，批翻时以动态注入术语表为最高权威。）"
                    )
                    i = j
                    continue

        # Fallback: numbered/bulleted glossary list inside dedicated Section 4
        if in_glossary_section:
            parsed_first = _parse_glossary_list_line(lines[i])
            if parsed_first is not None:
                j = i
                raw_rows = 0
                list_rows: List[Dict[str, str]] = []
                while j < n:
                    parsed = _parse_glossary_list_line(lines[j])
                    if parsed is None:
                        break
                    src, dst, info = parsed
                    raw_rows += 1
                    if src != dst:
                        list_rows.append({"src": src, "dst": dst, "info": info})
                    j += 1
                if raw_rows >= min_rows_to_strip:
                    extracted.extend(list_rows)
                    out_lines.append(
                        f"> （已自动解析 {len(list_rows)} 条专名并按方案 A 分流至词库/数据库词表，批翻时以动态注入术语表为最高权威。）"
                    )
                    i = j
                    continue

        out_lines.append(lines[i])
        i += 1

    cleaned = "\n".join(out_lines)
    # Collapse excessive consecutive blank lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if extract_character_headings:
        seen_srcs = {str(e.get("src") or "").strip() for e in extracted}
        for ln in lines:
            m = _CHAR_HEADING_RE.match(ln.strip())
            if not m:
                continue
            jp_name = _strip_md_inline(m.group(1))
            zh_name = _strip_md_inline(m.group(2))
            if (
                jp_name
                and zh_name
                and jp_name != zh_name
                and _KANA_ANY_RE.search(jp_name)
                and _CJK_ANY_RE.search(zh_name)
                and not _KANA_ANY_RE.search(zh_name)
                and 1 <= len(zh_name) <= 12
                and jp_name not in seen_srcs
            ):
                seen_srcs.add(jp_name)
                extracted.append({"src": jp_name, "dst": zh_name, "info": "角色译名（人设标题）"})

    return cleaned, normalize_glossary_entries(extracted)


_PLAN_A_NOTE_LINE_RE = re.compile(
    r"^\s*>\s*（已自动解析\s*\d+\s*条专名并按方案\s*A\s*分流至词库/数据库词表.*）\s*$"
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+.+$")
_MD_DIVIDER_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")


def strip_static_glossary_tables_for_prompt(style_guide_text: str) -> str:
    """
    Runtime guardrail for chunk prompts: fold large static bilingual tables (>= 6 rows)
    so System Prompt stays lean and never fights with dynamic 1-hop glossary injection.
    """
    if not style_guide_text or "|" not in style_guide_text:
        return style_guide_text
    cleaned, _ = extract_markdown_glossary_tables(style_guide_text, min_rows_to_strip=6)
    return cleaned


def clean_style_guide_for_prompt(style_guide_text: str, *, fold_tables: bool = True) -> str:
    """
    Prepare style guide text for Layer 0 System Prompt:
      1. Optionally fold large static bilingual tables (>= 6 rows).
      2. Strip repeated Plan A internal placeholder notices (`> （已自动解析 ...）`).
      3. Prune empty Markdown headings left behind after table stripping & duplicate `---` dividers.
      4. Append one concise single-line authority note if placeholders were removed.
    """
    text = (style_guide_text or "").strip()
    if not text:
        return ""
    if fold_tables:
        text = strip_static_glossary_tables_for_prompt(text)

    raw_lines = text.splitlines()
    filtered: List[str] = []
    removed_notes = 0
    for ln in raw_lines:
        if _PLAN_A_NOTE_LINE_RE.match(ln):
            removed_notes += 1
            continue
        filtered.append(ln)

    # Prune empty headings bottom-up (multiple passes handle nested ## -> ### -> empty)
    lines = filtered
    for _ in range(3):
        out: List[str] = []
        n = len(lines)
        for i, ln in enumerate(lines):
            m = _MD_HEADING_RE.match(ln.strip())
            if m:
                # Never prune top-level composed wrapper headers (`## [全局规范]`, `## [作品规范]`, `## [本次补充要求]`)
                if re.match(r"^##\s+\[(?:全局规范|作品规范|本次补充要求)\]", ln.strip()):
                    out.append(ln)
                    continue
                level = len(m.group(1))
                # Look ahead for real body content before next heading of <= level or divider/EOF
                has_body = False
                for j in range(i + 1, n):
                    nxt = lines[j].strip()
                    if not nxt:
                        continue
                    if _MD_DIVIDER_RE.match(nxt):
                        break
                    nm = _MD_HEADING_RE.match(nxt)
                    if nm:
                        if len(nm.group(1)) <= level:
                            break
                        # Subheading still present -> check if subheading itself survived
                        has_body = True
                        break
                    has_body = True
                    break
                if not has_body:
                    continue
            out.append(ln)
        lines = out

    # Collapse redundant dividers and blank lines
    compact: List[str] = []
    for ln in lines:
        s = ln.strip()
        if _MD_DIVIDER_RE.match(s):
            # Skip leading divider or consecutive dividers
            prev_non_empty = next((x.strip() for x in reversed(compact) if x.strip()), "")
            if not prev_non_empty or _MD_DIVIDER_RE.match(prev_non_empty):
                continue
        compact.append(ln)
    while compact and (not compact[-1].strip() or _MD_DIVIDER_RE.match(compact[-1].strip())):
        compact.pop()

    result = re.sub(r"\n{3,}", "\n\n", "\n".join(compact)).strip()
    if removed_notes > 0:
        notice = "> 注：作品专名与数据库词条已收口至动态术语表，批翻时以本纪元动态注入的术语表为唯一权威。"
        result = f"{result}\n\n{notice}" if result else notice
    return result


def build_database_style_guide(style_guide_text: str) -> str:
    """
    Build a lean, noise-free style guide tailored for Stage 1 / Stage 3A database translation:
      - Drops `[全局规范]` prose/Galgame/H-scene sections when composed multi-section guides exist
      - Inside `[作品规范]`, keeps `## 一、作品背景与基调` (and `[本次补充要求]`), stripping verbose
        NPC speech-quirk profiles (`## 二、主要角色性格与口吻把控`) that do not apply to item/skill tables.
    """
    cleaned = clean_style_guide_for_prompt(style_guide_text, fold_tables=True)
    if not cleaned:
        return ""

    # If this is a short custom hint without composed global/work headers, keep as-is
    has_composed_headers = ("## [全局规范]" in cleaned) or ("## [作品规范]" in cleaned)
    if not has_composed_headers and "## 二、主要角色" not in cleaned:
        return cleaned

    # Split top-level composed blocks separated by `---` or `## [全局规范]` / `## [作品规范]` / `## [本次补充要求]`
    lines = cleaned.splitlines()
    kept: List[str] = []
    in_global = False
    in_work = False
    skip_work_section = False

    for ln in lines:
        s = ln.strip()
        if s.startswith("## [全局规范]"):
            in_global = True
            in_work = False
            skip_work_section = False
            continue
        if s.startswith("## [作品规范]"):
            in_global = False
            in_work = True
            skip_work_section = False
            kept.append(ln)
            continue
        if s.startswith("## [本次补充要求]"):
            in_global = False
            in_work = False
            skip_work_section = False
            kept.append(ln)
            continue

        if in_global:
            continue

        if in_work or (not has_composed_headers):
            if s.startswith("## "):
                # Keep section 1 (background/tone), drop section 2 (character speech quirks) & empty 3/4
                if any(k in s for k in ("主要角色", "性格与口吻", "角色口吻", "称谓矩阵", "高频专名")):
                    skip_work_section = True
                    continue
                skip_work_section = False
            if skip_work_section:
                continue

        kept.append(ln)

    return clean_style_guide_for_prompt("\n".join(kept), fold_tables=False)


def build_proofread_style_guide(style_guide_text: str) -> str:
    """
    Build a lean style guide tailored for Stage 4 Proofread (Critique & Lead Review):
      - Drops `[全局规范]` subjective prose/panting/colloquial preference sections that cause
        over-proofreading when fed to a QA judge (hard glossary terms from global guides
        are still injected dynamically via `term_graph` / user-side matched glossary).
      - Keeps `[作品规范]` (background, character voice/tone profiles, honorific matrix)
        and `[本次补充要求]`.
    """
    cleaned = clean_style_guide_for_prompt(style_guide_text, fold_tables=True)
    if not cleaned:
        return ""

    has_composed_headers = ("## [全局规范]" in cleaned) or ("## [作品规范]" in cleaned)
    if not has_composed_headers:
        return cleaned

    lines = cleaned.splitlines()
    kept: List[str] = []
    in_global = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("## [全局规范]"):
            in_global = True
            continue
        if s.startswith("## [作品规范]") or s.startswith("## [本次补充要求]"):
            in_global = False
            kept.append(ln)
            continue
        if in_global:
            continue
        kept.append(ln)

    return clean_style_guide_for_prompt("\n".join(kept), fold_tables=False)


class GameLocStore:
    """Manages multi-API profiles and global/work style guides inside PLUGIN_DATA."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.api_profiles_path = self.data_dir / "api_profiles.json"
        self.style_guides_path = self.data_dir / "style_guides.json"
        self.legacy_api_path = self.data_dir / "api_config.json"

    # ------------------------------------------------------------------
    # API Profiles (Multi-Profile, Default Timeout 120s)
    # ------------------------------------------------------------------

    def _load_api_doc(self) -> Dict[str, Any]:
        doc = _read_json(self.api_profiles_path, None)
        if isinstance(doc, dict) and isinstance(doc.get("profiles"), list):
            return doc
        # Migrate legacy single api_config.json if present
        profiles: List[Dict[str, Any]] = []
        legacy = _read_json(self.legacy_api_path, None)
        if isinstance(legacy, dict) and legacy.get("base_url"):
            cfg = ApiConfig.from_dict(legacy, source="gameloc_config")
            cfg.profile_id = "default"
            cfg.name = cfg.name or f"{cfg.model} (迁移)"
            profiles.append(cfg.to_storage_dict())
        return {
            "default_main_id": profiles[0]["id"] if profiles else "",
            "default_lead_id": "",
            "default_critique_id": "",
            "default_review_id": "",
            "profiles": profiles,
        }

    def list_api_profiles(self, include_secrets: bool = False) -> Dict[str, Any]:
        doc = self._load_api_doc()
        items = []
        for raw in doc.get("profiles", []):
            if not isinstance(raw, dict):
                continue
            cfg = ApiConfig.from_dict(raw, source="gameloc_config")
            item = cfg.to_storage_dict() if include_secrets else cfg.to_safe_dict()
            item["roles"] = list(raw.get("roles") or ["main"])
            item["enabled"] = bool(raw.get("enabled", True))
            items.append(item)
        return {
            "default_main_id": str(doc.get("default_main_id") or ""),
            "default_lead_id": str(doc.get("default_lead_id") or ""),
            "default_critique_id": str(doc.get("default_critique_id") or ""),
            "default_review_id": str(doc.get("default_review_id") or ""),
            "profiles": items,
        }

    def get_api_profile_status(self, profile_id: Optional[str]) -> Tuple[bool, str]:
        """Return (is_enabled, display_name) for a profile ID; missing IDs default to (True, '')."""
        pid = str(profile_id or "").strip()
        if not pid:
            return True, ""
        doc = self._load_api_doc()
        for raw in doc.get("profiles", []):
            if isinstance(raw, dict) and str(raw.get("id")) == pid:
                name = str(raw.get("name") or raw.get("model") or pid)
                return bool(raw.get("enabled", True)), name
        return True, ""

    def get_api_profile(self, profile_id: Optional[str]) -> Optional[ApiConfig]:
        doc = self._load_api_doc()
        target_id = str(profile_id or "").strip() or str(doc.get("default_main_id") or "").strip()
        for raw in doc.get("profiles", []):
            if isinstance(raw, dict) and str(raw.get("id")) == target_id:
                return ApiConfig.from_dict(raw, source="gameloc_config")
        if not profile_id and doc.get("profiles"):
            return ApiConfig.from_dict(doc["profiles"][0], source="gameloc_config")
        return None

    def upsert_api_profile(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        doc = self._load_api_doc()
        profiles: List[Dict[str, Any]] = list(doc.get("profiles", []))
        pid = str(payload.get("id") or "").strip() or f"api_{uuid.uuid4().hex[:8]}"

        existing_key = ""
        existing_idx = -1
        for i, item in enumerate(profiles):
            if str(item.get("id")) == pid:
                existing_idx = i
                existing_key = str(item.get("api_key") or "")
                break

        raw_key = str(payload.get("api_key") or "").strip()
        eff_key = raw_key if raw_key else existing_key
        cfg = ApiConfig(
            profile_id=pid,
            name=str(payload.get("name") or payload.get("model") or "未命名 API").strip(),
            base_url=str(payload.get("base_url") or "").strip(),
            api_key=eff_key,
            model=str(payload.get("model") or "").strip(),
            timeout_sec=float(payload.get("timeout_sec") or DEFAULT_TIMEOUT_SEC),
            temperature=float(payload.get("temperature") if payload.get("temperature") is not None else 0.2),
            reasoning_effort=normalize_reasoning_effort(payload.get("reasoning_effort")),
            extra_body=dict(payload.get("extra_body")) if isinstance(payload.get("extra_body"), dict) else {},
            max_retries=int(payload.get("max_retries") if payload.get("max_retries") is not None else 3),
            source="gameloc_config",
        )
        stored = cfg.to_storage_dict()
        roles = payload.get("roles")
        if isinstance(roles, list):
            stored["roles"] = [str(r) for r in roles if str(r) in ("lead", "main", "critique", "review")]
        elif existing_idx >= 0 and isinstance(profiles[existing_idx].get("roles"), list):
            stored["roles"] = list(profiles[existing_idx]["roles"])
        else:
            stored["roles"] = ["main"]
        if "enabled" in payload:
            stored["enabled"] = bool(payload.get("enabled"))
        elif existing_idx >= 0 and "enabled" in profiles[existing_idx]:
            stored["enabled"] = bool(profiles[existing_idx].get("enabled", True))
        else:
            stored["enabled"] = True
        if existing_idx >= 0:
            profiles[existing_idx] = stored
        else:
            profiles.append(stored)

        doc["profiles"] = profiles
        if payload.get("set_default_main") or not doc.get("default_main_id"):
            doc["default_main_id"] = pid
        if payload.get("set_default_lead"):
            doc["default_lead_id"] = pid
        if payload.get("set_default_critique"):
            doc["default_critique_id"] = pid
        if payload.get("set_default_review"):
            doc["default_review_id"] = pid
        _atomic_write_json(self.api_profiles_path, doc)
        safe = cfg.to_safe_dict()
        safe["roles"] = stored["roles"]
        safe["enabled"] = stored["enabled"]
        return safe

    def toggle_api_profile(self, profile_id: str, enabled: Optional[bool] = None) -> Dict[str, Any]:
        doc = self._load_api_doc()
        profiles: List[Dict[str, Any]] = list(doc.get("profiles", []))
        found = False
        new_state = True
        for item in profiles:
            if str(item.get("id")) == profile_id:
                cur = bool(item.get("enabled", True))
                new_state = (not cur) if enabled is None else bool(enabled)
                item["enabled"] = new_state
                found = True
                break
        if not found:
            raise KeyError(f"未找到 API 节点：{profile_id}")
        doc["profiles"] = profiles
        _atomic_write_json(self.api_profiles_path, doc)
        return {"id": profile_id, "enabled": new_state, "api_profiles": self.list_api_profiles()}

    def clone_api_profile(self, profile_id: str) -> Dict[str, Any]:
        doc = self._load_api_doc()
        profiles: List[Dict[str, Any]] = list(doc.get("profiles", []))
        src = next((p for p in profiles if str(p.get("id")) == profile_id), None)
        if src is None:
            raise KeyError(f"未找到 API 节点：{profile_id}")
        cloned = dict(src)
        cloned["id"] = f"api_{uuid.uuid4().hex[:8]}"
        base_name = str(src.get("name") or src.get("model") or "节点").strip()
        cloned["name"] = f"{base_name} (副本)"
        cloned["enabled"] = bool(src.get("enabled", True))
        cloned["roles"] = list(src.get("roles") or ["main"])
        profiles.append(cloned)
        doc["profiles"] = profiles
        _atomic_write_json(self.api_profiles_path, doc)
        cfg = ApiConfig.from_dict(cloned, source="gameloc_config")
        safe = cfg.to_safe_dict()
        safe["roles"] = cloned["roles"]
        safe["enabled"] = cloned["enabled"]
        return {"profile": safe, "api_profiles": self.list_api_profiles()}

    def delete_api_profile(self, profile_id: str) -> Dict[str, Any]:
        doc = self._load_api_doc()
        profiles = [p for p in doc.get("profiles", []) if str(p.get("id")) != profile_id]
        doc["profiles"] = profiles
        if doc.get("default_main_id") == profile_id:
            doc["default_main_id"] = profiles[0]["id"] if profiles else ""
        if doc.get("default_lead_id") == profile_id:
            doc["default_lead_id"] = ""
        if doc.get("default_critique_id") == profile_id:
            doc["default_critique_id"] = ""
        if doc.get("default_review_id") == profile_id:
            doc["default_review_id"] = ""
        _atomic_write_json(self.api_profiles_path, doc)
        return self.list_api_profiles()

    def reorder_api_profiles(self, ordered_ids: List[str]) -> Dict[str, Any]:
        doc = self._load_api_doc()
        profiles: List[Dict[str, Any]] = list(doc.get("profiles", []))
        by_id = {str(p.get("id")): p for p in profiles if isinstance(p, dict)}
        new_list: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for raw_id in ordered_ids or []:
            pid = str(raw_id or "").strip()
            if pid and pid in by_id and pid not in seen:
                seen.add(pid)
                new_list.append(by_id[pid])
        for p in profiles:
            pid = str(p.get("id")) if isinstance(p, dict) else ""
            if pid and pid not in seen:
                seen.add(pid)
                new_list.append(p)
        doc["profiles"] = new_list
        _atomic_write_json(self.api_profiles_path, doc)
        return self.list_api_profiles()

    def set_default_roles(
        self,
        main_id: Optional[str] = None,
        lead_id: Optional[str] = None,
        critique_id: Optional[str] = None,
        review_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        doc = self._load_api_doc()
        if main_id is not None:
            doc["default_main_id"] = str(main_id).strip()
        if lead_id is not None:
            doc["default_lead_id"] = str(lead_id).strip()
        if critique_id is not None:
            doc["default_critique_id"] = str(critique_id).strip()
        if review_id is not None:
            doc["default_review_id"] = str(review_id).strip()
        _atomic_write_json(self.api_profiles_path, doc)
        return self.list_api_profiles()

    # ------------------------------------------------------------------
    # Style Guides (Global + Work, matching translate-helper structure)
    # ------------------------------------------------------------------

    def _load_guides_doc(self) -> Dict[str, Any]:
        doc = _read_json(self.style_guides_path, None)
        if isinstance(doc, dict) and isinstance(doc.get("global_guides"), list):
            if not isinstance(doc.get("work_guides"), list):
                doc["work_guides"] = []
            return doc
        return {
            "global_guides": _default_global_guides(),
            "work_guides": [],
        }

    def list_guides(self) -> Dict[str, Any]:
        doc = self._load_guides_doc()
        return {
            "global_guides": list(doc.get("global_guides", [])),
            "work_guides": list(doc.get("work_guides", [])),
        }

    def upsert_guide(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        doc = self._load_guides_doc()
        scope = "work" if str(payload.get("scope") or "").strip().lower() == "work" else "global"
        key = "work_guides" if scope == "work" else "global_guides"
        guides: List[Dict[str, Any]] = list(doc.get(key, []))
        gid = str(payload.get("id") or "").strip() or f"{scope}_{uuid.uuid4().hex[:8]}"

        existing_guide = next((g for g in guides if isinstance(g, dict) and str(g.get("id")) == gid), None)

        content_str = str(payload.get("content") or "").strip()
        raw_summary = str(payload.get("summary") or "").strip()
        if not raw_summary and content_str:
            first_line = next((ln.strip().lstrip("#>-* ") for ln in content_str.splitlines() if ln.strip()), "")
            raw_summary = first_line[:90]

        if "glossary" in payload and payload.get("glossary") is not None:
            glossary = normalize_glossary_entries(payload.get("glossary"))
        elif existing_guide and isinstance(existing_guide.get("glossary"), list):
            glossary = normalize_glossary_entries(existing_guide.get("glossary"))
        else:
            glossary = []

        raw_archive_path = str(
            payload.get("raw_archive_path")
            if "raw_archive_path" in payload
            else (existing_guide.get("raw_archive_path", "") if existing_guide else "")
        ).strip()

        raw_workspace = (
            payload.get("workspace")
            if "workspace" in payload
            else (existing_guide.get("workspace") if existing_guide else "")
        )
        item = {
            "id": gid,
            "name": str(payload.get("name") or (existing_guide.get("name") if existing_guide else "未命名规范")).strip(),
            "scope": scope,
            "summary": raw_summary,
            "is_default": bool(payload.get("is_default", existing_guide.get("is_default", False) if existing_guide else False)),
            "workspace": str(raw_workspace or "").strip() if scope == "work" else "",
            "content": content_str,
            "glossary": glossary,
            "raw_archive_path": raw_archive_path,
            "updated_at": _now_iso(),
        }
        replaced = False
        for i, g in enumerate(guides):
            if str(g.get("id")) == gid:
                guides[i] = item
                replaced = True
                break
        if not replaced:
            guides.append(item)
        doc[key] = guides
        _atomic_write_json(self.style_guides_path, doc)
        return item

    def compose_glossary_pairs(
        self,
        global_guide_ids: Optional[List[str]] = None,
        work_guide_id: Optional[str] = None,
    ) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
        """
        Return (work_pairs, global_pairs) extracted from selected guides so runner.py can
        merge with strict priority: Work manual glossary > RPG DB glossary > Global glossary.
        """
        doc = self._load_guides_doc()
        g_map = {str(g.get("id")): g for g in doc.get("global_guides", []) if isinstance(g, dict)}
        w_map = {str(g.get("id")): g for g in doc.get("work_guides", []) if isinstance(g, dict)}

        selected_globals = global_guide_ids
        if selected_globals is None:
            selected_globals = [
                str(g["id"]) for g in doc.get("global_guides", []) if isinstance(g, dict) and g.get("is_default")
            ]

        global_pairs: List[Tuple[str, str]] = []
        seen_g: set[str] = set()
        for gid in selected_globals:
            g = g_map.get(str(gid))
            if not g:
                continue
            for item in normalize_glossary_entries(g.get("glossary") or []):
                if item["src"] and item["dst"] and item["src"] not in seen_g:
                    seen_g.add(item["src"])
                    global_pairs.append((item["src"], item["dst"]))

        work_pairs: List[Tuple[str, str]] = []
        seen_w: set[str] = set()
        if work_guide_id and str(work_guide_id) in w_map:
            w = w_map[str(work_guide_id)]
            for item in normalize_glossary_entries(w.get("glossary") or []):
                if item["src"] and item["dst"] and item["src"] not in seen_w:
                    seen_w.add(item["src"])
                    work_pairs.append((item["src"], item["dst"]))

        return work_pairs, global_pairs

    def bind_guide_workspace(self, guide_id: str, workspace: str) -> Optional[Dict[str, Any]]:
        doc = self._load_guides_doc()
        guides: List[Dict[str, Any]] = list(doc.get("work_guides", []))
        target_ws = str(workspace or "").strip()
        updated_item: Optional[Dict[str, Any]] = None
        for i, g in enumerate(guides):
            if isinstance(g, dict) and str(g.get("id")) == str(guide_id):
                new_g = dict(g)
                new_g["workspace"] = target_ws
                new_g["updated_at"] = _now_iso()
                guides[i] = new_g
                updated_item = new_g
                break
        if updated_item is None:
            return None
        doc["work_guides"] = guides
        _atomic_write_json(self.style_guides_path, doc)
        return updated_item

    def delete_guide(self, guide_id: str, scope: str = "global") -> Dict[str, Any]:
        doc = self._load_guides_doc()
        key = "work_guides" if scope == "work" else "global_guides"
        doc[key] = [g for g in doc.get(key, []) if str(g.get("id")) != guide_id]
        _atomic_write_json(self.style_guides_path, doc)
        return self.list_guides()

    def reorder_guides(self, scope: str, ordered_ids: List[str]) -> Dict[str, Any]:
        doc = self._load_guides_doc()
        key = "work_guides" if scope == "work" else "global_guides"
        guides: List[Dict[str, Any]] = list(doc.get(key, []))
        by_id = {str(g.get("id")): g for g in guides if isinstance(g, dict)}
        new_list: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for raw_id in ordered_ids or []:
            gid = str(raw_id or "").strip()
            if gid and gid in by_id and gid not in seen:
                seen.add(gid)
                new_list.append(by_id[gid])
        for g in guides:
            gid = str(g.get("id")) if isinstance(g, dict) else ""
            if gid and gid not in seen:
                seen.add(gid)
                new_list.append(g)
        doc[key] = new_list
        _atomic_write_json(self.style_guides_path, doc)
        return self.list_guides()

    def compose_style_guide(
        self,
        global_guide_ids: Optional[List[str]] = None,
        work_guide_id: Optional[str] = None,
        supplementary: str = "",
    ) -> str:
        """Compose authoritative guide in strict order: Global Guides -> Work Guide -> Supplementary."""
        doc = self._load_guides_doc()
        g_map = {str(g.get("id")): g for g in doc.get("global_guides", []) if isinstance(g, dict)}
        w_map = {str(g.get("id")): g for g in doc.get("work_guides", []) if isinstance(g, dict)}

        sections: List[str] = []
        selected_globals = global_guide_ids
        if selected_globals is None:
            selected_globals = [
                str(g["id"]) for g in doc.get("global_guides", []) if isinstance(g, dict) and g.get("is_default")
            ]

        for gid in selected_globals:
            g = g_map.get(str(gid))
            if g and str(g.get("content") or "").strip():
                sections.append(f"## [全局规范] {g.get('name', gid)}\n{str(g['content']).strip()}")

        if work_guide_id:
            w = w_map.get(str(work_guide_id))
            if w and str(w.get("content") or "").strip():
                sections.append(f"## [作品规范] {w.get('name', work_guide_id)}\n{str(w['content']).strip()}")

        if supplementary and supplementary.strip():
            sections.append(f"## [本次补充要求]\n{supplementary.strip()}")

        return "\n\n---\n\n".join(sections)

    # ------------------------------------------------------------------
    # Read-Only Probe & Selective Import from antigravity-translate-helper
    # ------------------------------------------------------------------

    def _find_translate_helper_data_dirs(self) -> List[Path]:
        plugins_dir = Path(__file__).resolve().parents[2]
        candidates = [
            self.data_dir.parent / "antigravity-translate-helper",
            Path.home() / ".gemini" / "antigravity" / "plugin_data" / "antigravity-translate-helper",
            plugins_dir / "antigravity-translate-helper" / "PLUGIN_DATA",
        ]
        seen = set()
        result: List[Path] = []
        for p in candidates:
            try:
                rp = p.resolve()
            except Exception:
                continue
            key = os.path.normcase(str(rp))
            if key not in seen and rp.is_dir():
                seen.add(key)
                result.append(rp)
        return result

    def inspect_translate_helper_sources(self) -> Dict[str, Any]:
        """
        Inspect available global guides, work project guides, and API profiles in
        sibling antigravity-translate-helper (strictly read-only).
        """
        dirs = self._find_translate_helper_data_dirs()
        api_count = 0
        global_count = 0
        work_count = 0
        found_dir = ""

        for d in dirs:
            found_dir = str(d)
            cfg = _read_json(d / "config.json", {})
            if isinstance(cfg, dict):
                if isinstance(cfg.get("external_apis"), list):
                    api_count += len([x for x in cfg["external_apis"] if isinstance(x, dict)])
                elif isinstance(cfg.get("external_api"), dict) and cfg["external_api"].get("base_url"):
                    api_count += 1
            sg = _read_json(d / "style_guides.json", {})
            if isinstance(sg, dict) and isinstance(sg.get("style_guides"), list):
                global_count += len([x for x in sg["style_guides"] if isinstance(x, dict)])
            proj_dir = d / "projects"
            if proj_dir.is_dir():
                for child in proj_dir.iterdir():
                    if child.is_dir() and (child / "style_guide.md").is_file():
                        work_count += 1
            if api_count or global_count or work_count:
                break

        return {
            "available": bool(api_count or global_count or work_count),
            "source_dir": found_dir,
            "api_profiles_count": api_count,
            "global_guides_count": global_count,
            "work_guides_count": work_count,
        }

    def import_from_translate_helper(
        self,
        *,
        import_guides: bool = True,
        import_apis: bool = False,
        source_dir_override: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Copy selected items from antigravity-translate-helper into antigravity-gameloc's own store.
        Strictly read-only on source; user can choose guides-only without copying API keys.
        """
        dirs = [Path(source_dir_override)] if source_dir_override else self._find_translate_helper_data_dirs()
        imported_apis = 0
        imported_global = 0
        imported_work = 0
        imported_glossary_terms = 0

        for d in dirs:
            if not d.is_dir():
                continue

            if import_apis:
                cfg = _read_json(d / "config.json", {})
                raw_apis: List[Dict[str, Any]] = []
                if isinstance(cfg, dict):
                    if isinstance(cfg.get("external_apis"), list):
                        raw_apis = [x for x in cfg["external_apis"] if isinstance(x, dict)]
                    elif isinstance(cfg.get("external_api"), dict) and cfg["external_api"].get("base_url"):
                        raw_apis = [cfg["external_api"]]
                for item in raw_apis:
                    base_url = str(item.get("base_url") or item.get("api_base") or "").strip()
                    model = str(item.get("model") or "").strip()
                    if not base_url or not model:
                        continue
                    src_id = str(item.get("id") or uuid.uuid4().hex[:6])
                    self.upsert_api_profile(
                        {
                            "id": f"imp_{src_id}",
                            "name": f"{item.get('name') or model} [导入]",
                            "base_url": base_url,
                            "api_key": str(item.get("api_key") or "").strip(),
                            "model": model,
                            "timeout_sec": float(item.get("timeout_sec") or item.get("timeout") or DEFAULT_TIMEOUT_SEC),
                            "temperature": float(item.get("temperature") if item.get("temperature") is not None else 0.2),
                            "reasoning_effort": normalize_reasoning_effort(item.get("reasoning_effort")),
                            "max_retries": int(item.get("max_retries") if item.get("max_retries") is not None else 3),
                            "roles": list(item.get("roles") or ["main"]),
                        }
                    )
                    imported_apis += 1

            if import_guides:
                sg = _read_json(d / "style_guides.json", {})
                if isinstance(sg, dict) and isinstance(sg.get("style_guides"), list):
                    for g in sg["style_guides"]:
                        if not isinstance(g, dict):
                            continue
                        content = str(g.get("content") or "").strip()
                        if not content:
                            continue
                        src_id = str(g.get("id") or uuid.uuid4().hex[:6])
                        g_glossary = normalize_glossary_entries(g.get("glossary") or [])
                        self.upsert_guide(
                            {
                                "id": f"imp_g_{src_id}",
                                "name": f"{g.get('name') or '全局规范'} [导入]",
                                "scope": "global",
                                "summary": str(g.get("summary") or "").strip(),
                                "is_default": False,
                                "content": content,
                                "glossary": g_glossary,
                            }
                        )
                        imported_global += 1
                        imported_glossary_terms += len(g_glossary)

                proj_dir = d / "projects"
                if proj_dir.is_dir():
                    for child in sorted(proj_dir.iterdir()):
                        if not child.is_dir():
                            continue
                        sg_file = child / "style_guide.md"
                        if not sg_file.is_file():
                            continue
                        content = sg_file.read_text(encoding="utf-8", errors="replace").strip()
                        if not content:
                            continue
                        meta = _read_json(child / "meta.json", None) or _read_json(child / "project.json", {})
                        name = str(meta.get("name") or child.name) if isinstance(meta, dict) else child.name
                        summary = str(meta.get("summary") or "").strip() if isinstance(meta, dict) else ""
                        w_glossary = normalize_glossary_entries(_read_json(child / "glossary.json", []))
                        self.upsert_guide(
                            {
                                "id": f"imp_w_{child.name}",
                                "name": f"{name} [导入]",
                                "scope": "work",
                                "summary": summary,
                                "content": content,
                                "glossary": w_glossary,
                            }
                        )
                        imported_work += 1
                        imported_glossary_terms += len(w_glossary)
            if imported_apis or imported_global or imported_work:
                break

        return {
            "ok": True,
            "imported_apis": imported_apis,
            "imported_global_guides": imported_global,
            "imported_work_guides": imported_work,
            "imported_glossary_terms": imported_glossary_terms,
        }
