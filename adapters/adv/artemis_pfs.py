"""Pure-Python bidirectional adapter for Artemis Engine (PF8/PF6 archives + UTF-8 Lua .ast scripts).

Supports modern Artemis Engine visual novels such as Navel's PrincessPrincess and SHUFFLE! episode2,
as well as other Artemis titles using PF8/PF6 .pfs archive chains and UTF-8 Lua .ast scenario scripts:
  - PF8 (SHA-1 XOR) / PF6 / PF2 archive reader and spec-compliant PF8 writer (including Part B
    metadata offset table).
  - Automatic multi-archive VFS merging (<stem>.pfs -> .pfs.000 -> .pfs.001 -> .pfs.010 -> ...).
  - Non-destructive incremental overlay patching: writes only modified .ast scripts (and optional
    font redirect table) into a small <stem>.pfs.099 overlay archive without modifying base packs
    or executables.
  - Lossless span-based .ast parser & patcher for:
      * text={ [N]={ name={...}, ja={...}, select={ ja={...} } } }
      * savetitle & sceneskip titles
      * inline {"ruby",...}/{"/ruby"} cleaning and {"rt2"} line-break round-tripping
      * deduplicated speaker names in database/names.txt (updates ja="..." while preserving internal
        name="..." IDs so voice/portrait/backlog bindings never break)
  - Automatic CJK font redirect in system/table/list_windows.tbl when bundled SourceHanSans fonts
    are present alongside Japanese-subset GenJyuuGothic fonts.
"""

from __future__ import annotations

import hashlib
import os
import re
import struct
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
from ..base import GameAdapter

