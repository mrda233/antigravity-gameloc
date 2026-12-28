r"""
RPG Maker VX Ace (RGSS3 / Game.rgss3a + Data/*.rvdata2) bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Automatically detects both packed (Game.rgss3a) and unpacked (Data/*.rvdata2) projects
- Extracts database channel (Actors, Classes, Skills, Items, Weapons, Armors, Enemies,
  States, System, MapInfos) into 03_to_translate/database/
- Extracts scripts channel (CommonEvents, Troops, Map*.rvdata2) into 03_to_translate/scripts/
  with consecutive Show Text (401) / Scrolling Text (405) blocks merged for natural translation
- Protects RPG Maker control codes (\V[n], \N[n], \C[n], \I[n], \P[n], etc.) via token_profile="rpg"
- Injects validated translations directly into 05_patch_output/Data/*.rvdata2
  (Note: RGSS3 prioritizes Game.rgss3a over loose Data/*.rvdata2, so core/deployer.py
   unpacks & renames Game.rgss3a -> Game.rgss3a.gameloc_bak on deploy and restores it on rollback.)
"""

from __future__ import annotations

import re
import shutil
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import GameAdapter
from adapters.rpg.rgss3a import is_rgss3a_file, list_rgss3a_entries, unpack_rgss3a
from adapters.rpg.ruby_marshal import (
    RubyHash,
    RubyObject,
    RubyString,
    RubySymbol,
    dumps,
    loads,
)
from core.ir_codec import format_anchored_text
from core.models import (
    DetectionResult,
    DocumentIR,
    ExtractOptions,
    InjectOptions,
    MarkerEntry,
    ProjectManifest,
    TextUnit,
)
from core.token_guard import extract_critical_tokens
from core.workspace import GameWorkspace

# Standard RPG Maker VX Ace database files and their translatable Ruby ivars
DATABASE_SPECS: Dict[str, List[str]] = {
    "Actors.rvdata2": ["@name", "@nickname", "@description"],
    "Classes.rvdata2": ["@name", "@description"],
    "Skills.rvdata2": ["@name", "@description", "@message1", "@message2"],
    "Items.rvdata2": ["@name", "@description"],
    "Weapons.rvdata2": ["@name", "@description"],
    "Armors.rvdata2": ["@name", "@description"],
    "Enemies.rvdata2": ["@name"],
    "States.rvdata2": ["@name", "@message1", "@message2", "@message3", "@message4"],
}


_NOTE_ENCYCLOPEDIA_TAG_RE = re.compile(r"<図鑑特徴:([^>]+)>")
_NOTE_ENCYCLOPEDIA_LINE_RE = re.compile(r"<図鑑特徴:[^>]+>(?:\r?\n)?")
_JP_CHAR_RE = re.compile(r"[\u3040-\u30FF\u4E00-\u9FFF]")
_KANA_CHAR_RE = re.compile(r"[\u3040-\u30FF]")
_PURE_DOUBLE_STR_RE = re.compile(r'^"([^"\\#]+)"$')
_PURE_SINGLE_STR_RE = re.compile(r"^'([^'\\#]+)'$")
_SCRIPT_VAR_ASSIGN_RE = re.compile(r'(\$game_variables\[[^\]]+\]\s*=\s*)"([^"\\#]+)"')
_SCRIPT_COM_ASSIGN_RE = re.compile(r'(\bcom\s*=\s*)"([^"\\#]+)"')
_SCRIPT_TEXT_BLOCK_RE = re.compile(r'(\btext\s*=\s*)"([^"#]+)"', re.S)


def _escape_ruby_str(text: str, quote: str = '"') -> str:
    """Safely escape translated text for embedding inside a Ruby string literal."""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    if quote == "'":
        return s.replace("\\", "\\\\").replace("'", "\\'")
    # Preserve RPG Maker `\|` wait/newline marker inside double-quoted notebook strings
    s = s.replace("\\|", "\x00PIPE\x00")
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("#", "\\#")
    s = s.replace("\x00PIPE\x00", "\\|")
    return s


def _extract_notes_encyclopedia_standalone(unpacked_data_dir: Path) -> Optional[DocumentIR]:
    """
    Extract `<図鑑特徴:...>` encyclopedia notes from Items/Weapons/Armors as a standalone
    DocumentIR (used for non-destructive incremental append on already-extracted workspaces).
    """
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0
    for db_file in ("Items.rvdata2", "Weapons.rvdata2", "Armors.rvdata2"):
        fp = unpacked_data_dir / db_file
        if not fp.is_file():
            continue
        root_obj = loads(fp.read_bytes())
        if not isinstance(root_obj, list):
            continue
        stem = Path(db_file).stem
        emitted_hdr = False
        for idx, item in enumerate(root_obj):
            if not isinstance(item, RubyObject):
                continue
            note_txt = _ruby_str_text(item.get("@note"))
            if not note_txt or "<図鑑特徴:" not in note_txt:
                continue
            tag_matches = list(_NOTE_ENCYCLOPEDIA_TAG_RE.finditer(note_txt))
            if not tag_matches:
                continue
            joined_note = "".join(m.group(1) for m in tag_matches)
            if not _is_nonempty(joined_note):
                continue
            item_id = item.get("@id", idx)
            item_name = _ruby_str_text(item.get("@name")) or ""
            seq += 1
            uid = f"{seq:04d}"
            if not emitted_hdr:
                markers.append(MarkerEntry(before_uid=uid, text=f"---------- 【{stem} 图鉴说明】 ----------"))
                emitted_hdr = True
            ctx = f"{stem}#{item_id:04d}" if isinstance(item_id, int) else f"{stem}#{idx}"
            if item_name:
                ctx = f"{ctx} ({item_name})"
            units.append(
                TextUnit(
                    uid=uid,
                    source=joined_note,
                    field_name="note_encyclopedia",
                    context=ctx,
                    tokens=extract_critical_tokens(joined_note, profile="rpg"),
                    meta={
                        "rvdata2_file": db_file,
                        "op": "array_note_tag",
                        "index": idx,
                        "tag_name": "図鑑特徴",
                    },
                )
            )
    if not units:
        return None
    return DocumentIR(
        doc_id="db_Notes_Encyclopedia",
        doc_kind="database",
        rel_txt_path="database/Notes_Encyclopedia.txt",
        source_file="Data/Items+Weapons+Armors.rvdata2",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": "multi"},
    )


def _extract_common_event_vars(filename: str, root_obj: Any) -> Optional[DocumentIR]:
    """
    Extract pure Japanese string-literal assignments in CommonEvents `code=122`
    (Control Variables -> Script operand `p[3] == 4`), such as heroine diaries,
    training-menu prompts/statuses, and UI toggle labels.
    """
    if not isinstance(root_obj, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0

    for idx, ev in enumerate(root_obj):
        if not isinstance(ev, RubyObject):
            continue
        ev_id = ev.get("@id", idx)
        ev_name = _ruby_str_text(ev.get("@name")) or ""
        cmd_list = ev.get("@list")
        if not isinstance(cmd_list, list):
            continue
        emitted_hdr = False
        header = (
            f"---------- 【公共事件变量 #{ev_id:04d}: {ev_name}】 ----------"
            if isinstance(ev_id, int)
            else f"---------- 【公共事件变量 #{idx}: {ev_name}】 ----------"
        )
        for ci, cmd in enumerate(cmd_list):
            if not isinstance(cmd, RubyObject) or cmd.get("@code") != 122:
                continue
            params = cmd.get("@parameters")
            if not isinstance(params, list) or len(params) < 5 or params[3] != 4:
                continue
            raw_expr = _ruby_str_text(params[4])
            if not raw_expr:
                continue
            stripped = raw_expr.strip()
            m_dq = _PURE_DOUBLE_STR_RE.match(stripped)
            m_sq = _PURE_SINGLE_STR_RE.match(stripped) if not m_dq else None
            if m_dq:
                quote, inner = '"', m_dq.group(1)
            elif m_sq:
                quote, inner = "'", m_sq.group(1)
            else:
                continue
            if not _is_nonempty(inner) or not _JP_CHAR_RE.search(inner):
                continue
            seq += 1
            uid = f"{seq:04d}"
            if not emitted_hdr:
                markers.append(MarkerEntry(before_uid=uid, text=header))
                emitted_hdr = True
            units.append(
                TextUnit(
                    uid=uid,
                    source=inner,
                    tokens=extract_critical_tokens(inner, profile="rpg"),
                    meta={
                        "rvdata2_file": filename,
                        "container": "common_event",
                        "ce_index": idx,
                        "op": "cmd_var_str",
                        "cmd_index": ci,
                        "quote": quote,
                    },
                )
            )

    if not units:
        return None
    return DocumentIR(
        doc_id="script_CommonEvents_Vars",
        doc_kind="script",
        rel_txt_path="scripts/CommonEvents_Vars.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": filename},
    )


