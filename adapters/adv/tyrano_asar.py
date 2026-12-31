"""
TyranoScript / TyranoBuilder (Electron app.asar or unpacked data/scenario/*.ks) bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Pure-Python Electron ASAR reader & streaming repacker (outputs resources/app.asar in asar mode)
- Lossless TyranoScript (.ks) parser & span-based writer:
  * Handles both pure speaker lines (#ymn / #) and inline speaker+body lines (#tkm\t\t「...」[p])
  * Strips leading/trailing Tyrano tags ([p], [l], [r], etc.) during editing and restores
    them + exact original CRLF/LF line endings on inject (byte-for-byte lossless when unmodified)
  * Extracts static Japanese tag attributes (glink/ptext/dialog/battle_log_show/p_notify text,
    chara_new jname, title name) while skipping &-prefixed JS expressions
  * Safely extracts Japanese JS string literals inside [iscript]..[endscript] blocks (skipping
    comments, object keys, and resource paths) with lossless JS escaping on inject
  * Extracts tyrano/lang.js (word / novel) system messages into database/tyrano_lang.txt
  * Classifies data/scenario/system/*.ks and tyrano/lang.js as database documents
  * Supports partial preview patch mode (opts.extra["partial"] = True)
"""

from __future__ import annotations

import json
import re
import shutil
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from adapters.base import GameAdapter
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

# TyranoScript regexes
SPEAKER_LINE_RE = re.compile(r"^#([^\r\n]*)$")
INLINE_SPEAKER_LINE_RE = re.compile(r"^(\s*#([^\s\t\[\]]*))([ \t]+)(.+)$")
TAG_INNER_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\b(.*)$", re.DOTALL)
AT_TAG_RE = re.compile(r"^\s*@([A-Za-z_][A-Za-z0-9_]*)\b(.*)$")
HAS_TEXT_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaffA-Za-z0-9]")
JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
LANG_PLACEHOLDER_RE = re.compile(r"\{\s*[A-Za-z_][A-Za-z0-9_]*\s*\}")

# Whitelisted TyranoScript tag attributes carrying player-visible text
TAG_ATTR_SPECS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "glink": (("text", "choice"),),
    "ptext": (("text", "ui_text"),),
    "dialog": (("text", "ui_text"),),
    "battle_log_show": (("text", "ui_text"),),
    "p_notify": (("text", "ui_text"),),
    "chara_new": (("jname", "chara_name"),),
    "title": (("name", "title"),),
}

# Resource file extensions excluded from [iscript] string extraction
_RESOURCE_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ogg",
    ".mp3",
    ".wav",
    ".m4a",
    ".ks",
    ".js",
    ".css",
)


# ---------------------------------------------------------------------------
# Pure-Python Electron ASAR reader & streaming repacker
# ---------------------------------------------------------------------------

def is_asar_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            hdr = f.read(16)
        if len(hdr) < 16:
            return False
        a, b, c, jlen = struct.unpack("<IIII", hdr)
        return a == 4 and b > 4 and jlen > 0 and jlen <= b
    except OSError:
        return False


def read_asar_header(path: Path) -> Tuple[Dict[str, Any], int]:
    """Read ASAR JSON directory tree and return (tree_dict, payload_base_offset)."""
    with path.open("rb") as f:
        hdr = f.read(16)
        if len(hdr) < 16:
            raise ValueError(f"无效的 ASAR 头部：{path}")
        a, b, _c, jlen = struct.unpack("<IIII", hdr)
        if a != 4 or jlen <= 0 or jlen > b:
            raise ValueError(f"无效的 ASAR Pickle 长度：{path}")
        jraw = f.read(jlen)
    tree = json.loads(jraw.decode("utf-8"))
    payload_base = 8 + b
    return tree, payload_base


def list_asar_files(tree: Dict[str, Any]) -> List[Tuple[str, int, int, bool]]:
    """Return [(posix_path, offset, size, unpacked), ...] for all files in an ASAR tree."""
    out: List[Tuple[str, int, int, bool]] = []

    def _walk(node: Dict[str, Any], prefix: str) -> None:
        for name, meta in node.get("files", {}).items():
            full = f"{prefix}/{name}" if prefix else name
            if "files" in meta:
                _walk(meta, full)
            else:
                unpacked = bool(meta.get("unpacked", False))
                off = int(meta.get("offset", 0)) if not unpacked else 0
                sz = int(meta.get("size", 0))
                out.append((full, off, sz, unpacked))

    _walk(tree, "")
    return out