PFS_MAGICS = (b"pf8", b"pf6", b"pf2")
_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_PFS_OVERLAY_RE = re.compile(r"^(.+\.pfs)\.(\d{3})$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# PF8 / PF6 / PF2 archive primitives
# ---------------------------------------------------------------------------

@dataclass
class PfsEntry:
    name: str
    offset: int
    size: int
    unk: int = 0

    @property
    def norm_key(self) -> str:
        return self.name.replace("\\", "/").lower()


@dataclass
class PfsArchive:
    path: Path
    magic: bytes
    entries: List[PfsEntry]
    sha1_key: bytes


def parse_pfs_file(pfs_path: Path) -> Optional[PfsArchive]:
    """Parse a PF8/PF6/PF2 archive header and file index."""
    try:
        with pfs_path.open("rb") as f:
            magic = f.read(3)
            if magic not in PFS_MAGICS:
                return None
            raw_isize = f.read(4)
            if len(raw_isize) < 4:
                return None
            index_size = struct.unpack("<I", raw_isize)[0]
            index_data = f.read(index_size)
            if len(index_data) < index_size or index_size < 4:
                return None
    except OSError:
        return None

    sha1_key = hashlib.sha1(index_data).digest() if magic == b"pf8" else b""
    pos = 0
    count = struct.unpack_from("<I", index_data, pos)[0]
    pos += 4
    entries: List[PfsEntry] = []
    for _ in range(count):
        if pos + 4 > index_size:
            break
        name_len = struct.unpack_from("<I", index_data, pos)[0]
        pos += 4
        if pos + name_len + 12 > index_size:
            break
        name_bytes = index_data[pos : pos + name_len]
        pos += name_len
        try:
            name = name_bytes.decode("utf-8")
        except UnicodeDecodeError:
            name = name_bytes.decode("cp932", errors="replace")
        unk, offset, size = struct.unpack_from("<III", index_data, pos)
        pos += 12
        entries.append(PfsEntry(name=name, offset=offset, size=size, unk=unk))

    return PfsArchive(path=pfs_path, magic=magic, entries=entries, sha1_key=sha1_key)


def read_pfs_entry(arc: PfsArchive, entry: PfsEntry) -> bytes:
    """Read and decrypt a single file entry from a PfsArchive."""
    with arc.path.open("rb") as f:
        f.seek(entry.offset)
        raw = bytearray(f.read(entry.size))
    if arc.sha1_key:
        klen = len(arc.sha1_key)
        key = arc.sha1_key
        for i in range(len(raw)):
            raw[i] ^= key[i % klen]
    return bytes(raw)


def build_pf8(files: Sequence[Tuple[str, bytes]]) -> bytes:
    """Build a spec-compliant Artemis PF8 archive (with Part B offset table & SHA-1 XOR)."""
    normalized: List[Tuple[bytes, bytes]] = []
    for rel_name, payload in files:
        win_name = rel_name.replace("/", "\\").lstrip("\\")
        normalized.append((win_name.encode("utf-8"), payload))

    count = len(normalized)
    part_a_len = 4 + sum(4 + len(nb) + 12 for nb, _ in normalized)
    part_b_len = 4 + (count + 1) * 8 + 4
    index_size = part_a_len + part_b_len
    data_offset = 7 + index_size

    part_a = bytearray()
    part_a += struct.pack("<I", count)
    meta_offsets: List[int] = []
    cur_data_off = data_offset

    for nb, payload in normalized:
        part_a += struct.pack("<I", len(nb))
        part_a += nb
        meta_offsets.append(len(part_a))
        part_a += struct.pack("<III", 0, cur_data_off, len(payload))
        cur_data_off += len(payload)

    part_b = bytearray()
    part_b += struct.pack("<I", count + 1)
    for m_off in meta_offsets:
        part_b += struct.pack("<II", m_off, 0)
    part_b += struct.pack("<II", 0, 0)
    part_b += struct.pack("<I", part_a_len)

    index_data = bytes(part_a + part_b)
    assert len(index_data) == index_size
    sha1_key = hashlib.sha1(index_data).digest()
    klen = len(sha1_key)

    out = bytearray()
    out += b"pf8"
    out += struct.pack("<I", index_size)
    out += index_data
    for _, payload in normalized:
        enc = bytearray(payload)
        for i in range(len(enc)):
            enc[i] ^= sha1_key[i % klen]
        out += enc
    return bytes(out)


def discover_pfs_chain(game_dir: Path) -> Optional[Tuple[str, List[PfsArchive], str]]:
    """Discover base .pfs + numbered .pfs.NNN overlays in engine load order.

    Returns (base_pfs_name, archives_in_order, suggested_patch_archive_name) or None.
    """
    if not game_dir.is_dir():
        return None

    base_candidates: List[Path] = []
    overlay_map: Dict[str, List[Tuple[int, Path]]] = {}

    for p in sorted(game_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file():
            continue
        low = p.name.lower()
        if low.endswith(".pfs"):
            base_candidates.append(p)
        else:
            m = _PFS_OVERLAY_RE.match(p.name)
            if m:
                base_key = m.group(1).lower()
                num = int(m.group(2))
                overlay_map.setdefault(base_key, []).append((num, p))

    # Prefer a base .pfs that parses validly and contains .ast or system/ files
    best_chain: Optional[Tuple[str, List[PfsArchive], int]] = None
    for base_p in base_candidates:
        base_arc = parse_pfs_file(base_p)
        if base_arc is None:
            continue
        chain: List[PfsArchive] = [base_arc]
        max_num = -1
        for num, ov_p in sorted(overlay_map.get(base_p.name.lower(), []), key=lambda x: x[0]):
            ov_arc = parse_pfs_file(ov_p)
            if ov_arc is not None:
                chain.append(ov_arc)
                max_num = max(max_num, num)
        has_ast = any(e.norm_key.endswith(".ast") for a in chain for e in a.entries)
        if has_ast:
            best_chain = (base_p.name, chain, max_num)
            break
        if best_chain is None:
            best_chain = (base_p.name, chain, max_num)

    if best_chain is None:
        return None

    base_name, chain, max_num = best_chain
    patch_num = 99 if max_num < 99 else min(999, max_num + 1)
    patch_name = f"{base_name}.{patch_num:03d}"
    return base_name, chain, patch_name


def load_merged_vfs(chain: Sequence[PfsArchive]) -> "OrderedDict[str, Tuple[PfsArchive, PfsEntry]]":
    """Merge a sequence of PfsArchives in ascending priority order."""
    vfs: "OrderedDict[str, Tuple[PfsArchive, PfsEntry]]" = OrderedDict()
    for arc in chain:
        for entry in arc.entries:
            vfs[entry.norm_key] = (arc, entry)
    return vfs


# ---------------------------------------------------------------------------
# Lua string / table scanner for Artemis .ast scripts
# ---------------------------------------------------------------------------

def _scan_lua_string(src: str, start: int) -> Tuple[str, int]:
    """Parse a Lua double-quoted or single-quoted string starting at src[start]."""
    quote = src[start]
    i = start + 1
    n = len(src)
    chars: List[str] = []
    while i < n:
        ch = src[i]
        if ch == "\\":
            if i + 1 >= n:
                break
            nxt = src[i + 1]
            if nxt == "n":
                chars.append("\n")
            elif nxt == "r":
                chars.append("\r")
            elif nxt == "t":
                chars.append("\t")
            elif nxt in ("\\", '"', "'"):
                chars.append(nxt)
            else:
                chars.append("\\")
                chars.append(nxt)
            i += 2
            continue
        if ch == quote:
            return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    return "".join(chars), i


def _escape_lua_string(text: str) -> str:
    """Escape a Python string into a double-quoted Lua string literal."""
    s = text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "")
    s = s.replace("\n", "\\n")
    return f'"{s}"'


def _find_matching_brace(src: str, open_pos: int) -> int:
    """Return index of matching '}' for '{' at open_pos, skipping strings and comments."""
    n = len(src)
    depth = 0
    i = open_pos
    while i < n:
        ch = src[i]
        if ch in ('"', "'"):
            _, i = _scan_lua_string(src, i)
            continue
        if ch == "-" and i + 1 < n and src[i + 1] == "-":
            nl = src.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _parse_kv_strings(table_body: str, base_offset: int) -> Dict[str, Tuple[str, int, int]]:
    """Extract top-level key="value" pairs inside a flat Lua table body.

    Returns {key: (decoded_value, abs_str_start, abs_str_end)}.
    """
    out: Dict[str, Tuple[str, int, int]] = {}
    i = 0
    n = len(table_body)
    while i < n:
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*", table_body[i:])
        if m:
            key = m.group(1)
            val_pos = i + m.end()
            if val_pos < n and table_body[val_pos] in ('"', "'"):
                val, end_pos = _scan_lua_string(table_body, val_pos)
                out[key] = (val, base_offset + val_pos, base_offset + end_pos)
                i = end_pos
                continue
        if table_body[i] in ('"', "'"):
            _, i = _scan_lua_string(table_body, i)
            continue
        if table_body[i] == "{":
            close_i = _find_matching_brace(table_body, i)
            i = (close_i + 1) if close_i >= 0 else n
            continue
        i += 1
    return out


def _parse_ja_paragraph(src: str, inner_open: int, inner_close: int, clean_ruby: bool = True) -> str:
    """Parse one inner `{ "text", {"ruby",...}, "base", {"/ruby"}, {"rt2"}, ... }` block."""
    parts: List[str] = []
    i = inner_open + 1
    while i < inner_close:
        ch = src[i]
        if ch in " \t\r\n,":
            i += 1
            continue
        if ch in ('"', "'"):
            val, end_i = _scan_lua_string(src, i)
            parts.append(val)
            i = end_i
            continue
        if ch == "{":
            close_i = _find_matching_brace(src, i)
            if close_i < 0 or close_i > inner_close:
                break
            tag_raw = src[i : close_i + 1]
            m_tag = re.match(r'^\{\s*"([^"]+)"', tag_raw)
            tag_name = m_tag.group(1) if m_tag else ""
            if tag_name == "rt2":
                parts.append("\n")
            elif tag_name in ("ruby", "/ruby"):
                if not clean_ruby:
                    parts.append(f"<<AST:{tag_raw}>>")
            else:
                parts.append(f"<<AST:{tag_raw}>>")
            i = close_i + 1
            continue
        i += 1
    return "".join(parts)


def _format_ja_paragraph(translated: str, newline: str) -> str:
    """Format a translated dialogue string back into an Artemis inner `{ ... }` table."""
    lines = translated.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    items: List[str] = []
    tag_re = re.compile(r"<<AST:(\{.*?\})>>")

    for line_idx, line in enumerate(lines):
        if line_idx > 0:
            items.append('{"rt2"},')
        pos = 0
        for m in tag_re.finditer(line):
            seg = line[pos : m.start()]
            if seg:
                items.append(_escape_lua_string(seg) + ",")
            items.append(m.group(1) + ",")
            pos = m.end()
        tail = line[pos:]
        if tail or (pos == 0 and len(lines) == 1):
            items.append(_escape_lua_string(tail) + ",")

    body = newline.join(items)
    return "{" + newline + body + newline + "}"


def extract_ast_items(src: str, clean_ruby: bool = True) -> List[Dict[str, Any]]:
    """Extract all translatable items and speaker name spans from an Artemis .ast file."""
    items: List[Dict[str, Any]] = []
    text_match = re.search(r"(?:^|\n)text\s*=\s*\{", src)
    text_sec_start = text_match.start() if text_match else len(src)

    # 1. Extract savetitle and sceneskip text1 from ast={...} header section
    ast_head = src[:text_sec_start]
    for m in re.finditer(r'\{"savetitle"\s*,', ast_head):
        brace_close = _find_matching_brace(ast_head, m.start())
        if brace_close < 0:
            continue
        kvs = _parse_kv_strings(ast_head[m.end() : brace_close], m.end())
        if "text" in kvs:
            val, s0, s1 = kvs["text"]
            if val.strip() and _JP_CHAR_RE.search(val):
                items.append(
                    {
                        "kind": "savetitle",
                        "block_id": 0,
                        "text": val,
                        "speaker": None,
                        "span": [s0, s1],
                    }
                )

    for m in re.finditer(r'\{"select"\s*,', ast_head):
        brace_close = _find_matching_brace(ast_head, m.start())
        if brace_close < 0:
            continue
        kvs = _parse_kv_strings(ast_head[m.end() : brace_close], m.end())
        if kvs.get("mode", ("", 0, 0))[0] == "sceneskip" and "text1" in kvs:
            val, s0, s1 = kvs["text1"]
            if val.strip() and _JP_CHAR_RE.search(val):
                items.append(
                    {
                        "kind": "sceneskip",
                        "block_id": 0,
                        "text": val,
                        "speaker": None,
                        "span": [s0, s1],
                    }
                )

    if not text_match:
        return items

    # 2. Walk text={ [N]={ ... }, ... }
    text_open = src.find("{", text_match.start())
    text_close = _find_matching_brace(src, text_open)
    if text_close < 0:
        return items

    i = text_open + 1
    block_hdr_re = re.compile(r"\[(\d+)\]\s*=\s*\{")
    while i < text_close:
        m_blk = block_hdr_re.search(src, i, text_close)
        if not m_blk:
            break
        block_id = int(m_blk.group(1))
        blk_open = m_blk.end() - 1
        blk_close = _find_matching_brace(src, blk_open)
        if blk_close < 0 or blk_close > text_close:
            break

        # Scan top-level keys inside [N]={ ... }
        speaker: Optional[str] = None
        name_span_info: Optional[Dict[str, Any]] = None

        j = blk_open + 1
        while j < blk_close:
            ch = src[j]
            if ch in " \t\r\n,":
                j += 1
                continue
            if ch == "-" and j + 1 < blk_close and src[j + 1] == "-":
                nl = src.find("\n", j + 2, blk_close)
                j = blk_close if nl < 0 else nl + 1
                continue
            m_key = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{", src[j:blk_close])
            if not m_key:
                j += 1
                continue
            key_name = m_key.group(1)
            sub_open = j + m_key.end() - 1
            sub_close = _find_matching_brace(src, sub_open)
            if sub_close < 0 or sub_close > blk_close:
                break

            if key_name == "name":
                kvs = _parse_kv_strings(src[sub_open + 1 : sub_close], sub_open + 1)
                if "ja" in kvs:
                    speaker = kvs["ja"][0]
                    name_span_info = {
                        "mode": "replace_ja",
                        "orig_speaker": speaker,
                        "span": [kvs["ja"][1], kvs["ja"][2]],
                    }
                elif "name" in kvs:
                    speaker = kvs["name"][0]
                    name_span_info = {
                        "mode": "append_ja",
                        "orig_speaker": speaker,
                        "span": [sub_close, sub_close],
                    }

            elif key_name == "ja":
                # Inside ja={ { ... }, ... }
                k = sub_open + 1
                para_idx = 0
                while k < sub_close:
                    if src[k] == "{":
                        p_close = _find_matching_brace(src, k)
                        if p_close < 0 or p_close > sub_close:
                            break
                        para_text = _parse_ja_paragraph(src, k, p_close, clean_ruby=clean_ruby)
                        if para_text.strip():
                            items.append(
                                {
                                    "kind": "dialogue",
                                    "block_id": block_id,
                                    "para_idx": para_idx,
                                    "text": para_text,
                                    "speaker": speaker,
                                    "span": [k, p_close + 1],
                                    "name_span": name_span_info if para_idx == 0 else None,
                                }
                            )
                            para_idx += 1
                        k = p_close + 1
                    else:
                        k += 1

            elif key_name == "select":
                # Inside select={ ja={ "choice1", "choice2" } }
                m_sel_ja = re.search(r"\bja\s*=\s*\{", src[sub_open + 1 : sub_close])
                if m_sel_ja:
                    sj_open = sub_open + 1 + m_sel_ja.end() - 1
                    sj_close = _find_matching_brace(src, sj_open)
                    if sj_close > sj_open:
                        k = sj_open + 1
                        c_idx = 0
                        while k < sj_close:
                            if src[k] in ('"', "'"):
                                c_val, c_end = _scan_lua_string(src, k)
                                if c_val.strip():
                                    items.append(
                                        {
                                            "kind": "choice",
                                            "block_id": block_id,
                                            "choice_idx": c_idx,
                                            "text": c_val,
                                            "speaker": None,
                                            "span": [k, c_end],
                                        }
                                    )
                                    c_idx += 1
                                k = c_end
                            else:
                                k += 1

            j = sub_close + 1

        i = blk_close + 1

    return items


def apply_ast_edits(src: str, edits: Sequence[Tuple[int, int, str]]) -> str:
    """Apply non-overlapping character span edits in reverse offset order."""
    if not edits:
        return src
    ordered = sorted(edits, key=lambda e: (e[0], e[1]), reverse=True)
    out = src
    last_start = len(src) + 1
    for s0, s1, repl in ordered:
        if s1 > last_start:
            continue
        out = out[:s0] + repl + out[s1:]
        last_start = s0
    return out


# ---------------------------------------------------------------------------
# Font redirect helper & chapter/route grouping
# ---------------------------------------------------------------------------

def patch_artemis_font_table(tbl_text: str, vfs_keys: Sequence[str]) -> Optional[str]:
    """Redirect GenJyuuGothic JP-subset fonts to bundled SourceHanSans CJK fonts if present."""
    key_set = {k.replace("\\", "/").lower() for k in vfs_keys}
    med_font = "font/SourceHanSans-Medium.otf" if "font/sourcehansans-medium.otf" in key_set else None
    bold_font = "font/SourceHanSans-Bold.otf" if "font/sourcehansans-bold.otf" in key_set else None
    if not med_font and not bold_font:
        return None

    updated = tbl_text
    if med_font:
        updated = re.sub(
            r'(font01\s*=\s*")font/GenJyuuGothic[^"]*(")',
            rf"\g<1>{med_font}\g<2>",
            updated,
        )
    if bold_font or med_font:
        target_bold = bold_font or med_font
        updated = re.sub(
            r'(font03\s*=\s*")font/GenJyuuGothic[^"]*(")',
            rf"\g<1>{target_bold}\g<2>",
            updated,
        )
    return updated if updated != tbl_text else None


ARTEMIS_FONT_PRESET_FILES: Dict[str, List[str]] = {
    "source_han_sans": [
        "NotoSansSC-VF.ttf",
        "NotoSansSC-Regular.otf",
        "NotoSansSC-Medium.otf",
        "NotoSansCJKsc-Regular.otf",
        "SourceHanSansSC-Regular.otf",
        "SourceHanSansCN-Regular.otf",
        "SourceHanSansSC-Medium.otf",
        "SourceHanSansCN-Medium.otf",
        "msyh.ttc",
        "simhei.ttf",
    ],
    "source_han_serif": [
        "NotoSerifSC-VF.ttf",
        "NotoSerifSC-Regular.otf",
        "NotoSerifSC-Medium.otf",
        "NotoSerifCJKsc-Regular.otf",
        "SourceHanSerifSC-Regular.otf",
        "SourceHanSerifCN-Regular.otf",
        "SourceHanSerifSC-Medium.otf",
        "SourceHanSerifCN-Medium.otf",
        "simsun.ttc",
        "NotoSansSC-VF.ttf",
    ],
    "ms_yahei": [
        "msyh.ttc",
        "msyh.ttf",
        "NotoSansSC-VF.ttf",
        "simhei.ttf",
    ],
    "simhei": [
        "simhei.ttf",
        "HYZhongHeiTi-197.ttf",
        "NotoSansSC-VF.ttf",
        "msyh.ttc",
    ],
    "kaiti": [
        "simkai.ttf",
        "STKAITI.TTF",
        "NotoSerifSC-VF.ttf",
        "simsun.ttc",
    ],
}


def _default_system_font_dirs() -> List[Path]:
    dirs: List[Path] = []
    win_dir = os.environ.get("WINDIR") or r"C:\Windows"
    p_win = Path(win_dir) / "Fonts"
    if p_win.is_dir():
        dirs.append(p_win)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        p_user = Path(local_app) / "Microsoft" / "Windows" / "Fonts"
        if p_user.is_dir():
            dirs.append(p_user)
    return dirs


def resolve_artemis_font_file(
    font_preset: Optional[str] = None,
    custom_font: Optional[str] = None,
    search_dirs: Optional[Sequence[Path]] = None,
) -> Optional[Path]:
    """Locate a concrete .ttf/.otf/.ttc font file on the host for packing into an Artemis .pfs overlay."""
    dirs = [Path(d) for d in search_dirs] if search_dirs is not None else _default_system_font_dirs()
    preset_key = str(font_preset or "source_han_sans").strip()
    custom = str(custom_font or "").strip()

    # 1. Custom font path or name
    if preset_key == "custom" and custom:
        cp = Path(custom)
        if cp.is_file() and cp.suffix.lower() in {".ttf", ".otf", ".ttc"}:
            return cp
        # Match Windows registry font display name if available
        if os.name == "nt":
            try:
                import winreg

                low_custom = custom.lower()
                for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    try:
                        with winreg.OpenKey(
                            root_key, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
                        ) as rk:
                            idx = 0
                            while True:
                                try:
                                    vname, vdata, _ = winreg.EnumValue(rk, idx)
                                except OSError:
                                    break
                                idx += 1
                                if low_custom in str(vname).lower():
                                    cand = Path(str(vdata))
                                    if not cand.is_absolute():
                                        for d in dirs:
                                            if (d / cand.name).is_file():
                                                return d / cand.name
                                    elif cand.is_file():
                                        return cand
                    except OSError:
                        continue
            except Exception:
                pass
        # Case-insensitive filename/stem match across font dirs
        low_custom = custom.lower().replace(" ", "")
        for d in dirs:
            if not d.is_dir():
                continue
            for fp in d.iterdir():
                if fp.is_file() and fp.suffix.lower() in {".ttf", ".otf", ".ttc"}:
                    if low_custom in fp.name.lower().replace(" ", "") or low_custom in fp.stem.lower().replace(" ", ""):
                        return fp

    # 2. Preset candidate list
    candidates = list(ARTEMIS_FONT_PRESET_FILES.get(preset_key) or ARTEMIS_FONT_PRESET_FILES["source_han_sans"])
    for d in dirs:
        if not d.is_dir():
            continue
        by_lower = {fp.name.lower(): fp for fp in d.iterdir() if fp.is_file()}
        for name in candidates:
            hit = by_lower.get(name.lower())
            if hit is not None:
                return hit
    return None


def patch_artemis_font_table_to_path(tbl_text: str, vfs_font_path: str) -> Optional[str]:
    """Redirect all fontNN="..." slots in Artemis list_windows.tbl to a unified CJK font path."""
    norm_font = vfs_font_path.replace("\\", "/")
    updated = re.sub(
        r'(font\d+\s*=\s*")[^"]*(")',
        rf"\g<1>{norm_font}\g<2>",
        tbl_text,
    )
    return updated if updated != tbl_text else None


def patch_artemis_font_table_dual(
    tbl_text: str,
    ui_font_path: Optional[str],
    body_font_path: Optional[str],
) -> Optional[str]:
    """Redirect UI slots (font01/font02) and Body/Dialogue slots (font03/font04+) independently.

    Passing ``None`` for either side leaves that side's original font slots untouched.
    """
    ui_norm = ui_font_path.replace("\\", "/") if ui_font_path else None
    body_norm = body_font_path.replace("\\", "/") if body_font_path else None
    if not ui_norm and not body_norm:
        return None

    def _repl(m: re.Match[str]) -> str:
        slot_num = int(m.group(2))
        target = ui_norm if slot_num in (1, 2) else body_norm
        if not target:
            return m.group(0)
        return f'{m.group(1)}{target}{m.group(3)}'

    updated = re.sub(
        r'(font(\d+)\s*=\s*")[^"]*(")',
        _repl,
        tbl_text,
    )
    return updated if updated != tbl_text else None


def _artemis_font_patch_name(manifest: ProjectManifest) -> str:
    base_pfs = str(manifest.adapter_meta.get("base_pfs") or "").strip()
    if not base_pfs:
        patch_name = str(manifest.adapter_meta.get("patch_archive") or "root.pfs.099").strip()
        base_pfs = re.sub(r"\.\d{3}$", "", patch_name)
    return f"{base_pfs}.098"


def patch_artemis_workspace_font(
    workspace: GameWorkspace,
    *,
    enabled: bool = True,
    font_preset: Optional[str] = None,
    custom_font: Optional[str] = None,
    body_font_preset: Optional[str] = None,
    body_custom_font: Optional[str] = None,
    font_search_dirs: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """Build or remove a standalone Artemis .pfs.098 font overlay archive (UI font01/02 + Body font03/04).

    Setting ``font_preset="none"`` or ``body_font_preset="none"`` skips that slot so only the other slot
    is replaced; setting both to ``"none"`` behaves identically to ``enabled=False``.
    """
    manifest = workspace.load_manifest()
    font_pfs_name = _artemis_font_patch_name(manifest)
    out_pfs = workspace.patch_output_dir / font_pfs_name

    ui_preset_norm = (font_preset or "").strip().lower()
    eff_body_preset = body_font_preset if body_font_preset is not None else font_preset
    eff_body_custom = body_custom_font if body_font_preset is not None else custom_font
    body_preset_norm = (eff_body_preset or "").strip().lower()
    want_ui = ui_preset_norm != "none"
    want_body = body_preset_norm != "none"

    if not enabled or (not want_ui and not want_body):
        removed = False
        if out_pfs.is_file():
            out_pfs.unlink()
            removed = True
        return {
            "ok": True,
            "enabled": False,
            "removed": removed,
            "output_path": str(out_pfs),
            "output_files": [],
        }

    font_tbl_fp = workspace.unpacked_dir / "system" / "table" / "list_windows.tbl"
    if not font_tbl_fp.is_file():
        return {
            "ok": False,
            "error": "未找到解包后的 system/table/list_windows.tbl，请先执行提取。",
            "output_path": str(out_pfs),
            "output_files": [],
        }

    orig_tbl = font_tbl_fp.read_bytes().decode("utf-8", errors="replace")
    ui_fp = (
        resolve_artemis_font_file(
            font_preset=font_preset,
            custom_font=custom_font,
            search_dirs=font_search_dirs,
        )
        if want_ui
        else None
    )
    body_fp = (
        resolve_artemis_font_file(
            font_preset=eff_body_preset,
            custom_font=eff_body_custom,
            search_dirs=font_search_dirs,
        )
        if want_body
        else None
    )
    if want_ui and want_body:
        if ui_fp is None and body_fp is not None:
            ui_fp = body_fp
        elif body_fp is None and ui_fp is not None:
            body_fp = ui_fp

    pack_entries: List[Tuple[str, bytes]] = []
    used_font_source = ""
    if want_ui and want_body and ui_fp is not None and ui_fp.is_file() and body_fp is not None and body_fp.is_file():
        same_file = ui_fp.resolve() == body_fp.resolve()
        if same_file:
            ext = ui_fp.suffix.lower() or ".ttf"
            vfs_font = f"font/gameloc_cn{ext}"
            new_tbl = patch_artemis_font_table_to_path(orig_tbl, vfs_font) or orig_tbl
            pack_entries.append((f"font\\gameloc_cn{ext}", ui_fp.read_bytes()))
            pack_entries.append(("system\\table\\list_windows.tbl", new_tbl.encode("utf-8")))
            used_font_source = ui_fp.name
        else:
            ui_ext = ui_fp.suffix.lower() or ".ttf"
            body_ext = body_fp.suffix.lower() or ".ttf"
            vfs_ui = f"font/gameloc_ui{ui_ext}"
            vfs_body = f"font/gameloc_body{body_ext}"
            new_tbl = patch_artemis_font_table_dual(orig_tbl, vfs_ui, vfs_body) or orig_tbl
            pack_entries.append((f"font\\gameloc_ui{ui_ext}", ui_fp.read_bytes()))
            pack_entries.append((f"font\\gameloc_body{body_ext}", body_fp.read_bytes()))
            pack_entries.append(("system\\table\\list_windows.tbl", new_tbl.encode("utf-8")))
            used_font_source = f"UI:{ui_fp.name} / 正文:{body_fp.name}"
    elif want_ui and not want_body and ui_fp is not None and ui_fp.is_file():
        ui_ext = ui_fp.suffix.lower() or ".ttf"
        vfs_ui = f"font/gameloc_ui{ui_ext}"
        new_tbl = patch_artemis_font_table_dual(orig_tbl, vfs_ui, None) or orig_tbl
        pack_entries.append((f"font\\gameloc_ui{ui_ext}", ui_fp.read_bytes()))
        pack_entries.append(("system\\table\\list_windows.tbl", new_tbl.encode("utf-8")))
        used_font_source = f"仅UI:{ui_fp.name}"
    elif want_body and not want_ui and body_fp is not None and body_fp.is_file():
        body_ext = body_fp.suffix.lower() or ".ttf"
        vfs_body = f"font/gameloc_body{body_ext}"
        new_tbl = patch_artemis_font_table_dual(orig_tbl, None, vfs_body) or orig_tbl
        pack_entries.append((f"font\\gameloc_body{body_ext}", body_fp.read_bytes()))
        pack_entries.append(("system\\table\\list_windows.tbl", new_tbl.encode("utf-8")))
        used_font_source = f"仅正文:{body_fp.name}"
    else:
        vfs_font_keys = list(manifest.adapter_meta.get("vfs_font_keys") or [])
        fallback_tbl = None
        if want_ui and want_body:
            fallback_tbl = patch_artemis_font_table(orig_tbl, vfs_font_keys)
        else:
            builtin_cjk = next(
                (k for k in vfs_font_keys if "sourcehansans" in k.lower() or "notosans" in k.lower()),
                None,
            )
            if builtin_cjk:
                fallback_tbl = patch_artemis_font_table_dual(
                    orig_tbl,
                    builtin_cjk if want_ui else None,
                    builtin_cjk if want_body else None,
                )
        if fallback_tbl is None:
            return {
                "ok": False,
                "error": "未在系统字体目录找到匹配的中文字体文件，且游戏包内无可用 CJK 备用字体。",
                "output_path": str(out_pfs),
                "output_files": [],
            }
        pack_entries.append(("system\\table\\list_windows.tbl", fallback_tbl.encode("utf-8")))
        used_font_source = "SourceHanSans (built-in)"

    workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
    out_pfs.write_bytes(build_pf8(pack_entries))
    rel_out = out_pfs.relative_to(workspace.patch_output_dir).as_posix()
    return {
        "ok": True,
        "enabled": True,
        "font_file": used_font_source,
        "output_path": str(out_pfs),
        "output_files": [rel_out],
    }


def _ast_group_key(ast_rel_path: str) -> str:
    """Group .ast scripts into clean route/chapter documents."""
    stem = Path(ast_rel_path.replace("\\", "/")).stem.lower()
    if stem in ("brandlogo", "gamestart", "pack", "title", "staff", "ending"):
        return "system_misc"

    # SHUFFLE_episode2 pattern: s2_0611_a1_ro -> s2_06, s2_koh_0815_b1 -> s2_koh
    m_s2_num = re.match(r"^(s\d+)_(\d{2})\d{2}_", stem)
    if m_s2_num:
        return f"{m_s2_num.group(1)}_month{m_s2_num.group(2)}"
    m_s2_route = re.match(r"^(s\d+)_([a-z]+)_", stem)
    if m_s2_route:
        return f"{m_s2_route.group(1)}_{m_s2_route.group(2)}"

    # PrincessPrincess pattern: 00_spof_1008_b1 -> 00_spof, 10_sekai_0rin_0001 -> 10_sekai_0rin
    m_pp_sub = re.match(r"^(\d{2}_[a-z]+_\d[a-z]+)_", stem)
    if m_pp_sub:
        return m_pp_sub.group(1)
    m_pp = re.match(r"^(\d{2}_[a-z]+)_", stem)
    if m_pp:
        return m_pp.group(1)

    # Generic fallback: first 1-2 underscore tokens
    parts = [p for p in stem.split("_") if p]
    if len(parts) >= 2 and not parts[1].isdigit():
        return f"{parts[0]}_{parts[1]}"
    if parts:
        return parts[0]
    return "misc"


# ---------------------------------------------------------------------------
# GameAdapter implementation
# ---------------------------------------------------------------------------

class ArtemisPfsAdapter(GameAdapter):
    """Pure-Python bidirectional adapter for Artemis Engine PF8/PF6 + .ast games."""

    name = "artemis_pfs"
    family = "adv"
    priority = 20

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        found = discover_pfs_chain(game_dir)
        if not found:
            return None
        base_name, chain, patch_name = found
        vfs = load_merged_vfs(chain)
        ast_count = sum(1 for k in vfs if k.endswith(".ast"))
        has_iarsys = (game_dir / "iarsys.dll").is_file()
        if ast_count == 0 and not has_iarsys:
            return None

        conf = 0.98 if (ast_count > 0 and has_iarsys) else (0.95 if ast_count > 0 else 0.88)
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=f"Artemis Engine ({base_name}, {len(chain)} .pfs, {ast_count} .ast)",
            confidence=conf,
            encoding="utf-8",
            details={
                "base_pfs": base_name,
                "pfs_files": [a.path.name for a in chain],
                "patch_archive": patch_name,
                "ast_count": ast_count,
                "has_iarsys": has_iarsys,
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        opts = options or ExtractOptions()
        workspace.ensure_layout()
        found = discover_pfs_chain(game_dir)
        if not found:
            raise FileNotFoundError(f"未在 {game_dir} 检测到有效的 Artemis .pfs 封包")

        base_name, chain, patch_name = found
        vfs = load_merged_vfs(chain)
        unpacked_dir = workspace.unpacked_dir
        unpacked_dir.mkdir(parents=True, exist_ok=True)

        # Save font table (if present) for CJK font redirect during inject
        font_tbl_key = "system/table/list_windows.tbl"
        has_font_tbl = False
        if font_tbl_key in vfs:
            f_arc, f_ent = vfs[font_tbl_key]
            f_raw = read_pfs_entry(f_arc, f_ent)
            f_dst = unpacked_dir / Path(f_ent.name.replace("\\", "/"))
            f_dst.parent.mkdir(parents=True, exist_ok=True)
            f_dst.write_bytes(f_raw)
            has_font_tbl = True

        ast_entries = sorted(
            [(k, v) for k, v in vfs.items() if k.endswith(".ast")],
            key=lambda kv: kv[0],
        )

        unique_speakers: "OrderedDict[str, int]" = OrderedDict()
        grouped_units: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

        for norm_key, (arc, entry) in ast_entries:
            raw_bytes = read_pfs_entry(arc, entry)
            try:
                src_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                src_text = raw_bytes.decode("utf-8", errors="replace")

            # Cache clean original .ast in 01_unpacked/ so inject never depends on live game_dir
            rel_posix = entry.name.replace("\\", "/")
            unpacked_ast = unpacked_dir / Path(rel_posix)
            unpacked_ast.parent.mkdir(parents=True, exist_ok=True)
            unpacked_ast.write_bytes(raw_bytes)

            items = extract_ast_items(src_text, clean_ruby=bool(opts.clean_ruby))
            if not items:
                continue

            gkey = _ast_group_key(rel_posix)
            if gkey not in grouped_units:
                grouped_units[gkey] = {"units": [], "markers": [], "seq": 0}
            bucket = grouped_units[gkey]
            file_first = True

            for item in items:
                spk = item.get("speaker")
                if spk:
                    unique_speakers[spk] = unique_speakers.get(spk, 0) + 1

                bucket["seq"] += 1
                uid = f"{bucket['seq']:04d}"
                if file_first:
                    bucket["markers"].append(
                        MarkerEntry(before_uid=uid, text=f"---------- 【{rel_posix}】 ----------")
                    )
                    file_first = False

                text = str(item["text"])
                kind = str(item["kind"])
                field_name = (
                    "dialogue"
                    if kind == "dialogue"
                    else ("choice" if kind == "choice" else "title")
                )
                ctx = f"{rel_posix}#{kind}:B{item['block_id']}"
                unit_meta: Dict[str, Any] = {
                    "ast_path": entry.name,
                    "rel_posix": rel_posix,
                    "kind": kind,
                    "block_id": int(item["block_id"]),
                    "span": item["span"],
                }
                if item.get("name_span"):
                    unit_meta["name_span"] = item["name_span"]

                bucket["units"].append(
                    TextUnit(
                        uid=uid,
                        source=text,
                        speaker=spk,
                        field_name=field_name,
                        context=ctx,
                        tokens=extract_critical_tokens(text, profile="adv"),
                        meta=unit_meta,
                    )
                )

        docs: List[DocumentIR] = []

        # 1. Deduplicated speaker names database
        if unique_speakers:
            name_units: List[TextUnit] = []
            for idx, (spk, count) in enumerate(unique_speakers.items(), start=1):
                name_units.append(
                    TextUnit(
                        uid=f"{idx:04d}",
                        source=spk,
                        field_name="speaker_name",
                        context=f"occurs={count}",
                        tokens=[],
                        meta={"op": "speaker_name", "orig_speaker": spk},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_names",
                    doc_kind="database",
                    rel_txt_path="database/names.txt",
                    source_file=base_name,
                    token_profile="adv",
                    encoding="utf-8",
                    units=name_units,
                    meta={"kind": "speaker_names"},
                )
            )

        # 2. Route/chapter grouped script documents
        for gkey, bucket in grouped_units.items():
            if not bucket["units"]:
                continue
            docs.append(
                DocumentIR(
                    doc_id=f"script_{gkey}",
                    doc_kind="script",
                    rel_txt_path=f"scripts/{gkey}.txt",
                    source_file=base_name,
                    token_profile="adv",
                    encoding="utf-8",
                    units=bucket["units"],
                    markers=bucket["markers"],
                    meta={"group": gkey},
                )
            )

        # Write anchor-formatted .txt files, IR maps, and ProjectManifest
        manifest_docs: List[Dict[str, Any]] = []
        total_units = 0
        for doc in docs:
            workspace.save_document_map(doc)
            txt_path = workspace.to_translate_dir / Path(doc.rel_txt_path)
            txt_path.parent.mkdir(parents=True, exist_ok=True)
            txt_path.write_text(format_anchored_text(doc), encoding="utf-8")
            total_units += len(doc.units)
            manifest_docs.append(
                {
                    "doc_id": doc.doc_id,
                    "doc_kind": doc.doc_kind,
                    "rel_txt_path": doc.rel_txt_path,
                    "source_file": doc.source_file,
                    "unit_count": len(doc.units),
                }
            )

        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            adapter_name=self.name,
            engine_label=f"Artemis Engine ({base_name}, {len(chain)} .pfs)",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "base_pfs": base_name,
                "patch_archive": patch_name,
                "pfs_files": [a.path.name for a in chain],
                "has_font_tbl": has_font_tbl,
                "vfs_font_keys": [k for k in vfs if k.startswith("font/")],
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
        extra = (options.extra if options and options.extra else {})
        partial = bool(extra.get("partial", False))
        allow_empty = bool(extra.get("allow_empty", False))

        patch_name = str(
            (options.output_filename if options and options.output_filename else "")
            or manifest.adapter_meta.get("patch_archive")
            or ""
        ).strip()
        if not patch_name:
            base_pfs = str(manifest.adapter_meta.get("base_pfs") or "root.pfs")
            patch_name = f"{base_pfs}.099"

        docs = workspace.load_all_document_maps()
        speaker_map: Dict[str, str] = {}
        edits_by_ast: Dict[str, List[Tuple[int, int, str]]] = {}
        ast_win_name: Dict[str, str] = {}

        # Pass 1: collect speaker name translations (db_names)
        for doc in docs:
            if doc.doc_id != "db_names":
                continue
            if doc.doc_id not in translated_docs:
                if partial or allow_empty:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for u in doc.units:
                if u.uid not in uid_map:
                    if partial or allow_empty:
                        continue
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                tr = uid_map[u.uid]
                if tr.strip() and tr.strip() != u.source.strip():
                    orig_spk = str(u.meta.get("orig_speaker") or u.source)
                    speaker_map[orig_spk] = tr.strip()

        # Pass 2: collect per-ast edits from translated script docs + speaker name updates
        for doc in docs:
            if doc.doc_kind == "database":
                continue
            if doc.doc_id in translated_docs:
                uid_map = translated_docs[doc.doc_id]
            elif partial or allow_empty:
                uid_map = {}
            else:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")

            for u in doc.units:
                rel_posix = str(u.meta.get("rel_posix") or "")
                win_name = str(u.meta.get("ast_path") or rel_posix.replace("/", "\\"))
                if not rel_posix:
                    continue
                ast_win_name[rel_posix] = win_name

                # Speaker name translation (applied even if dialogue itself is untranslated in preview mode)
                name_span = u.meta.get("name_span")
                if isinstance(name_span, dict):
                    orig_spk = str(name_span.get("orig_speaker") or "")
                    tr_spk = speaker_map.get(orig_spk)
                    if tr_spk:
                        ns0, ns1 = int(name_span["span"][0]), int(name_span["span"][1])
                        if name_span.get("mode") == "replace_ja":
                            edits_by_ast.setdefault(rel_posix, []).append(
                                (ns0, ns1, _escape_lua_string(tr_spk))
                            )
                        elif name_span.get("mode") == "append_ja":
                            edits_by_ast.setdefault(rel_posix, []).append(
                                (ns0, ns1, f",ja={_escape_lua_string(tr_spk)}")
                            )

                if u.uid not in uid_map:
                    if doc.doc_id in translated_docs and not (partial or allow_empty):
                        raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                    continue

                tr_str = uid_map[u.uid]
                if tr_str == u.source and not allow_empty:
                    continue

                span = u.meta.get("span")
                if not isinstance(span, list) or len(span) != 2:
                    continue
                s0, s1 = int(span[0]), int(span[1])
                kind = str(u.meta.get("kind") or "dialogue")
                if kind == "dialogue":
                    edits_by_ast.setdefault(rel_posix, []).append((s0, s1, f"__DIALOGUE__:{tr_str}"))
                else:
                    edits_by_ast.setdefault(rel_posix, []).append((s0, s1, _escape_lua_string(tr_str)))

        # Pass 3: rebuild modified .ast files cleanly from 01_unpacked/
        pack_files: List[Tuple[str, bytes]] = []
        for rel_posix in sorted(edits_by_ast.keys()):
            src_fp = workspace.unpacked_dir / Path(rel_posix)
            if not src_fp.is_file():
                continue
            orig_text = src_fp.read_bytes().decode("utf-8", errors="replace")
            newline = "\r\n" if "\r\n" in orig_text else "\n"
            resolved_edits: List[Tuple[int, int, str]] = []
            for s0, s1, repl in edits_by_ast[rel_posix]:
                if repl.startswith("__DIALOGUE__:"):
                    resolved_edits.append((s0, s1, _format_ja_paragraph(repl[13:], newline)))
                else:
                    resolved_edits.append((s0, s1, repl))

            patched_text = apply_ast_edits(orig_text, resolved_edits)
            if patched_text != orig_text or allow_empty:
                pack_files.append((ast_win_name[rel_posix], patched_text.encode("utf-8")))

        # Pass 4: font injection (.pfs.098 standalone overlay when rpg_font is configured,
        # otherwise fallback to lightweight in-archive GenJyuuGothic -> SourceHanSans redirect)
        saved_font = manifest.adapter_meta.get("rpg_font") if isinstance(manifest.adapter_meta.get("rpg_font"), dict) else None
        has_explicit_font_opt = ("rpg_font_enable" in extra) or (saved_font is not None)
        font_enable = bool(extra["rpg_font_enable"]) if "rpg_font_enable" in extra else bool((saved_font or {}).get("enabled", False))

        if not has_explicit_font_opt:
            font_tbl_fp = workspace.unpacked_dir / "system" / "table" / "list_windows.tbl"
            vfs_font_keys = list(manifest.adapter_meta.get("vfs_font_keys") or [])
            if font_tbl_fp.is_file() and vfs_font_keys:
                orig_tbl = font_tbl_fp.read_bytes().decode("utf-8", errors="replace")
                new_tbl = patch_artemis_font_table(orig_tbl, vfs_font_keys)
                if new_tbl is not None:
                    pack_files.append(("system\\table\\list_windows.tbl", new_tbl.encode("utf-8")))

        if not pack_files and not allow_empty:
            raise RuntimeError("没有检测到任何已翻译文本或人名译文；请先翻译至少一个文件或人名表后再回封。")

        workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
        out_pfs = workspace.patch_output_dir / patch_name
        out_pfs.write_bytes(build_pf8(pack_files))
        outputs: List[Path] = [out_pfs]

        if has_explicit_font_opt:
            font_preset = str(extra.get("rpg_font_preset") or (saved_font or {}).get("preset") or "source_han_sans").strip()
            font_custom = str(extra.get("rpg_font_custom") if "rpg_font_custom" in extra else (saved_font or {}).get("custom", "")).strip()
            body_preset = str(extra.get("rpg_body_font_preset") or (saved_font or {}).get("body_preset") or "source_han_serif").strip()
            body_custom = str(extra.get("rpg_body_font_custom") if "rpg_body_font_custom" in extra else (saved_font or {}).get("body_custom", "")).strip()
            font_res = patch_artemis_workspace_font(
                workspace,
                enabled=font_enable,
                font_preset=font_preset,
                custom_font=font_custom,
                body_font_preset=body_preset,
                body_custom_font=body_custom,
            )
            font_outs = list(font_res.get("output_files") or []) if font_res.get("ok") else []
            updated_font_meta = dict(saved_font or {})
            updated_font_meta.update(
                {
                    "enabled": font_enable,
                    "preset": font_preset,
                    "custom": font_custom,
                    "ui_preset": font_preset,
                    "ui_custom": font_custom,
                    "body_preset": body_preset,
                    "body_custom": body_custom,
                    "output_files": font_outs,
                }
            )
            manifest.adapter_meta["rpg_font"] = updated_font_meta
            workspace.save_manifest(manifest)
            if font_enable and font_res.get("ok"):
                for rel_out in font_outs:
                    fp = workspace.patch_output_dir / Path(rel_out)
                    if fp.is_file() and fp not in outputs:
                        outputs.append(fp)

        return outputs