def _extract_common_event_scripts(filename: str, root_obj: Any) -> Optional[DocumentIR]:
    """
    Safely extract display-only Japanese string literals inside CommonEvents `code=355/655`
    Ruby script blocks:
      1. `$game_variables[...] = "..."` (e.g. H-status titles like `Ｈに慣れない`)
      2. `com = "..."` & `text = "..."` (multi-line quest/notebook entries)
    Never touches internal engine keys like `item_choice_category = "釣り1"`.
    """
    if not isinstance(root_obj, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0

    for idx, ev in enumerate(root_obj):
        if not isinstance(ev, RubyObject):
            continue
        ev_id = ev.get("@id", idx)
        ev_name = _ruby_str_text(ev.get("@name")) or ""
        cmd_list = ev.get("@list")
        if not isinstance(cmd_list, list):
            continue
        emitted_hdr = False
        header = (
            f"---------- 【公共事件脚本 #{ev_id:04d}: {ev_name}】 ----------"
            if isinstance(ev_id, int)
            else f"---------- 【公共事件脚本 #{idx}: {ev_name}】 ----------"
        )

        i = 0
        n = len(cmd_list)
        while i < n:
            cmd = cmd_list[i]
            if not isinstance(cmd, RubyObject) or cmd.get("@code") != 355:
                i += 1
                continue
            start_i = i
            block_lines: List[str] = []
            while i < n:
                c2 = cmd_list[i]
                if not isinstance(c2, RubyObject) or c2.get("@code") not in (355, 655):
                    break
                if i > start_i and c2.get("@code") == 355:
                    break
                p2 = c2.get("@parameters") or []
                block_lines.append(_ruby_str_text(p2[0]) or "" if p2 else "")
                i += 1
            end_i = i
            joined = "\n".join(block_lines)
            if not _KANA_CHAR_RE.search(joined):
                continue

            # 1) Single-line `$game_variables[...] = "..."`
            for offset, ln in enumerate(block_lines):
                if ln.lstrip().startswith("#"):
                    continue
                for m_var in _SCRIPT_VAR_ASSIGN_RE.finditer(ln):
                    inner = m_var.group(2)
                    if not _is_nonempty(inner) or not _JP_CHAR_RE.search(inner):
                        continue
                    seq += 1
                    uid = f"{seq:04d}"
                    if not emitted_hdr:
                        markers.append(MarkerEntry(before_uid=uid, text=header))
                        emitted_hdr = True
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=inner,
                            tokens=extract_critical_tokens(inner, profile="rpg"),
                            meta={
                                "rvdata2_file": filename,
                                "container": "common_event",
                                "ce_index": idx,
                                "op": "cmd_script_line_span",
                                "cmd_index": start_i + offset,
                                "span_start": m_var.start(2),
                                "span_end": m_var.end(2),
                            },
                        )
                    )

            # 2) Notebook / Quest entries (`add_notebook_text` / `notebook_`)
            if "notebook" in joined:
                for offset, ln in enumerate(block_lines):
                    m_com = _SCRIPT_COM_ASSIGN_RE.search(ln)
                    if m_com and _JP_CHAR_RE.search(m_com.group(2)):
                        inner = m_com.group(2)
                        seq += 1
                        uid = f"{seq:04d}"
                        if not emitted_hdr:
                            markers.append(MarkerEntry(before_uid=uid, text=header))
                            emitted_hdr = True
                        units.append(
                            TextUnit(
                                uid=uid,
                                source=inner,
                                field_name="quest_title",
                                tokens=extract_critical_tokens(inner, profile="rpg"),
                                meta={
                                    "rvdata2_file": filename,
                                    "container": "common_event",
                                    "ce_index": idx,
                                    "op": "cmd_script_line_span",
                                    "cmd_index": start_i + offset,
                                    "span_start": m_com.start(2),
                                    "span_end": m_com.end(2),
                                },
                            )
                        )
                m_txt = _SCRIPT_TEXT_BLOCK_RE.search(joined)
                if m_txt and _JP_CHAR_RE.search(m_txt.group(2)):
                    raw_body = m_txt.group(2)
                    lead_nl = raw_body.startswith("\n")
                    trail_nl = raw_body.endswith("\n")
                    clean_body = raw_body.strip("\n")
                    if _is_nonempty(clean_body):
                        seq += 1
                        uid = f"{seq:04d}"
                        if not emitted_hdr:
                            markers.append(MarkerEntry(before_uid=uid, text=header))
                            emitted_hdr = True
                        units.append(
                            TextUnit(
                                uid=uid,
                                source=clean_body,
                                field_name="quest_text",
                                tokens=extract_critical_tokens(clean_body, profile="rpg"),
                                meta={
                                    "rvdata2_file": filename,
                                    "container": "common_event",
                                    "ce_index": idx,
                                    "op": "cmd_script_text_block",
                                    "cmd_start": start_i,
                                    "cmd_end": end_i,
                                    "lead_nl": lead_nl,
                                    "trail_nl": trail_nl,
                                },
                            )
                        )

    if not units:
        return None
    return DocumentIR(
        doc_id="script_CommonEvents_Scripts",
        doc_kind="script",
        rel_txt_path="scripts/CommonEvents_Scripts.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": filename},
    )


def _wrap_note_tag_lines(text: str, width: int = 22) -> List[str]:
    clean = text.replace("<", "＜").replace(">", "＞").replace("\r\n", "").replace("\n", "").strip()
    if not clean:
        return []
    lines: List[str] = []
    cur: List[str] = []
    cur_len = 0.0
    for ch in clean:
        w = 0.55 if ord(ch) < 128 else 1.0
        if cur_len + w > width and cur:
            lines.append("".join(cur))
            cur = [ch]
            cur_len = w
        else:
            cur.append(ch)
            cur_len += w
    if cur:
        lines.append("".join(cur))
    return lines


def _ruby_str_text(val: Any) -> Optional[str]:
    if isinstance(val, RubyString):
        return val.text()
    return None


def _is_nonempty(text: Optional[str]) -> bool:
    return bool(text and text.strip())


def _extract_database_array(
    filename: str,
    root_obj: Any,
    fields: List[str],
) -> Optional[DocumentIR]:
    if not isinstance(root_obj, list):
        return None
    stem = Path(filename).stem
    units: List[TextUnit] = []
    seq = 0

    for idx, item in enumerate(root_obj):
        if not isinstance(item, RubyObject):
            continue
        item_id = item.get("@id", idx)
        for field_ivar in fields:
            txt = _ruby_str_text(item.get(field_ivar))
            if not _is_nonempty(txt):
                continue
            assert txt is not None
            seq += 1
            uid = f"{seq:04d}"
            fname = field_ivar.lstrip("@")
            units.append(
                TextUnit(
                    uid=uid,
                    source=txt,
                    field_name=fname,
                    context=f"{stem}#{item_id:04d}" if isinstance(item_id, int) else f"{stem}#{idx}",
                    tokens=extract_critical_tokens(txt, profile="rpg"),
                    meta={
                        "rvdata2_file": filename,
                        "op": "array_ivar",
                        "index": idx,
                        "ivar": field_ivar,
                    },
                )
            )

        # Also extract <図鑑特徴:...> encyclopedia descriptions from @note if present
        note_txt = _ruby_str_text(item.get("@note"))
        if note_txt and "<図鑑特徴:" in note_txt:
            tag_matches = list(_NOTE_ENCYCLOPEDIA_TAG_RE.finditer(note_txt))
            if tag_matches:
                joined_note = "".join(m.group(1) for m in tag_matches)
                if _is_nonempty(joined_note):
                    seq += 1
                    uid = f"{seq:04d}"
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=joined_note,
                            field_name="note_encyclopedia",
                            context=f"{stem}#{item_id:04d}" if isinstance(item_id, int) else f"{stem}#{idx}",
                            tokens=extract_critical_tokens(joined_note, profile="rpg"),
                            meta={
                                "rvdata2_file": filename,
                                "op": "array_note_tag",
                                "index": idx,
                                "tag_name": "図鑑特徴",
                            },
                        )
                    )

    if not units:
        return None

    return DocumentIR(
        doc_id=f"db_{stem}",
        doc_kind="database",
        rel_txt_path=f"database/{stem}.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"rvdata2_file": filename},
    )