def extract_asar_files(
    asar_path: Path,
    dest_dir: Path,
    rel_paths: List[str],
) -> List[Path]:
    """Extract only the specified relative POSIX paths from an ASAR archive."""
    tree, payload_base = read_asar_header(asar_path)
    index = {p: (off, sz, unp) for p, off, sz, unp in list_asar_files(tree)}
    written: List[Path] = []

    with asar_path.open("rb") as f:
        for rel in rel_paths:
            if rel not in index:
                continue
            off, sz, unp = index[rel]
            if unp:
                continue
            f.seek(payload_base + off)
            data = f.read(sz)
            out_fp = dest_dir / Path(rel)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_bytes(data)
            written.append(out_fp)
    return written


def build_asar_from_files(files: Dict[str, bytes]) -> bytes:
    """Build a valid Electron ASAR binary buffer from {posix_path: bytes}."""
    tree: Dict[str, Any] = {"files": {}}
    payloads: List[bytes] = []
    cur_off = 0

    for posix_path in sorted(files.keys()):
        data = files[posix_path]
        parts = posix_path.split("/")
        node = tree
        for folder in parts[:-1]:
            node = node["files"].setdefault(folder, {"files": {}})
        node["files"][parts[-1]] = {
            "size": len(data),
            "offset": str(cur_off),
        }
        payloads.append(data)
        cur_off += len(data)

    jbytes = json.dumps(tree, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(jbytes) % 4)) % 4
    jbytes_padded = jbytes + (b"\x00" * pad)
    header_size = len(jbytes_padded) + 4
    pickle_size = header_size + 4
    hdr = struct.pack("<IIII", 4, pickle_size, header_size, len(jbytes))
    return hdr + jbytes_padded + b"".join(payloads)


def repack_asar_with_overrides(
    src_asar: Path,
    dst_asar: Path,
    overrides: Dict[str, bytes],
) -> Path:
    """
    Stream-repack src_asar into dst_asar replacing only files in `overrides`
    (never loads the entire multi-hundred-MB archive into memory).
    """
    tree, src_base = read_asar_header(src_asar)
    new_tree: Dict[str, Any] = {"files": {}}
    copy_plan: List[Tuple[Optional[Tuple[int, int]], Optional[bytes]]] = []
    cur_off = 0

    def _clone(src_node: Dict[str, Any], dst_node: Dict[str, Any], prefix: str) -> None:
        nonlocal cur_off
        for name, meta in src_node.get("files", {}).items():
            full = f"{prefix}/{name}" if prefix else name
            if "files" in meta:
                sub: Dict[str, Any] = {"files": {}}
                dst_node["files"][name] = sub
                _clone(meta, sub, full)
            else:
                if meta.get("unpacked"):
                    dst_node["files"][name] = dict(meta)
                    continue
                if full in overrides:
                    new_data = overrides[full]
                    dst_node["files"][name] = {"size": len(new_data), "offset": str(cur_off)}
                    copy_plan.append((None, new_data))
                    cur_off += len(new_data)
                else:
                    old_off = int(meta["offset"])
                    old_sz = int(meta["size"])
                    dst_node["files"][name] = {"size": old_sz, "offset": str(cur_off)}
                    copy_plan.append(((old_off, old_sz), None))
                    cur_off += old_sz

    _clone(tree, new_tree, "")
    jbytes = json.dumps(new_tree, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(jbytes) % 4)) % 4
    jbytes_padded = jbytes + (b"\x00" * pad)
    header_size = len(jbytes_padded) + 4
    pickle_size = header_size + 4
    hdr = struct.pack("<IIII", 4, pickle_size, header_size, len(jbytes))

    dst_asar.parent.mkdir(parents=True, exist_ok=True)
    chunk_size = 1024 * 1024
    with src_asar.open("rb") as fin, dst_asar.open("wb") as fout:
        fout.write(hdr)
        fout.write(jbytes_padded)
        for src_span, override_bytes in copy_plan:
            if override_bytes is not None:
                fout.write(override_bytes)
            else:
                assert src_span is not None
                off, remaining = src_span
                fin.seek(src_base + off)
                while remaining > 0:
                    buf = fin.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    fout.write(buf)
                    remaining -= len(buf)
    return dst_asar