def _extract_system_rvdata2(filename: str, sys_obj: Any) -> Optional[DocumentIR]:
    if not isinstance(sys_obj, RubyObject):
        return None
    units: List[TextUnit] = []
    seq = 0

    def _add(txt: str, field_name: str, context: str, meta: Dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=txt,
                field_name=field_name,
                context=context,
                tokens=extract_critical_tokens(txt, profile="rpg"),
                meta=meta,
            )
        )

    for ivar in ("@game_title", "@currency_unit"):
        txt = _ruby_str_text(sys_obj.get(ivar))
        if _is_nonempty(txt):
            assert txt is not None
            _add(
                txt,
                ivar.lstrip("@"),
                f"System.{ivar.lstrip('@')}",
                {"rvdata2_file": filename, "op": "root_ivar", "ivar": ivar},
            )

    for list_ivar in ("@elements", "@skill_types", "@weapon_types", "@armor_types"):
        arr = sys_obj.get(list_ivar)
        if not isinstance(arr, list):
            continue
        for idx, elem in enumerate(arr):
            txt = _ruby_str_text(elem)
            if _is_nonempty(txt):
                assert txt is not None
                _add(
                    txt,
                    list_ivar.lstrip("@"),
                    f"System.{list_ivar.lstrip('@')}[{idx}]",
                    {
                        "rvdata2_file": filename,
                        "op": "root_list_item",
                        "ivar": list_ivar,
                        "index": idx,
                    },
                )

    terms = sys_obj.get("@terms")
    if isinstance(terms, RubyObject):
        for term_ivar in ("@basic", "@params", "@etypes", "@commands"):
            arr = terms.get(term_ivar)
            if not isinstance(arr, list):
                continue
            for idx, elem in enumerate(arr):
                txt = _ruby_str_text(elem)
                if _is_nonempty(txt):
                    assert txt is not None
                    _add(
                        txt,
                        f"terms.{term_ivar.lstrip('@')}",
                        f"System.terms.{term_ivar.lstrip('@')}[{idx}]",
                        {
                            "rvdata2_file": filename,
                            "op": "terms_list_item",
                            "ivar": term_ivar,
                            "index": idx,
                        },
                    )

    if not units:
        return None

    return DocumentIR(
        doc_id="db_System",
        doc_kind="database",
        rel_txt_path="database/System.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"rvdata2_file": filename},
    )


def _extract_mapinfos_rvdata2(filename: str, root_obj: Any) -> Optional[DocumentIR]:
    if not isinstance(root_obj, RubyHash):
        return None
    units: List[TextUnit] = []
    seq = 0

    for pair_idx, (map_id, info_obj) in enumerate(root_obj.pairs):
        if not isinstance(info_obj, RubyObject):
            continue
        txt = _ruby_str_text(info_obj.get("@name"))
        if not _is_nonempty(txt):
            continue
        assert txt is not None
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=txt,
                field_name="name",
                context=f"MapInfo#{map_id}",
                tokens=extract_critical_tokens(txt, profile="rpg"),
                meta={
                    "rvdata2_file": filename,
                    "op": "hash_pair_ivar",
                    "pair_index": pair_idx,
                    "ivar": "@name",
                },
            )
        )

    if not units:
        return None

    return DocumentIR(
        doc_id="db_MapInfos",
        doc_kind="database",
        rel_txt_path="database/MapInfos.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        meta={"rvdata2_file": filename},
    )


def _extract_command_list(
    filename: str,
    cmd_list: Any,
    container_meta: Dict[str, Any],
    units: List[TextUnit],
    markers: List[MarkerEntry],
    section_header: Optional[str],
    seq_ref: List[int],
) -> None:
    """Extract Show Text (401), Scrolling Text (405), Choices (102), and Name changes (320/324)."""
    if not isinstance(cmd_list, list):
        return

    emitted_header = False

    def _next_uid() -> str:
        nonlocal emitted_header
        seq_ref[0] += 1
        uid = f"{seq_ref[0]:04d}"
        if section_header and not emitted_header:
            markers.append(MarkerEntry(before_uid=uid, text=section_header))
            emitted_header = True
        return uid

    i = 0
    n = len(cmd_list)
    while i < n:
        cmd = cmd_list[i]
        if not isinstance(cmd, RubyObject):
            i += 1
            continue
        code = cmd.get("@code")
        params = cmd.get("@parameters")

        # 401 (Show Text body) & 405 (Scrolling Text body): merge consecutive lines into 1 unit
        if code in (401, 405) and isinstance(params, list) and params:
            start_i = i
            lines: List[str] = []
            while i < n:
                c2 = cmd_list[i]
                if not isinstance(c2, RubyObject) or c2.get("@code") != code:
                    break
                p2 = c2.get("@parameters")
                if not isinstance(p2, list) or not p2:
                    break
                line_txt = _ruby_str_text(p2[0])
                if line_txt is None:
                    break
                lines.append(line_txt)
                i += 1
            joined = "\n".join(lines)
            if _is_nonempty(joined):
                uid = _next_uid()
                meta = dict(container_meta)
                meta.update(
                    {
                        "rvdata2_file": filename,
                        "op": "cmd_text_block",
                        "cmd_code": code,
                        "cmd_start": start_i,
                        "cmd_end": i,  # exclusive
                    }
                )
                units.append(
                    TextUnit(
                        uid=uid,
                        source=joined,
                        tokens=extract_critical_tokens(joined, profile="rpg"),
                        meta=meta,
                    )
                )
            continue

        # 102 (Show Choices): params[0] is list of choice RubyStrings
        if code == 102 and isinstance(params, list) and params and isinstance(params[0], list):
            for c_idx, choice_val in enumerate(params[0]):
                c_txt = _ruby_str_text(choice_val)
                if _is_nonempty(c_txt):
                    assert c_txt is not None
                    uid = _next_uid()
                    meta = dict(container_meta)
                    meta.update(
                        {
                            "rvdata2_file": filename,
                            "op": "cmd_choice",
                            "cmd_index": i,
                            "choice_index": c_idx,
                        }
                    )
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=c_txt,
                            field_name=f"choice_{c_idx + 1}",
                            tokens=extract_critical_tokens(c_txt, profile="rpg"),
                            meta=meta,
                        )
                    )
            i += 1
            continue

        # 320 (Change Actor Name) / 324 (Change Actor Nickname): params[1] is RubyString
        if code in (320, 324) and isinstance(params, list) and len(params) >= 2:
            val_txt = _ruby_str_text(params[1])
            if _is_nonempty(val_txt):
                assert val_txt is not None
                uid = _next_uid()
                meta = dict(container_meta)
                meta.update(
                    {
                        "rvdata2_file": filename,
                        "op": "cmd_param",
                        "cmd_index": i,
                        "param_index": 1,
                    }
                )
                units.append(
                    TextUnit(
                        uid=uid,
                        source=val_txt,
                        field_name="actor_name" if code == 320 else "actor_nickname",
                        tokens=extract_critical_tokens(val_txt, profile="rpg"),
                        meta=meta,
                    )
                )
            i += 1
            continue

        # 108 ("選択肢ヘルプ") + consecutive 408 lines: RPG Maker Choice Help plugin visible text
        if code == 108 and isinstance(params, list) and params:
            tag_txt = _ruby_str_text(params[0])
            if tag_txt is not None and tag_txt.strip() == "選択肢ヘルプ":
                i += 1
                start_i = i
                lines = []
                while i < n:
                    c2 = cmd_list[i]
                    if not isinstance(c2, RubyObject) or c2.get("@code") != 408:
                        break
                    p2 = c2.get("@parameters")
                    if not isinstance(p2, list) or not p2:
                        break
                    line_txt = _ruby_str_text(p2[0])
                    if line_txt is None:
                        break
                    lines.append(line_txt)
                    i += 1
                joined = "\n".join(lines)
                if _is_nonempty(joined):
                    uid = _next_uid()
                    meta = dict(container_meta)
                    meta.update(
                        {
                            "rvdata2_file": filename,
                            "op": "cmd_text_block",
                            "cmd_code": 408,
                            "cmd_start": start_i,
                            "cmd_end": i,  # exclusive
                        }
                    )
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=joined,
                            field_name="choice_help",
                            tokens=extract_critical_tokens(joined, profile="rpg"),
                            meta=meta,
                        )
                    )
                continue

        i += 1


def _extract_common_events(filename: str, root_obj: Any) -> Optional[DocumentIR]:
    if not isinstance(root_obj, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    for ce_idx, ce in enumerate(root_obj):
        if not isinstance(ce, RubyObject):
            continue
        ce_id = ce.get("@id", ce_idx)
        ce_name = _ruby_str_text(ce.get("@name")) or ""
        header = f"---------- 【公共事件 #{ce_id:04d}: {ce_name}】 ----------" if isinstance(ce_id, int) else None
        _extract_command_list(
            filename=filename,
            cmd_list=ce.get("@list"),
            container_meta={"container": "common_event", "ce_index": ce_idx},
            units=units,
            markers=markers,
            section_header=header,
            seq_ref=seq_ref,
        )

    if not units:
        return None

    return DocumentIR(
        doc_id="script_CommonEvents",
        doc_kind="script",
        rel_txt_path="scripts/CommonEvents.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": filename},
    )


def _extract_troops(filename: str, root_obj: Any) -> Optional[DocumentIR]:
    if not isinstance(root_obj, list):
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    for t_idx, troop in enumerate(root_obj):
        if not isinstance(troop, RubyObject):
            continue
        pages = troop.get("@pages")
        if not isinstance(pages, list):
            continue
        t_id = troop.get("@id", t_idx)
        t_name = _ruby_str_text(troop.get("@name")) or ""
        for p_idx, page in enumerate(pages):
            if not isinstance(page, RubyObject):
                continue
            header = f"---------- 【敌群事件 #{t_id} ({t_name}) Page {p_idx + 1}】 ----------"
            _extract_command_list(
                filename=filename,
                cmd_list=page.get("@list"),
                container_meta={
                    "container": "troop_page",
                    "troop_index": t_idx,
                    "page_index": p_idx,
                },
                units=units,
                markers=markers,
                section_header=header,
                seq_ref=seq_ref,
            )

    if not units:
        return None

    return DocumentIR(
        doc_id="script_Troops",
        doc_kind="script",
        rel_txt_path="scripts/Troops.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": filename},
    )


def _extract_map(filename: str, map_obj: Any) -> Optional[DocumentIR]:
    if not isinstance(map_obj, RubyObject):
        return None
    stem = Path(filename).stem
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq_ref = [0]

    disp = _ruby_str_text(map_obj.get("@display_name"))
    if _is_nonempty(disp):
        assert disp is not None
        seq_ref[0] += 1
        units.append(
            TextUnit(
                uid=f"{seq_ref[0]:04d}",
                source=disp,
                field_name="display_name",
                context=f"{stem}.display_name",
                tokens=extract_critical_tokens(disp, profile="rpg"),
                meta={"rvdata2_file": filename, "op": "root_ivar", "ivar": "@display_name"},
            )
        )

    events = map_obj.get("@events")
    if isinstance(events, RubyHash):
        # Sort by event ID for readable script order while preserving pair_index for O(1) inject
        indexed_pairs = list(enumerate(events.pairs))
        indexed_pairs.sort(key=lambda item: item[1][0] if isinstance(item[1][0], int) else 0)
        for pair_idx, (ev_id, ev_obj) in indexed_pairs:
            if not isinstance(ev_obj, RubyObject):
                continue
            pages = ev_obj.get("@pages")
            if not isinstance(pages, list):
                continue
            ev_name = _ruby_str_text(ev_obj.get("@name")) or ""
            for p_idx, page in enumerate(pages):
                if not isinstance(page, RubyObject):
                    continue
                header = f"---------- 【{stem} 事件 #{ev_id} ({ev_name}) Page {p_idx + 1}】 ----------"
                _extract_command_list(
                    filename=filename,
                    cmd_list=page.get("@list"),
                    container_meta={
                        "container": "map_event_page",
                        "pair_index": pair_idx,
                        "page_index": p_idx,
                    },
                    units=units,
                    markers=markers,
                    section_header=header,
                    seq_ref=seq_ref,
                )

    if not units:
        return None

    return DocumentIR(
        doc_id=f"script_{stem}",
        doc_kind="script",
        rel_txt_path=f"scripts/{stem}.txt",
        source_file=f"Data/{filename}",
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": filename},
    )


def _resolve_command_list(root_obj: Any, meta: Dict[str, Any]) -> List[Any]:
    container = meta["container"]
    if container == "common_event":
        return root_obj[int(meta["ce_index"])].get("@list")
    if container == "troop_page":
        return root_obj[int(meta["troop_index"])].get("@pages")[int(meta["page_index"])].get("@list")
    if container == "map_event_page":
        events: RubyHash = root_obj.get("@events")
        _, ev_obj = events.pairs[int(meta["pair_index"])]
        return ev_obj.get("@pages")[int(meta["page_index"])].get("@list")
    raise ValueError(f"未知命令容器类型：{container}")


_SCRIPTS_UI_SKIP_NAMES = (
    "window_nameedit",
    "window_nameinput",
    "gameloc_chinese_font",
    "デバッグ",
    "debug",
    "ゲーム画面倍率切替",
    "lnx",
)
_SCRIPTS_UI_SKIP_LINE_TOKENS = (
    "$imported",
    "load_data",
    "Cache.",
    "Audio.",
    "RPG::SE",
    "RPG::BGM",
    "RPG::BGS",
    "RPG::ME",
    "Font.",
    "Bitmap.new",
    "raise ",
    "msgbox",
    "p ",
    "=~ /",
    ".match(/",
)
_SCRIPTS_UI_BAD_VAL_TOKENS = (
    "#{",
    "Graphics/",
    "Audio/",
    "Data/",
    "System/",
    "Fonts/",
    ".png",
    ".ogg",
    ".wav",
    ".rvdata2",
    "ＭＳ",
    "VL ",
    "OK:",
    "<",
    ">",
)
_SCRIPTS_UI_JP_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_SCRIPTS_UI_KANJI_RE = re.compile(r"[\u4e00-\u9fff]")


def _scan_ruby_line_literals(line: str) -> List[Tuple[int, int, str, str, str]]:
    """
    Scan a single Ruby source line for quoted string literals outside comments.
    Returns list of (start_idx, end_idx, quote_char, raw_inner, trailing_code_stripped).
    """
    results: List[Tuple[int, int, str, str, str]] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch == "#":
            break  # comment starts outside quotes
        if ch in ('"', "'"):
            q = ch
            start = i
            i += 1
            esc = False
            while i < n:
                c = line[i]
                if esc:
                    esc = False
                    i += 1
                    continue
                if c == "\\":
                    esc = True
                    i += 1
                    continue
                if c == q:
                    end = i + 1
                    inner = line[start + 1 : i]
                    trailing = line[end:].lstrip()
                    results.append((start, end, q, inner, trailing))
                    i = end
                    break
                i += 1
            else:
                break
        else:
            i += 1
    return results


def _unescape_ruby_literal(inner: str, quote: str) -> str:
    if quote == "'":
        return inner.replace("\\'", "'").replace("\\\\", "\\")
    out: List[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt == '"':
                out.append('"')
                i += 2
                continue
            if nxt == "#":
                out.append("#")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _escape_ruby_literal(text: str, quote: str) -> str:
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    if quote == "'":
        return s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", " ")
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("#", "\\#")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )


def _extract_scripts_ui(rvdata2_file: str, arr: Any) -> Optional[DocumentIR]:
    """
    Extract UI-facing Japanese string literals from Data/Scripts.rvdata2
    (Vocab battle/shop/save messages, Custom Menu labels, Status/Equipment/CG/Encyclopedia UI).
    """
    if not isinstance(arr, list) or not arr:
        return None
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0

    for script_idx, entry in enumerate(arr):
        if not (isinstance(entry, list) and len(entry) >= 3):
            continue
        script_name = _ruby_str_text(entry[1]) or f"Script_{script_idx}"
        low_name = script_name.lower()
        if any(skip in low_name for skip in _SCRIPTS_UI_SKIP_NAMES):
            continue
        if not isinstance(entry[2], RubyString):
            continue
        try:
            code = zlib.decompress(entry[2].raw).decode("utf-8", errors="ignore")
        except Exception:
            continue
        if not _SCRIPTS_UI_JP_RE.search(code):
            continue

        script_first = True
        lines = code.splitlines()
        for line_idx, line in enumerate(lines):
            st = line.lstrip()
            if not st or st.startswith("#"):
                continue
            if any(tok in line for tok in _SCRIPTS_UI_SKIP_LINE_TOKENS):
                continue
            lits = _scan_ruby_line_literals(line)
            if not lits:
                continue
            for lit_idx, (_s, _e, quote, inner, trailing) in enumerate(lits):
                if not inner or not _SCRIPTS_UI_JP_RE.search(inner):
                    continue
                if inner.endswith("\\"):
                    continue
                if any(bad in inner for bad in _SCRIPTS_UI_BAD_VAL_TOKENS):
                    continue
                # Skip hash keys like "内部キー" => ...
                if trailing.startswith("=>"):
                    continue
                decoded = _unescape_ruby_literal(inner, quote)
                if not decoded.strip():
                    continue
                # Skip 1-char pure kana noise (e.g. "あ", "・")
                if len(decoded.strip()) <= 1 and not _SCRIPTS_UI_KANJI_RE.search(decoded):
                    continue
                seq += 1
                uid = f"{seq:04d}"
                if script_first:
                    markers.append(MarkerEntry(before_uid=uid, text=f"---------- 【Scripts: {script_name}】 ----------"))
                    script_first = False
                units.append(
                    TextUnit(
                        uid=uid,
                        source=decoded,
                        field_name=f"script_{script_idx}",
                        context=f"{script_name}:L{line_idx + 1}",
                        tokens=extract_critical_tokens(decoded, profile="rpg"),
                        meta={
                            "rvdata2_file": rvdata2_file,
                            "op": "scripts_ruby_literal",
                            "script_index": script_idx,
                            "script_name": script_name,
                            "line_index": line_idx,
                            "literal_index": lit_idx,
                            "quote": quote,
                            "orig_inner": inner,
                        },
                    )
                )

    if not units:
        return None
    return DocumentIR(
        doc_id="db_Scripts_UI",
        doc_kind="database",
        rel_txt_path="database/Scripts_UI.txt",
        source_file=rvdata2_file,
        token_profile="rpg",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"rvdata2_file": rvdata2_file, "extended_source": "scripts_ui"},
    )


def _apply_units_to_rvdata2(root_obj: Any, units_and_texts: List[Tuple[TextUnit, str]]) -> None:
    """
    Apply translated strings onto a deserialized Ruby Marshal AST.
    Always assigns fresh RubyString.from_utf8() instances to avoid mutating shared @ links.
    Applies command-list text blocks in reverse order per list so index splicing never shifts earlier offsets.
    """
    cmd_block_ops: List[Tuple[List[Any], int, int, int, str]] = []
    script_line_spans: Dict[Tuple[int, int], Tuple[List[Any], int, List[Tuple[int, int, str]]]] = {}
    script_text_blocks: List[Tuple[List[Any], int, int, bool, bool, str]] = []
    scripts_ruby_updates: Dict[int, Dict[int, List[Tuple[int, str, str, str]]]] = {}

    for unit, new_text in units_and_texts:
        m = unit.meta
        op = m["op"]
        if op == "array_ivar":
            root_obj[int(m["index"])].set(m["ivar"], RubyString.from_utf8(new_text))
        elif op == "array_note_tag":
            obj = root_obj[int(m["index"])]
            orig_note = _ruby_str_text(obj.get("@note")) or ""
            first_m = _NOTE_ENCYCLOPEDIA_TAG_RE.search(orig_note)
            if first_m:
                eol = "\r\n" if "\r\n" in orig_note else "\n"
                tag_name = str(m.get("tag_name") or "図鑑特徴")
                wrapped = _wrap_note_tag_lines(new_text, width=22)
                new_block = eol.join(f"<{tag_name}:{ln}>" for ln in wrapped)
                before = orig_note[: first_m.start()]
                rest = _NOTE_ENCYCLOPEDIA_LINE_RE.sub("", orig_note[first_m.start() :])
                if rest and not rest.startswith(("\r", "\n")):
                    updated_note = before + new_block + eol + rest
                elif rest:
                    updated_note = before + new_block + rest
                else:
                    updated_note = before + new_block
                obj.set("@note", RubyString.from_utf8(updated_note))
        elif op == "root_ivar":
            root_obj.set(m["ivar"], RubyString.from_utf8(new_text))
        elif op == "root_list_item":
            root_obj.get(m["ivar"])[int(m["index"])] = RubyString.from_utf8(new_text)
        elif op == "terms_list_item":
            root_obj.get("@terms").get(m["ivar"])[int(m["index"])] = RubyString.from_utf8(new_text)
        elif op == "hash_pair_ivar":
            _, obj = root_obj.pairs[int(m["pair_index"])]
            obj.set(m["ivar"], RubyString.from_utf8(new_text))
        elif op == "scripts_ruby_literal":
            s_idx = int(m["script_index"])
            l_idx = int(m["line_index"])
            lit_idx = int(m["literal_index"])
            quote = str(m.get("quote") or '"')
            orig_inner = str(m.get("orig_inner") or "")
            scripts_ruby_updates.setdefault(s_idx, {}).setdefault(l_idx, []).append((lit_idx, quote, orig_inner, new_text))
        elif op == "cmd_choice":
            cmd_list = _resolve_command_list(root_obj, m)
            cmd = cmd_list[int(m["cmd_index"])]
            cmd.get("@parameters")[0][int(m["choice_index"])] = RubyString.from_utf8(new_text)
        elif op == "cmd_param":
            cmd_list = _resolve_command_list(root_obj, m)
            cmd = cmd_list[int(m["cmd_index"])]
            cmd.get("@parameters")[int(m["param_index"])] = RubyString.from_utf8(new_text)
        elif op == "cmd_var_str":
            cmd_list = _resolve_command_list(root_obj, m)
            cmd = cmd_list[int(m["cmd_index"])]
            quote = str(m.get("quote") or '"')
            escaped = _escape_ruby_str(new_text, quote=quote).replace("\n", "\\n")
            cmd.get("@parameters")[4] = RubyString.from_utf8(f"{quote}{escaped}{quote}")
        elif op == "cmd_script_line_span":
            cmd_list = _resolve_command_list(root_obj, m)
            ci = int(m["cmd_index"])
            key = (id(cmd_list), ci)
            if key not in script_line_spans:
                script_line_spans[key] = (cmd_list, ci, [])
            script_line_spans[key][2].append((int(m["span_start"]), int(m["span_end"]), new_text))
        elif op == "cmd_script_text_block":
            cmd_list = _resolve_command_list(root_obj, m)
            script_text_blocks.append(
                (
                    cmd_list,
                    int(m["cmd_start"]),
                    int(m["cmd_end"]),
                    bool(m.get("lead_nl", False)),
                    bool(m.get("trail_nl", False)),
                    new_text,
                )
            )
        elif op == "cmd_text_block":
            cmd_list = _resolve_command_list(root_obj, m)
            cmd_block_ops.append(
                (cmd_list, int(m["cmd_start"]), int(m["cmd_end"]), int(m["cmd_code"]), new_text)
            )
        else:
            raise ValueError(f"未知回封操作类型：{op}")

    # Apply in-place Ruby script line span replacements first (before any splicing shifts indices)
    for cmd_list, ci, spans in script_line_spans.values():
        cmd = cmd_list[ci]
        orig_line = _ruby_str_text(cmd.get("@parameters")[0]) or ""
        updated_line = orig_line
        for s_start, s_end, txt in sorted(spans, key=lambda x: x[0], reverse=True):
            esc = _escape_ruby_str(txt, quote='"').replace("\n", "\\n")
            updated_line = updated_line[:s_start] + esc + updated_line[s_end:]
        cmd.get("@parameters")[0] = RubyString.from_utf8(updated_line)

    # Combine splice operations (cmd_text_block + cmd_script_text_block) and apply in reverse start order
    all_splices: List[Tuple[int, int, str, Any]] = []
    for item in cmd_block_ops:
        all_splices.append((id(item[0]), item[1], "text", item))
    for item in script_text_blocks:
        all_splices.append((id(item[0]), item[1], "script_text", item))
    all_splices.sort(key=lambda x: (x[0], x[1]), reverse=True)

    for _lid, _si, kind, payload in all_splices:
        if kind == "text":
            cmd_list, start_i, end_i, code, new_text = payload
            new_lines = new_text.split("\n")
            orig_slice = cmd_list[start_i:end_i]
            if len(new_lines) == len(orig_slice):
                for cmd, line in zip(orig_slice, new_lines):
                    cmd.get("@parameters")[0] = RubyString.from_utf8(line)
            else:
                indent = orig_slice[0].get("@indent", 0) if orig_slice else 0
                rebuilt_cmds: List[RubyObject] = []
                for line in new_lines:
                    c = RubyObject(cls=RubySymbol("RPG::EventCommand"))
                    c.set("@code", code)
                    c.set("@indent", indent)
                    c.set("@parameters", [RubyString.from_utf8(line)])
                    rebuilt_cmds.append(c)
                cmd_list[start_i:end_i] = rebuilt_cmds
        else:
            cmd_list, start_i, end_i, lead_nl, trail_nl, new_text = payload
            orig_slice = cmd_list[start_i:end_i]
            orig_lines = [_ruby_str_text((c.get("@parameters") or [None])[0]) or "" for c in orig_slice]
            joined = "\n".join(orig_lines)
            m_txt = _SCRIPT_TEXT_BLOCK_RE.search(joined)
            if not m_txt:
                continue
            esc_body = _escape_ruby_str(new_text, quote='"')
            wrapped_body = ("\n" if lead_nl else "") + esc_body + ("\n" if trail_nl else "")
            updated_joined = joined[: m_txt.start(2)] + wrapped_body + joined[m_txt.end(2) :]
            new_lines = updated_joined.split("\n")
            indent = orig_slice[0].get("@indent", 0) if orig_slice else 0
            rebuilt_cmds = []
            for li, line in enumerate(new_lines):
                c = RubyObject(cls=RubySymbol("RPG::EventCommand"))
                c.set("@code", 355 if li == 0 else 655)
                c.set("@indent", indent)
                c.set("@parameters", [RubyString.from_utf8(line)])
                rebuilt_cmds.append(c)
            cmd_list[start_i:end_i] = rebuilt_cmds

    if scripts_ruby_updates and isinstance(root_obj, list):
        for s_idx, line_map in scripts_ruby_updates.items():
            if not (0 <= s_idx < len(root_obj)):
                continue
            entry = root_obj[s_idx]
            if not (isinstance(entry, list) and len(entry) >= 3 and isinstance(entry[2], RubyString)):
                continue
            orig_raw = zlib.decompress(entry[2].raw).decode("utf-8", errors="ignore")
            eol = "\r\n" if "\r\n" in orig_raw else "\n"
            lines = orig_raw.split(eol)
            changed = False
            for l_idx, reps in line_map.items():
                if not (0 <= l_idx < len(lines)):
                    continue
                line = lines[l_idx]
                lits = _scan_ruby_line_literals(line)
                span_reps: List[Tuple[int, int, str]] = []
                for lit_idx, quote, orig_inner, new_text in reps:
                    if 0 <= lit_idx < len(lits):
                        st_i, en_i, q_ch, cur_inner, _tr = lits[lit_idx]
                        if cur_inner == orig_inner and q_ch == quote:
                            escaped = _escape_ruby_literal(new_text, quote)
                            span_reps.append((st_i + 1, en_i - 1, escaped))
                if span_reps:
                    for st_i, en_i, repl in sorted(span_reps, key=lambda x: x[0], reverse=True):
                        line = line[:st_i] + repl + line[en_i:]
                    lines[l_idx] = line
                    changed = True
            if changed:
                new_code = eol.join(lines)
                entry[2] = RubyString(zlib.compress(new_code.encode("utf-8")), ivars=list(entry[2].ivars))