# ---------------------------------------------------------------------------
# JS string literal scanner & escaper (for [iscript] and tyrano/lang.js)
# ---------------------------------------------------------------------------

def _unescape_js_string(raw_inner: str) -> str:
    """Decode common JS string escape sequences inside a literal."""
    out: List[str] = []
    i = 0
    n = len(raw_inner)
    while i < n:
        ch = raw_inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw_inner[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt in ("\\", '"', "'"):
                out.append(nxt)
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _escape_js_string(text: str, quote_char: str) -> str:
    """Escape text for safe embedding inside a single- or double-quoted JS string literal."""
    s = text.replace("\\", "\\\\")
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    if quote_char == '"':
        s = s.replace('"', '\\"')
    elif quote_char == "'":
        s = s.replace("'", "\\'")
    return s


def _sanitize_tag_attr(text: str, quote_char: str) -> str:
    """Avoid breaking TyranoScript tag attribute quotes or newlines."""
    s = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if quote_char == '"':
        s = s.replace('"', "”")
    elif quote_char == "'":
        s = s.replace("'", "’")
    return s


def _scan_js_string_literals(
    code: str,
    base_offset: int = 0,
) -> List[Tuple[int, int, str, str, bool]]:
    """
    Scan JS code for single/double-quoted string literals while skipping
    // line comments and /* ... */ block comments.

    Returns list of (abs_inner_start, abs_inner_end, quote_char, unescaped_value, is_object_key).
    """
    results: List[Tuple[int, int, str, str, bool]] = []
    n = len(code)
    i = 0
    prev_non_ws = ""

    while i < n:
        ch = code[i]

        # Single-line comment
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            nl = code.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue

        # Block comment
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end_c = code.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue

        # String literal
        if ch in ('"', "'"):
            quote = ch
            inner_start = i + 1
            j = inner_start
            closed = False
            while j < n:
                cj = code[j]
                if cj == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cj == quote:
                    closed = True
                    break
                if cj in ("\r", "\n"):
                    # Unterminated single-line JS string
                    break
                j += 1
            if closed:
                raw_inner = code[inner_start:j]
                # Peek next non-whitespace character to detect object key ("key": val)
                k = j + 1
                while k < n and code[k] in (" ", "\t", "\r", "\n"):
                    k += 1
                next_non_ws = code[k] if k < n else ""
                # Object key has ':' after it and is not preceded by '?' (ternary)
                is_obj_key = (next_non_ws == ":") and (prev_non_ws != "?")
                results.append(
                    (
                        base_offset + inner_start,
                        base_offset + j,
                        quote,
                        _unescape_js_string(raw_inner),
                        is_obj_key,
                    )
                )
                prev_non_ws = quote
                i = j + 1
                continue
            i = j + 1
            continue

        if ch not in (" ", "\t", "\r", "\n"):
            prev_non_ws = ch
        i += 1

    return results


def _is_resource_path(val: str) -> bool:
    if "/" in val:
        return True
    low = val.lower()
    return any(ext in low for ext in _RESOURCE_EXTS)


def _extract_tokens_with_placeholders(text: str) -> List[str]:
    tokens = list(extract_critical_tokens(text, profile="adv"))
    for m in LANG_PLACEHOLDER_RE.finditer(text):
        tok = m.group(0)
        if tok not in tokens:
            tokens.append(tok)
    return tokens


def _find_js_object_body_span(code: str, prop_name: str) -> Optional[Tuple[int, int]]:
    """Find (start, end) character span of `{ ... }` for a named JS property like `word: { ... }`."""
    m = re.search(rf"\b{re.escape(prop_name)}\s*:\s*\{{", code)
    if not m:
        return None
    brace_start = m.end() - 1
    depth = 0
    i = brace_start
    n = len(code)
    while i < n:
        ch = code[i]
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            nl = code.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end_c = code.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if code[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if code[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return brace_start, i + 1
        i += 1
    return None


def _extract_tyrano_lang_js(rel_path: str, raw_text: str) -> Optional[DocumentIR]:
    """Extract Japanese UI strings from word / novel blocks of tyrano/lang.js."""
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    seq = 0
    seen_spans = set()
    last_section: Optional[str] = None

    for section in ("word", "novel"):
        span = _find_js_object_body_span(raw_text, section)
        if span is None:
            continue
        s_start, s_end = span
        block = raw_text[s_start:s_end]
        for abs_start, abs_end, quote, val, is_obj_key in _scan_js_string_literals(block, base_offset=s_start):
            if is_obj_key or not val.strip() or not JP_CHAR_RE.search(val):
                continue
            if (abs_start, abs_end) in seen_spans:
                continue
            seen_spans.add((abs_start, abs_end))
            seq += 1
            uid = f"{seq:04d}"
            if section != last_section:
                markers.append(MarkerEntry(before_uid=uid, text=f"### tyrano_lang.{section}"))
                last_section = section
            units.append(
                TextUnit(
                    uid=uid,
                    source=val,
                    field_name=f"lang_{section}",
                    tokens=_extract_tokens_with_placeholders(val),
                    meta={
                        "ks_rel_path": rel_path,
                        "op": "js_span",
                        "abs_start": abs_start,
                        "abs_end": abs_end,
                        "quote": quote,
                    },
                )
            )

    if not units:
        return None

    return DocumentIR(
        doc_id="db_tyrano_lang",
        doc_kind="database",
        rel_txt_path="database/tyrano_lang.txt",
        source_file=rel_path,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"ks_rel_path": rel_path, "file_kind": "tyrano_lang"},
    )


# ---------------------------------------------------------------------------
# Lossless TyranoScript (.ks) parser & writer
# ---------------------------------------------------------------------------

def _scan_tyrano_tags(line: str) -> List[Tuple[int, int]]:
    """
    Scan all top-level TyranoScript `[...]` tag spans on a single line.

    Quote-aware: ignores `[` and `]` inside `"..."` or `'...'` strings (handling `\\"` / `\\'`).
    Nest-aware: tracks bracket depth when `[` appears outside quotes inside an open tag.
    Returns list of (start, end) half-open spans `[start:end]`.
    """
    spans: List[Tuple[int, int]] = []
    n = len(line)
    i = 0
    while i < n:
        if line[i] != "[":
            i += 1
            continue
        start = i
        depth = 1
        i += 1
        quote: Optional[str] = None
        while i < n and depth > 0:
            ch = line[i]
            if quote is not None:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                i += 1
                continue
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    spans.append((start, i + 1))
                    i += 1
                    break
            i += 1
    return spans


def _is_pure_tags_line(text: str, spans: Optional[List[Tuple[int, int]]] = None) -> bool:
    """Return True if text contains at least one top-level tag and only whitespace outside them."""
    if spans is None:
        spans = _scan_tyrano_tags(text)
    if not spans:
        return False
    prev = 0
    for s, e in spans:
        if text[prev:s].strip():
            return False
        prev = e
    return not text[prev:].strip()


def _strip_edge_tags(
    text: str,
    spans: Optional[List[Tuple[int, int]]] = None,
) -> Tuple[int, int]:
    """
    Return (body_start, body_end) after stripping contiguous leading and trailing
    top-level Tyrano tag spans (keeping any inline tags embedded inside the body).
    """
    if spans is None:
        spans = _scan_tyrano_tags(text)
    if not spans:
        return 0, len(text)
    lead_end = 0
    lead_count = 0
    for s, e in spans:
        if text[lead_end:s].strip():
            break
        lead_end = e
        lead_count += 1
    trail_start = len(text)
    for s, e in reversed(spans[lead_count:]):
        if text[e:trail_start].strip():
            break
        trail_start = s
    return lead_end, trail_start


def _remove_tag_spans(text: str, spans: List[Tuple[int, int]]) -> str:
    """Return text with all given non-overlapping top-level tag spans removed."""
    if not spans:
        return text
    parts: List[str] = []
    prev = 0
    for s, e in spans:
        parts.append(text[prev:s])
        prev = e
    parts.append(text[prev:])
    return "".join(parts)


def _extract_tag_attributes_from_line(
    rel_ks_path: str,
    line_idx: int,
    core_line: str,
    eol: str,
    units: List[TextUnit],
    seq_ref: List[int],
    tag_spans: Optional[List[Tuple[int, int]]] = None,
) -> int:
    """Extract whitelisted static Japanese tag attributes from [tag ...] or @tag ... on core_line."""
    added = 0
    tag_matches: List[Tuple[str, str, int]] = []

    stripped = core_line.lstrip()
    if stripped.startswith("@"):
        m_at = AT_TAG_RE.match(core_line)
        if m_at:
            tag_matches.append((m_at.group(1), m_at.group(2), m_at.start(2)))
    else:
        spans = tag_spans if tag_spans is not None else _scan_tyrano_tags(core_line)
        for s, e in spans:
            inner = core_line[s + 1 : e - 1]
            m_tag = TAG_INNER_RE.match(inner)
            if m_tag:
                tag_matches.append((m_tag.group(1), m_tag.group(2), s + 1 + m_tag.start(2)))

    for tag_name, attr_str, attr_base in tag_matches:
        specs = TAG_ATTR_SPECS.get(tag_name.lower())
        if not specs:
            continue
        for attr_name, field_name in specs:
            attr_re = re.compile(
                rf'\b{re.escape(attr_name)}\s*=\s*(?:"([^"]*)"|\'([^\']*)\')',
                re.IGNORECASE,
            )
            for am in attr_re.finditer(attr_str):
                if am.group(1) is not None:
                    val = am.group(1)
                    quote_char = '"'
                    s_start = attr_base + am.start(1)
                    s_end = attr_base + am.end(1)
                else:
                    val = am.group(2)
                    quote_char = "'"
                    s_start = attr_base + am.start(2)
                    s_end = attr_base + am.end(2)

                # Safety: skip JS expression attributes starting with '&'
                if val.strip().startswith("&"):
                    continue
                if not JP_CHAR_RE.search(val):
                    continue

                seq_ref[0] += 1
                uid = f"{seq_ref[0]:04d}"
                units.append(
                    TextUnit(
                        uid=uid,
                        source=val,
                        field_name=field_name,
                        context=f"{tag_name}.{attr_name}",
                        tokens=extract_critical_tokens(val, profile="adv"),
                        meta={
                            "ks_rel_path": rel_ks_path,
                            "op": "tag_attr",
                            "line_index": line_idx,
                            "span_start": s_start,
                            "span_end": s_end,
                            "quote": quote_char,
                            "eol": eol,
                        },
                    )
                )
                added += 1
    return added


def _extract_ks_document(
    rel_ks_path: str,
    raw_text: str,
) -> Optional[DocumentIR]:
    lines = raw_text.splitlines(keepends=True)
    # Precompute absolute character offset of each line in raw_text
    line_offsets: List[int] = []
    pos = 0
    for fl in lines:
        line_offsets.append(pos)
        pos += len(fl)

    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []

    in_iscript = False
    iscript_start_off = 0
    in_html = False
    current_speaker: Optional[str] = None
    seq_ref = [0]

    for line_idx, full_line in enumerate(lines):
        if full_line.endswith("\r\n"):
            core_line = full_line[:-2]
            eol = "\r\n"
        elif full_line.endswith("\n"):
            core_line = full_line[:-1]
            eol = "\n"
        else:
            core_line = full_line
            eol = ""

        stripped = core_line.strip()
        lower = stripped.lower()

        # Track [html]..[endhtml] blocks (skip completely)
        if lower.startswith("[html") or lower.startswith("@html"):
            in_html = True
            continue
        if lower.startswith("[endhtml") or lower.startswith("@endhtml"):
            in_html = False
            continue
        if in_html:
            continue

        # Track [iscript]..[endscript] blocks and extract safe Japanese JS string literals
        if lower.startswith("[iscript") or lower.startswith("@iscript"):
            in_iscript = True
            iscript_start_off = line_offsets[line_idx] + len(full_line)
            continue
        if lower.startswith("[endscript") or lower.startswith("@endscript"):
            if in_iscript:
                block_end_off = line_offsets[line_idx]
                if block_end_off > iscript_start_off:
                    js_code = raw_text[iscript_start_off:block_end_off]
                    for abs_s, abs_e, quote, val, is_obj_key in _scan_js_string_literals(
                        js_code, base_offset=iscript_start_off
                    ):
                        if is_obj_key or not val.strip() or not JP_CHAR_RE.search(val):
                            continue
                        if _is_resource_path(val):
                            continue
                        seq_ref[0] += 1
                        uid = f"{seq_ref[0]:04d}"
                        units.append(
                            TextUnit(
                                uid=uid,
                                source=val,
                                field_name="iscript_str",
                                tokens=extract_critical_tokens(val, profile="adv"),
                                meta={
                                    "ks_rel_path": rel_ks_path,
                                    "op": "js_span",
                                    "abs_start": abs_s,
                                    "abs_end": abs_e,
                                    "quote": quote,
                                },
                            )
                        )
            in_iscript = False
            continue
        if in_iscript:
            continue

        if not stripped or stripped.startswith(";") or stripped.startswith("*"):
            continue

        # @command line: extract whitelisted tag attributes if any, otherwise skip
        if stripped.startswith("@"):
            _extract_tag_attributes_from_line(rel_ks_path, line_idx, core_line, eol, units, seq_ref)
            continue

        # Speaker directive (#ymn / #) OR inline speaker+body (#tkm\t\t「...」[p] / #\t\t旁白[p])
        if stripped.startswith("#"):
            m_inline = INLINE_SPEAKER_LINE_RE.match(core_line)
            if m_inline and ("\t" in m_inline.group(3) or (m_inline.group(2) and m_inline.group(4).strip())):
                spk_val = m_inline.group(2).strip()
                current_speaker = spk_val if spk_val else None
                prefix_end = m_inline.end(3)
                after_prefix = core_line[prefix_end:]

                # Also check if after_prefix is pure tags (quote-aware)
                after_spans = _scan_tyrano_tags(after_prefix)
                if _is_pure_tags_line(after_prefix, after_spans):
                    shifted_spans = [(prefix_end + s, prefix_end + e) for s, e in after_spans]
                    _extract_tag_attributes_from_line(
                        rel_ks_path, line_idx, core_line, eol, units, seq_ref, tag_spans=shifted_spans
                    )
                    continue

                body_start, body_end = _strip_edge_tags(after_prefix, after_spans)
                body = after_prefix[body_start:body_end]
                if body.strip() and HAS_TEXT_CHAR_RE.search(body):
                    seq_ref[0] += 1
                    uid = f"{seq_ref[0]:04d}"
                    units.append(
                        TextUnit(
                            uid=uid,
                            source=body,
                            speaker=current_speaker,
                            tokens=extract_critical_tokens(body, profile="adv"),
                            meta={
                                "ks_rel_path": rel_ks_path,
                                "op": "span",
                                "line_index": line_idx,
                                "span_start": prefix_end + body_start,
                                "span_end": prefix_end + body_end,
                                "eol": eol,
                            },
                        )
                    )
                continue

            m_spk = SPEAKER_LINE_RE.match(stripped)
            if m_spk:
                spk_val = m_spk.group(1).strip()
                current_speaker = spk_val if spk_val else None
                continue

        # Extract whitelisted tag attributes on bracket tag lines (quote-aware)
        line_spans = _scan_tyrano_tags(core_line) if "[" in core_line else []
        if line_spans:
            tag_added = _extract_tag_attributes_from_line(
                rel_ks_path, line_idx, core_line, eol, units, seq_ref, tag_spans=line_spans
            )
            if _is_pure_tags_line(core_line, line_spans):
                continue
            if tag_added > 0 and not HAS_TEXT_CHAR_RE.search(_remove_tag_spans(core_line, line_spans)):
                continue

        # Plain dialogue / narration line (possibly wrapped with leading/trailing [tags])
        span_start, span_end = _strip_edge_tags(core_line, line_spans)
        body = core_line[span_start:span_end]
        if not body.strip() or not HAS_TEXT_CHAR_RE.search(body):
            continue

        seq_ref[0] += 1
        uid = f"{seq_ref[0]:04d}"
        units.append(
            TextUnit(
                uid=uid,
                source=body,
                speaker=current_speaker,
                tokens=extract_critical_tokens(body, profile="adv"),
                meta={
                    "ks_rel_path": rel_ks_path,
                    "op": "span",
                    "line_index": line_idx,
                    "span_start": span_start,
                    "span_end": span_end,
                    "eol": eol,
                },
            )
        )

    if not units:
        return None

    # Classify data/scenario/system/*.ks as database; others as script
    sub_rel = rel_ks_path
    if sub_rel.lower().startswith("data/scenario/"):
        sub_rel = sub_rel[len("data/scenario/") :]
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", sub_rel.removesuffix(".ks"))

    is_system_db = rel_ks_path.lower().startswith("data/scenario/system/")
    doc_kind = "database" if is_system_db else "script"
    rel_txt = f"{'database' if is_system_db else 'scripts'}/{sub_rel.removesuffix('.ks')}.txt"

    return DocumentIR(
        doc_id=f"ks_{safe_id}",
        doc_kind=doc_kind,
        rel_txt_path=rel_txt,
        source_file=rel_ks_path,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"ks_rel_path": rel_ks_path},
    )


def _apply_units_to_ks(raw_text: str, units_and_texts: List[Tuple[TextUnit, str]]) -> str:
    """Apply both line-based spans and file-level JS string spans in reverse offset order."""
    lines = raw_text.splitlines(keepends=True)
    line_offsets: List[int] = []
    pos = 0
    for fl in lines:
        line_offsets.append(pos)
        pos += len(fl)

    abs_edits: List[Tuple[int, int, str]] = []
    for unit, new_text in units_and_texts:
        m = unit.meta
        op = str(m.get("op", "span"))
        if op == "js_span":
            quote_char = str(m.get("quote", '"'))
            escaped = _escape_js_string(new_text, quote_char)
            abs_edits.append((int(m["abs_start"]), int(m["abs_end"]), escaped))
        elif op == "tag_attr":
            line_base = line_offsets[int(m["line_index"])]
            quote_char = str(m.get("quote", '"'))
            safe_val = _sanitize_tag_attr(new_text, quote_char)
            abs_edits.append((line_base + int(m["span_start"]), line_base + int(m["span_end"]), safe_val))
        else:
            line_base = line_offsets[int(m["line_index"])]
            abs_edits.append((line_base + int(m["span_start"]), line_base + int(m["span_end"]), new_text))

    abs_edits.sort(key=lambda e: e[0], reverse=True)
    out = raw_text
    for start, end, replacement in abs_edits:
        out = out[:start] + replacement + out[end:]
    return out


class TyranoAsarAdapter(GameAdapter):
    """Pure-Python TyranoScript / TyranoBuilder (Electron app.asar or loose data/scenario) adapter."""

    name = "tyrano_asar"
    family = "adv"
    priority = 18

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        asar_path = game_dir / "resources" / "app.asar"
        if asar_path.is_file() and is_asar_file(asar_path):
            try:
                tree, _ = read_asar_header(asar_path)
                files = list_asar_files(tree)
            except (OSError, ValueError, json.JSONDecodeError):
                return None
            ks_files = [
                p
                for p, _, _, _ in files
                if p.lower().startswith("data/scenario/") and p.lower().endswith(".ks")
            ]
            has_tyrano = any("tyrano" in p.lower() for p, _, _, _ in files)
            if ks_files and has_tyrano:
                return DetectionResult(
                    adapter_name=self.name,
                    engine_family="adv",
                    engine_label="TyranoScript / TyranoBuilder (Electron app.asar)",
                    confidence=0.96,
                    encoding="utf-8",
                    details={
                        "asar_path": str(asar_path),
                        "scenario_ks_count": len(ks_files),
                    },
                )

        loose_scen = game_dir / "data" / "scenario"
        if loose_scen.is_dir() and any(loose_scen.rglob("*.ks")):
            ks_cnt = len(list(loose_scen.rglob("*.ks")))
            return DetectionResult(
                adapter_name=self.name,
                engine_family="adv",
                engine_label="TyranoScript / TyranoBuilder (unpacked)",
                confidence=0.92,
                encoding="utf-8",
                details={
                    "scenario_dir": str(loose_scen),
                    "scenario_ks_count": ks_cnt,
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
        asar_path = game_dir / "resources" / "app.asar"
        loose_scen = game_dir / "data" / "scenario"

        ks_rel_paths: List[str] = []
        lang_rel_path: Optional[str] = None
        source_mode = "loose"

        if loose_scen.is_dir() and any(loose_scen.rglob("*.ks")):
            source_mode = "loose"
            for fp in sorted(loose_scen.rglob("*.ks")):
                rel = fp.relative_to(game_dir).as_posix()
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst)
                ks_rel_paths.append(rel)
            loose_lang = game_dir / "tyrano" / "lang.js"
            if loose_lang.is_file():
                lang_rel_path = "tyrano/lang.js"
                dst_lang = workspace.unpacked_dir / Path(lang_rel_path)
                dst_lang.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(loose_lang, dst_lang)
        elif asar_path.is_file() and is_asar_file(asar_path):
            source_mode = "asar"
            tree, _ = read_asar_header(asar_path)
            all_asar_files = list_asar_files(tree)
            ks_rel_paths = sorted(
                p
                for p, _, _, unp in all_asar_files
                if not unp and p.lower().startswith("data/scenario/") and p.lower().endswith(".ks")
            )
            extract_list = list(ks_rel_paths)
            for p, _, _, unp in all_asar_files:
                if not unp and p.lower() == "tyrano/lang.js":
                    lang_rel_path = p
                    extract_list.append(p)
                    break
            extract_asar_files(asar_path, workspace.unpacked_dir, extract_list)
        else:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 TyranoScript 剧本（app.asar 或 data/scenario/*.ks）")

        docs: List[DocumentIR] = []
        for rel in ks_rel_paths:
            fp = workspace.unpacked_dir / Path(rel)
            if not fp.is_file():
                continue
            raw_text = fp.read_bytes().decode("utf-8", errors="replace")
            doc = _extract_ks_document(rel, raw_text)
            if doc is not None:
                docs.append(doc)

        if lang_rel_path:
            lang_fp = workspace.unpacked_dir / Path(lang_rel_path)
            if lang_fp.is_file():
                lang_raw = lang_fp.read_bytes().decode("utf-8", errors="replace")
                lang_doc = _extract_tyrano_lang_js(lang_rel_path, lang_raw)
                if lang_doc is not None:
                    docs.append(lang_doc)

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

        db_cnt = sum(1 for d in docs if d.doc_kind == "database")
        sc_cnt = sum(1 for d in docs if d.doc_kind == "script")
        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            engine_family="adv",
            adapter_name=self.name,
            engine_label=(
                "TyranoScript / TyranoBuilder (Electron app.asar)"
                if source_mode == "asar"
                else "TyranoScript / TyranoBuilder (unpacked)"
            ),
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "source_mode": source_mode,
                "source_asar_path": str(asar_path) if source_mode == "asar" else None,
                "total_ks_scanned": len(ks_rel_paths),
            },
            stats={
                "total_documents": len(docs),
                "database_documents": db_cnt,
                "script_documents": sc_cnt,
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
        opts = options or InjectOptions()
        partial = bool((opts.extra or {}).get("partial", False))
        manifest = workspace.assert_adapter_locked(self.name)
        source_mode = str(manifest.adapter_meta.get("source_mode", "loose"))
        docs = workspace.load_all_document_maps()

        outputs: List[Path] = []
        overrides: Dict[str, bytes] = {}
        updated_units = 0

        for doc in docs:
            if doc.doc_id not in translated_docs:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            rel_path = str(doc.meta["ks_rel_path"])
            src_fp = workspace.unpacked_dir / Path(rel_path)
            raw_text = src_fp.read_bytes().decode("utf-8")

            uid_map = translated_docs[doc.doc_id]
            pairs: List[Tuple[TextUnit, str]] = []
            for u in doc.units:
                if u.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                pairs.append((u, uid_map[u.uid]))
            new_text = _apply_units_to_ks(raw_text, pairs)
            updated_units += len(pairs)
            new_bytes = new_text.encode("utf-8")
            overrides[rel_path] = new_bytes

            if source_mode != "asar":
                out_fp = workspace.patch_output_dir / Path(rel_path)
                out_fp.parent.mkdir(parents=True, exist_ok=True)
                out_fp.write_bytes(new_bytes)
                outputs.append(out_fp)

        if source_mode == "asar":
            src_asar_str = manifest.adapter_meta.get("source_asar_path")
            src_asar = Path(str(src_asar_str)) if src_asar_str else (Path(manifest.game_dir) / "resources" / "app.asar")
            if not src_asar.is_file():
                raise FileNotFoundError(f"缺少原始 app.asar：{src_asar}")
            out_asar = workspace.patch_output_dir / "resources" / "app.asar"
            repack_asar_with_overrides(src_asar, out_asar, overrides)
            # Immediate ASAR header self-verification
            read_asar_header(out_asar)
            outputs.append(out_asar)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