_CHINESE_FONT_PATCH_NAME = "GameLoc_Chinese_Font"

RPG_FONT_PRESETS: Dict[str, Dict[str, Any]] = {
    "source_han_sans": {
        "label": "思源黑体",
        "fonts": [
            "Noto Sans SC",
            "思源黑体 CN",
            "Source Han Sans SC",
            "思源黑体",
            "黑体",
            "SimHei",
            "微软雅黑",
            "Microsoft YaHei",
            "VL Gothic",
        ],
    },
    "ms_yahei": {
        "label": "微软雅黑",
        "fonts": ["Microsoft YaHei", "微软雅黑", "Microsoft YaHei UI", "Noto Sans SC", "SimHei", "VL Gothic"],
    },
    "simhei": {
        "label": "黑体",
        "fonts": ["SimHei", "黑体", "Noto Sans SC", "Microsoft YaHei", "VL Gothic"],
    },
    "source_han_serif": {
        "label": "思源宋体",
        "fonts": ["Noto Serif SC", "思源宋体 CN", "Source Han Serif SC", "思源宋体", "宋体", "SimSun", "Noto Sans SC"],
    },
    "kaiti": {
        "label": "楷体",
        "fonts": ["KaiTi", "楷体", "STKaiti", "Noto Serif SC", "Microsoft YaHei"],
    },
}

_JP_FONT_INTERCEPT_RE = (
    r"/VL.*Gothic|MS.*Gothic|MS.*Mincho|ＭＳ|Meiryo|メイリオ|"
    r"Yu.*Gothic|Yu.*Mincho|游ゴシック|游明朝|Ume|IPA|HGP|Hiragino|ヒラギノ/i"
)


def resolve_rpg_font_chain(
    font_preset: Optional[str] = None,
    custom_font: Optional[str] = None,
) -> List[str]:
    """Resolve an RPG font preset or custom font name into a prioritized fallback chain."""
    preset_key = str(font_preset or "source_han_sans").strip()
    custom = str(custom_font or "").strip()
    base_chain = list(RPG_FONT_PRESETS["source_han_sans"]["fonts"])
    if preset_key == "custom" and custom:
        chain = [custom] + [f for f in base_chain if f != custom]
        return chain
    if preset_key in RPG_FONT_PRESETS:
        return list(RPG_FONT_PRESETS[preset_key]["fonts"])
    if custom:
        return [custom] + [f for f in base_chain if f != custom]
    return base_chain


def _build_rgss3_font_patch_ruby(font_names: List[str]) -> str:
    ruby_arr = ", ".join('"' + _escape_ruby_str(fn, quote='"') + '"' for fn in font_names if fn)
    return f"""# GameLoc Chinese Font Patch
GAMELOC_CN_FONTS = [{ruby_arr}]
Font.default_name = GAMELOC_CN_FONTS

class Font
  alias gameloc_orig_initialize initialize
  def initialize(name = Font.default_name, size = Font.default_size)
    if !name.equal?(GAMELOC_CN_FONTS) && (
      (name.is_a?(String) && name =~ {_JP_FONT_INTERCEPT_RE}) ||
      (name.is_a?(Array) && name.any? {{ |n| n.is_a?(String) && n =~ {_JP_FONT_INTERCEPT_RE} }})
    )
      name = GAMELOC_CN_FONTS
    end
    gameloc_orig_initialize(name, size)
  end

  alias gameloc_orig_name_set name=
  def name=(val)
    if !val.equal?(GAMELOC_CN_FONTS) && (
      (val.is_a?(String) && val =~ {_JP_FONT_INTERCEPT_RE}) ||
      (val.is_a?(Array) && val.any? {{ |n| n.is_a?(String) && n =~ {_JP_FONT_INTERCEPT_RE} }})
    )
      val = GAMELOC_CN_FONTS
    end
    gameloc_orig_name_set(val)
  end
end
"""


def _find_rgss3_main_index(arr: List[Any]) -> int:
    """Locate the RGSS3 Main entry script so font patch always runs BEFORE rgss_main."""
    # Pass 1: exact script name "Main" (scanning from end)
    for idx in range(len(arr) - 1, -1, -1):
        s = arr[idx]
        if isinstance(s, list) and len(s) >= 2 and isinstance(s[1], RubyString):
            if s[1].text().strip().lower() == "main":
                return idx
    # Pass 2: script body calling rgss_main or SceneManager.run
    for idx in range(len(arr) - 1, -1, -1):
        s = arr[idx]
        if isinstance(s, list) and len(s) >= 3 and isinstance(s[2], RubyString):
            try:
                src = zlib.decompress(s[2].raw).decode("utf-8", errors="ignore")
            except Exception:
                continue
            if "rgss_main" in src or "SceneManager.run" in src:
                return idx
    return max(0, len(arr) - 1)


def patch_rgss3_scripts_chinese_font(
    raw_bytes: bytes,
    font_names: Optional[List[str]] = None,
    enabled: bool = True,
) -> bytes:
    """Idempotently inject (or remove) uniform Chinese font fallback into Data/Scripts.rvdata2."""
    arr = loads(raw_bytes)
    if not isinstance(arr, list) or not arr:
        return raw_bytes
    sample = arr[-1]
    name_ivars = list(sample[1].ivars) if isinstance(sample, list) and len(sample) >= 3 and isinstance(sample[1], RubyString) else []
    code_ivars = list(sample[2].ivars) if isinstance(sample, list) and len(sample) >= 3 and isinstance(sample[2], RubyString) else []
    arr = [
        s
        for s in arr
        if not (
            isinstance(s, list)
            and len(s) >= 2
            and isinstance(s[1], RubyString)
            and s[1].text() == _CHINESE_FONT_PATCH_NAME
        )
    ]
    if enabled:
        chain = font_names if (font_names and len(font_names) > 0) else resolve_rpg_font_chain("source_han_sans")
        ruby_code = _build_rgss3_font_patch_ruby(chain)
        code_bytes = zlib.compress(ruby_code.encode("utf-8"))
        entry = [
            99990001,
            RubyString(_CHINESE_FONT_PATCH_NAME.encode("utf-8"), ivars=name_ivars),
            RubyString(code_bytes, ivars=code_ivars),
        ]
        insert_pos = _find_rgss3_main_index(arr)
        arr.insert(insert_pos, entry)
    out = dumps(arr)
    loads(out)
    return out


def patch_rgss3_workspace_font(
    workspace: GameWorkspace,
    *,
    enabled: bool = True,
    font_preset: str = "source_han_sans",
    custom_font: str = "",
) -> Dict[str, Any]:
    """Standalone font-only injection into 05_patch_output/Data/Scripts.rvdata2 (read-only game dir)."""
    unpacked_scripts = workspace.unpacked_dir / "Data" / "Scripts.rvdata2"
    out_scripts = workspace.patch_output_dir / "Data" / "Scripts.rvdata2"
    base_path = out_scripts if out_scripts.is_file() else unpacked_scripts
    if not base_path.is_file():
        raise FileNotFoundError(f"未找到 Scripts.rvdata2：{unpacked_scripts}")
    chain = resolve_rpg_font_chain(font_preset, custom_font)
    patched = patch_rgss3_scripts_chinese_font(base_path.read_bytes(), font_names=chain, enabled=enabled)
    out_scripts.parent.mkdir(parents=True, exist_ok=True)
    out_scripts.write_bytes(patched)
    return {
        "ok": True,
        "enabled": bool(enabled),
        "font_preset": font_preset,
        "custom_font": custom_font,
        "font_chain": chain,
        "output_path": str(out_scripts),
    }


class RpgMakerRgss3Adapter(GameAdapter):
    """Pure-Python RPG Maker VX Ace (RGSS3 / Game.rgss3a + .rvdata2) bidirectional adapter."""

    name = "rpgmaker_rgss3"
    family = "rpg"
    priority = 15

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        rgss3a = game_dir / "Game.rgss3a"
        loose_sys = game_dir / "Data" / "System.rvdata2"

        if rgss3a.is_file() and is_rgss3a_file(rgss3a):
            entries = list_rgss3a_entries(rgss3a)
            rvdata2_cnt = sum(
                1
                for e in entries
                if e.name.lower().startswith("data/") and e.name.lower().endswith(".rvdata2")
            )
            return DetectionResult(
                adapter_name=self.name,
                engine_family="rpg",
                engine_label="RPG Maker VX Ace (RGSS3 / Game.rgss3a)",
                confidence=0.97,
                encoding="utf-8",
                details={
                    "archive": str(rgss3a),
                    "total_entries": len(entries),
                    "rvdata2_count": rvdata2_cnt,
                },
            )

        if loose_sys.is_file():
            rvdata2_cnt = len(list((game_dir / "Data").glob("*.rvdata2")))
            return DetectionResult(
                adapter_name=self.name,
                engine_family="rpg",
                engine_label="RPG Maker VX Ace (RGSS3 / unpacked Data)",
                confidence=0.95,
                encoding="utf-8",
                details={
                    "data_dir": str(game_dir / "Data"),
                    "rvdata2_count": rvdata2_cnt,
                },
            )

        return None

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        unpacked_data_dir = workspace.unpacked_dir / "Data"
        unpacked_data_dir.mkdir(parents=True, exist_ok=True)

        rgss3a = game_dir / "Game.rgss3a"
        loose_data = game_dir / "Data"

        if loose_data.is_dir() and any(loose_data.glob("*.rvdata2")):
            source_mode = "loose_data"
            for fp in sorted(loose_data.glob("*.rvdata2")):
                shutil.copy2(fp, unpacked_data_dir / fp.name)
        elif rgss3a.is_file() and is_rgss3a_file(rgss3a):
            source_mode = "rgss3a"
            unpack_rgss3a(
                rgss3a,
                workspace.unpacked_dir,
                predicate=lambda e: e.name.lower().startswith("data/")
                and e.name.lower().endswith(".rvdata2"),
            )
        else:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 Game.rgss3a 或 Data/*.rvdata2")

        docs: List[DocumentIR] = []

        # 1. Database channel
        for db_file, fields in DATABASE_SPECS.items():
            fp = unpacked_data_dir / db_file
            if fp.is_file():
                doc = _extract_database_array(db_file, loads(fp.read_bytes()), fields)
                if doc:
                    docs.append(doc)

        sys_fp = unpacked_data_dir / "System.rvdata2"
        if sys_fp.is_file():
            doc = _extract_system_rvdata2("System.rvdata2", loads(sys_fp.read_bytes()))
            if doc:
                docs.append(doc)

        mi_fp = unpacked_data_dir / "MapInfos.rvdata2"
        if mi_fp.is_file():
            doc = _extract_mapinfos_rvdata2("MapInfos.rvdata2", loads(mi_fp.read_bytes()))
            if doc:
                docs.append(doc)

        # 2. Scripts channel (CommonEvents, CommonEvents_Vars, CommonEvents_Scripts, Troops, MapNNN)
        ce_fp = unpacked_data_dir / "CommonEvents.rvdata2"
        if ce_fp.is_file():
            ce_loaded = loads(ce_fp.read_bytes())
            doc = _extract_common_events("CommonEvents.rvdata2", ce_loaded)
            if doc:
                docs.append(doc)
            doc_vars = _extract_common_event_vars("CommonEvents.rvdata2", ce_loaded)
            if doc_vars:
                docs.append(doc_vars)
            doc_scripts = _extract_common_event_scripts("CommonEvents.rvdata2", ce_loaded)
            if doc_scripts:
                docs.append(doc_scripts)

        tr_fp = unpacked_data_dir / "Troops.rvdata2"
        if tr_fp.is_file():
            doc = _extract_troops("Troops.rvdata2", loads(tr_fp.read_bytes()))
            if doc:
                docs.append(doc)

        sc_fp = unpacked_data_dir / "Scripts.rvdata2"
        if sc_fp.is_file():
            doc_sc = _extract_scripts_ui("Scripts.rvdata2", loads(sc_fp.read_bytes()))
            if doc_sc:
                docs.append(doc_sc)

        for map_fp in sorted(unpacked_data_dir.glob("Map[0-9][0-9][0-9].rvdata2")):
            doc = _extract_map(map_fp.name, loads(map_fp.read_bytes()))
            if doc:
                docs.append(doc)

        # 3. Write maps + anchored .txt
        manifest_docs: List[Dict[str, Any]] = []
        total_units = 0
        for doc in docs:
            workspace.save_document_map(doc)
            out_txt = workspace.to_translate_path(doc)
            out_txt.parent.mkdir(parents=True, exist_ok=True)
            out_txt.write_text(format_anchored_text(doc), encoding="utf-8")
            total_units += len(doc.units)
            manifest_docs.append(
                {
                    "doc_id": doc.doc_id,
                    "doc_kind": doc.doc_kind,
                    "rel_txt_path": doc.rel_txt_path,
                    "unit_count": len(doc.units),
                }
            )

        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            engine_family="rpg",
            adapter_name=self.name,
            engine_label="RPG Maker VX Ace (RGSS3)",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "source_mode": source_mode,
                "unpacked_rvdata2_count": len(list(unpacked_data_dir.glob("*.rvdata2"))),
            },
            stats={
                "total_documents": len(docs),
                "database_documents": sum(1 for d in docs if d.doc_kind == "database"),
                "script_documents": sum(1 for d in docs if d.doc_kind == "script"),
                "total_units": total_units,
            },
        )
        workspace.save_manifest(manifest, new_state="extracted")
        return docs

    def inject(
        self,
        workspace: GameWorkspace,
        translated_docs: Dict[str, Dict[str, str]],
        options: Optional[InjectOptions] = None,
    ) -> List[Path]:
        manifest = workspace.assert_adapter_locked(self.name)
        unpacked_data_dir = workspace.unpacked_dir / "Data"
        out_data_dir = workspace.patch_output_dir / "Data"
        out_data_dir.mkdir(parents=True, exist_ok=True)

        partial = bool((options.extra if options and options.extra else {}).get("partial", False))
        docs = workspace.load_all_document_maps()
        by_file: Dict[str, List[Tuple[TextUnit, str]]] = {}

        for doc in docs:
            if doc.doc_id not in translated_docs:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                rv_file = str(unit.meta["rvdata2_file"])
                by_file.setdefault(rv_file, []).append((unit, uid_map[unit.uid]))

        scripts_src = unpacked_data_dir / "Scripts.rvdata2"
        scripts_out = out_data_dir / "Scripts.rvdata2"
        has_scripts = scripts_src.is_file()
        total_files = len(by_file) + (1 if (has_scripts and "Scripts.rvdata2" not in by_file) else 0)
        prog_cb = options.progress_cb if (options is not None and callable(options.progress_cb)) else None

        outputs: List[Path] = []
        updated_units = 0
        for idx, (rv_file, pairs) in enumerate(sorted(by_file.items()), start=1):
            src_fp = unpacked_data_dir / rv_file
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始只读备份：{src_fp}")
            root_obj = loads(src_fp.read_bytes())
            _apply_units_to_rvdata2(root_obj, pairs)
            out_bytes = dumps(root_obj)
            # Immediate self-verification: ensure output deserializes cleanly
            loads(out_bytes)
            out_fp = out_data_dir / rv_file
            out_fp.write_bytes(out_bytes)
            outputs.append(out_fp)
            updated_units += len(pairs)
            if prog_cb is not None:
                try:
                    prog_cb(idx, total_files, rv_file)
                except Exception:
                    pass

        # Auto-inject (or strip) uniform Chinese font patch into Data/Scripts.rvdata2 if present
        if has_scripts:
            extra = options.extra if (options is not None and isinstance(options.extra, dict)) else {}
            saved_font_cfg = manifest.adapter_meta.get("rpg_font") if isinstance(manifest.adapter_meta.get("rpg_font"), dict) else {}
            font_enable = bool(extra.get("rpg_font_enable", saved_font_cfg.get("enabled", True)))
            font_preset = str(extra.get("rpg_font_preset") or saved_font_cfg.get("preset") or "source_han_sans").strip()
            font_custom = str(extra.get("rpg_font_custom") if "rpg_font_custom" in extra else (saved_font_cfg.get("custom") or "")).strip()
            font_chain = resolve_rpg_font_chain(font_preset, font_custom)
            base_scripts = scripts_out.read_bytes() if scripts_out.is_file() else scripts_src.read_bytes()
            patched_scripts = patch_rgss3_scripts_chinese_font(base_scripts, font_names=font_chain, enabled=font_enable)
            scripts_out.write_bytes(patched_scripts)
            if scripts_out not in outputs:
                outputs.append(scripts_out)
            manifest.adapter_meta["rpg_font"] = {
                "enabled": font_enable,
                "preset": font_preset,
                "custom": font_custom,
                "font_chain": font_chain,
            }
            if prog_cb is not None:
                try:
                    prog_cb(total_files, total_files, "Scripts.rvdata2")
                except Exception:
                    pass

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_data_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs


def append_rgss3_extended_docs(workspace: GameWorkspace) -> Dict[str, Any]:
    """
    Non-destructively append extended RGSS3 documents (`db_Notes_Encyclopedia`,
    `script_CommonEvents_Vars`, `script_CommonEvents_Scripts`) to an already-extracted
    workspace WITHOUT modifying any existing document maps, 03_to_translate, or 04_translated files.
    """
    manifest = workspace.assert_adapter_locked("rpgmaker_rgss3")
    unpacked_data_dir = workspace.unpacked_dir / "Data"
    existing_docs = workspace.load_all_document_maps()
    existing_ids = {d.doc_id for d in existing_docs}

    # Check if existing Items/Weapons/Armors already extracted `array_note_tag`
    has_inline_notes = any(
        u.meta.get("op") == "array_note_tag"
        for d in existing_docs
        if d.doc_id in ("db_Items", "db_Weapons", "db_Armors")
        for u in d.units
    )

    new_docs: List[DocumentIR] = []
    if not has_inline_notes and "db_Notes_Encyclopedia" not in existing_ids:
        nd = _extract_notes_encyclopedia_standalone(unpacked_data_dir)
        if nd:
            new_docs.append(nd)

    ce_fp = unpacked_data_dir / "CommonEvents.rvdata2"
    if ce_fp.is_file():
        ce_loaded = loads(ce_fp.read_bytes())
        if "script_CommonEvents_Vars" not in existing_ids:
            dv = _extract_common_event_vars("CommonEvents.rvdata2", ce_loaded)
            if dv:
                new_docs.append(dv)
        if "script_CommonEvents_Scripts" not in existing_ids:
            ds = _extract_common_event_scripts("CommonEvents.rvdata2", ce_loaded)
            if ds:
                new_docs.append(ds)

    sc_fp = unpacked_data_dir / "Scripts.rvdata2"
    if sc_fp.is_file() and "db_Scripts_UI" not in existing_ids:
        dsc = _extract_scripts_ui("Scripts.rvdata2", loads(sc_fp.read_bytes()))
        if dsc:
            new_docs.append(dsc)

    added_summary: List[Dict[str, Any]] = []
    for doc in new_docs:
        workspace.save_document_map(doc)
        out_txt = workspace.to_translate_path(doc)
        out_txt.parent.mkdir(parents=True, exist_ok=True)
        out_txt.write_text(format_anchored_text(doc), encoding="utf-8")
        manifest.documents.append(
            {
                "doc_id": doc.doc_id,
                "doc_kind": doc.doc_kind,
                "rel_txt_path": doc.rel_txt_path,
                "unit_count": len(doc.units),
            }
        )
        added_summary.append({"doc_id": doc.doc_id, "rel_txt_path": doc.rel_txt_path, "units": len(doc.units)})

    if new_docs:
        all_docs_now = existing_docs + new_docs
        manifest.stats["total_documents"] = len(all_docs_now)
        manifest.stats["database_documents"] = sum(1 for d in all_docs_now if d.doc_kind == "database")
        manifest.stats["script_documents"] = sum(1 for d in all_docs_now if d.doc_kind != "database")
        manifest.stats["total_units"] = sum(len(d.units) for d in all_docs_now)
        workspace.save_manifest(manifest, new_state="extracted")

    return {"ok": True, "added": added_summary, "total_added_units": sum(x["units"] for x in added_summary)}
