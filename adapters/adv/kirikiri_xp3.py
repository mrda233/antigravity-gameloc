"""
Kirikiri2 / KrKrZ (.xp3 & unpacked KAG/KAGEx .ks) dual-mode bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib `struct` + `zlib` only):
- Pure-Python XP3 v1 & v2 reader (handles 0x80 extended index header, File/info/segm/adlr,
  zlib-compressed & raw segments, and 0x80000000 encryption flag)
- Ciphertext-aware readability verification on sample .ks files (catches .tpm-encrypted
  archives whose info.flags == 0x0, such as Koikari)
- Pure-Python XP3 packer `build_xp3(files)` producing standard unencrypted incremental
  `patch.xp3` (auto-avoiding existing `patch.xp3` -> `patch2.xp3`, etc.)
- Dual-mode detection & extraction:
  * Mode A (priority): external unpacked plaintext `.ks` under `KrkrExtract_Output/`,
    `data/`, or `scenario/`
  * Mode B: direct extraction from standard unencrypted `data.xp3` / `patch*.xp3`
  * Encrypted guidance: flags `needs_krkrextract=True` in `detect()` and guides user
    to unpack via KrkrExtract before extraction
- Lossless quote-aware KAG / KAGEx `.ks` parser & span-based writer preserving per-file
  encoding (UTF-16LE BOM / UTF-8 / CP932) and original CRLF/LF line endings
- Supports `opts.extra["partial"]` (preview patch) and `opts.extra["loose_output"]`
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from adapters.base import GameAdapter
from core.bin_locator import locate_tool
from core.ir_codec import format_anchored_text
from core.models import (
    DetectionResult,
    DocumentIR,
    ExtractOptions,
    InjectOptions,
    ProjectManifest,
    TextUnit,
)
from core.token_guard import extract_critical_tokens
from core.workspace import GameWorkspace

XP3_MAGIC = b"XP3\r\n \n\x1a\x8b\x67\x01"  # 11 bytes
XP3_FILE_PROTECTED = 0x80000000
XP3_INDEX_CONTINUE = 0x80
XP3DEC_LFSR31_KEY_LEN = 31

TAG_INNER_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\b(.*)$", re.DOTALL)
AT_TAG_RE = re.compile(r"^\s*@([A-Za-z_][A-Za-z0-9_]*)\b(.*)$")
HAS_TEXT_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaffA-Za-z0-9]")
JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
PATCH_XP3_RE = re.compile(r"^patch(\d*)\.xp3$", re.IGNORECASE)

# Whitelisted KAG / KAGEx tag attributes carrying static player-visible text
KAG_TAG_ATTR_SPECS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "glink": (("text", "choice"),),
    "ptext": (("text", "ui_text"),),
    "dialog": (("text", "ui_text"),),
    "title": (("name", "title"),),
    "caption": (("text", "ui_text"),),
    "sel": (("text", "choice"),),
    "select": (("text", "choice"),),
    "addselect": (("text", "choice"),),
    "chara_new": (("jname", "chara_name"),),
}

_UTILITY_EXE_PATTERNS = (
    "unins",
    "setup",
    "config",
    "krkrextract",
    "dxsetup",
    "vcredist",
    "crash",
    "update",
    "launcher",
)


# ---------------------------------------------------------------------------
# Pure-Python XP3 v1 / v2 reader & packer
# ---------------------------------------------------------------------------

@dataclass
class Xp3Segment:
    flags: int
    offset: int
    orig_size: int
    arch_size: int

    @property
    def is_compressed(self) -> bool:
        return (self.flags & 0x07) == 1


@dataclass
class Xp3Entry:
    name: str
    flags: int
    orig_size: int
    arch_size: int
    segments: List[Xp3Segment] = field(default_factory=list)
    adler32: Optional[int] = None

    @property
    def is_protected(self) -> bool:
        return bool(self.flags & XP3_FILE_PROTECTED)


@dataclass
class Xp3ArchiveInfo:
    path: Path
    version: int  # 1 or 2
    entries: List[Xp3Entry]
    has_protected_flag: bool
    has_unknown_chunks: bool


def is_xp3_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(len(XP3_MAGIC)) == XP3_MAGIC
    except OSError:
        return False


def _parse_xp3_index_bytes(index_bytes: bytes) -> Tuple[List[Xp3Entry], bool]:
    entries: List[Xp3Entry] = []
    has_unknown_chunks = False
    pos = 0
    total = len(index_bytes)

    while pos + 12 <= total:
        chunk_magic = index_bytes[pos : pos + 4]
        chunk_size = struct.unpack_from("<Q", index_bytes, pos + 4)[0]
        pos += 12
        if chunk_size > total - pos:
            has_unknown_chunks = True
            break
        chunk_end = pos + chunk_size

        if chunk_magic != b"File":
            has_unknown_chunks = True
            pos = chunk_end
            continue

        sub_pos = pos
        name = ""
        file_flags = 0
        orig_size = 0
        arch_size = 0
        segments: List[Xp3Segment] = []
        adler32: Optional[int] = None

        while sub_pos + 12 <= chunk_end:
            sub_magic = index_bytes[sub_pos : sub_pos + 4]
            sub_size = struct.unpack_from("<Q", index_bytes, sub_pos + 4)[0]
            sub_pos += 12
            if sub_size > chunk_end - sub_pos:
                break
            sub_end = sub_pos + sub_size

            if sub_magic == b"info" and sub_size >= 22:
                file_flags, orig_size, arch_size, name_len = struct.unpack_from(
                    "<IQQH", index_bytes, sub_pos
                )
                name_bytes_end = sub_pos + 22 + name_len * 2
                if name_bytes_end <= sub_end:
                    raw_name = index_bytes[sub_pos + 22 : name_bytes_end]
                    name = raw_name.decode("utf-16-le", errors="replace").replace("\\", "/").lstrip("/")
            elif sub_magic == b"segm":
                seg_off = sub_pos
                while seg_off + 28 <= sub_end:
                    s_flags, s_off, s_orig, s_arch = struct.unpack_from("<IQQQ", index_bytes, seg_off)
                    segments.append(Xp3Segment(s_flags, s_off, s_orig, s_arch))
                    seg_off += 28
            elif sub_magic == b"adlr" and sub_size >= 4:
                adler32 = struct.unpack_from("<I", index_bytes, sub_pos)[0]

            sub_pos = sub_end

        if name:
            entries.append(
                Xp3Entry(
                    name=name,
                    flags=file_flags,
                    orig_size=orig_size,
                    arch_size=arch_size,
                    segments=segments,
                    adler32=adler32,
                )
            )
        pos = chunk_end

    return entries, has_unknown_chunks


def read_xp3_index(path: Path) -> Xp3ArchiveInfo:
    """Parse an XP3 v1 or v2 archive index without extracting payloads."""
    with path.open("rb") as f:
        magic = f.read(len(XP3_MAGIC))
        if magic != XP3_MAGIC:
            raise ValueError(f"无效的 XP3 文件头：{path}")

        raw_off = f.read(8)
        if len(raw_off) < 8:
            raise ValueError(f"XP3 头部截断：{path}")
        info_offset = struct.unpack("<Q", raw_off)[0]

        version = 1
        index_offset = info_offset

        if info_offset == 0x17:
            # XP3 v2 header: minor_version (4B) + flag (1B) [+ index_size (8B) + index_offset (8B)]
            minor_raw = f.read(4)
            flag_raw = f.read(1)
            if len(minor_raw) == 4 and len(flag_raw) == 1:
                version = 2
                ext_flag = flag_raw[0]
                if ext_flag == XP3_INDEX_CONTINUE:
                    ext_hdr = f.read(16)
                    if len(ext_hdr) < 16:
                        raise ValueError(f"XP3 v2 扩展索引头截断：{path}")
                    _idx_size, index_offset = struct.unpack("<QQ", ext_hdr)
                else:
                    # v2 without continue flag: index starts right at 0x17
                    index_offset = 0x17

        f.seek(index_offset)
        idx_flag_raw = f.read(1)
        if len(idx_flag_raw) < 1:
            raise ValueError(f"XP3 索引区偏移越界：{path}")
        idx_flag = idx_flag_raw[0]

        if idx_flag & 1:
            sz_raw = f.read(16)
            if len(sz_raw) < 16:
                raise ValueError(f"XP3 压缩索引长度截断：{path}")
            comp_size, _uncomp_size = struct.unpack("<QQ", sz_raw)
            comp_data = f.read(comp_size)
            index_bytes = zlib.decompress(comp_data)
        else:
            sz_raw = f.read(8)
            if len(sz_raw) < 8:
                raise ValueError(f"XP3 原始索引长度截断：{path}")
            raw_size = struct.unpack("<Q", sz_raw)[0]
            index_bytes = f.read(raw_size)

    entries, has_unknown = _parse_xp3_index_bytes(index_bytes)
    has_protected = any(e.is_protected for e in entries)
    return Xp3ArchiveInfo(
        path=path,
        version=version,
        entries=entries,
        has_protected_flag=has_protected,
        has_unknown_chunks=has_unknown,
    )


def read_xp3_entry_bytes(archive_path: Path, entry: Xp3Entry) -> bytes:
    """Read and decompress all segments of a single XP3 entry."""
    parts: List[bytes] = []
    with archive_path.open("rb") as f:
        for seg in entry.segments:
            f.seek(seg.offset)
            raw = f.read(seg.arch_size)
            if seg.is_compressed:
                parts.append(zlib.decompress(raw))
            else:
                parts.append(raw)
    return b"".join(parts)


def derive_xp3dec_lfsr31_key(file_hash: int) -> bytes:
    """Expand a 32-bit XP3 adlr/FileHash into a 31-byte xp3dec LFSR XOR key."""
    x = int(file_hash) & 0x7FFFFFFF
    if x & 1:
        x |= 0x80000000
    key = bytearray()
    for _ in range(XP3DEC_LFSR31_KEY_LEN):
        key.append(x & 0xFF)
        x = ((x >> 8) | ((x & 0xFFFFFFFE) << 23)) & 0xFFFFFFFF
    return bytes(key)


def xp3dec_lfsr31_xor(data: bytes, file_hash: int, offset: int = 0) -> bytes:
    """Apply the symmetric 31-byte xp3dec LFSR XOR filter to uncompressed stream bytes."""
    if offset < 0:
        raise ValueError("offset must be >= 0")
    n = len(data)
    if n == 0:
        return b""
    key = derive_xp3dec_lfsr31_key(file_hash)
    rot = offset % XP3DEC_LFSR31_KEY_LEN
    pattern = key[rot:] + key[:rot]
    stream = (pattern * (n // XP3DEC_LFSR31_KEY_LEN + 1))[:n]
    return (
        int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")
    ).to_bytes(n, "little")


def read_xp3_entry_bytes_decrypted(archive_path: Path, entry: Xp3Entry) -> Tuple[bytes, str]:
    """
    Read an XP3 entry's uncompressed stream and apply self-verifying built-in
    extraction filters when needed.

    Returns `(payload_bytes, mode)`:
    - `"plain"`: raw inflated bytes already match `entry.adler32` (covers normal
      unprotected entries and `0x80000000`-flagged plaintext patch entries).
    - `"lfsr31"`: protected entry decrypted with 31-byte xp3dec LFSR XOR and
      verified against `entry.adler32`.
    - `"unverified_plain"`: unprotected entry without an `adlr` match.
    - `"encrypted_unknown"`: protected entry without `adlr` or failing both
      plaintext and LFSR31 Adler-32 checks (belongs to another filter).
    """
    raw = read_xp3_entry_bytes(archive_path, entry)
    expected = entry.adler32
    if expected is None:
        return raw, ("encrypted_unknown" if entry.is_protected else "unverified_plain")

    if (zlib.adler32(raw) & 0xFFFFFFFF) == expected:
        return raw, "plain"

    # Some releases (e.g. Steam builds) apply the 31-byte LFSR filter with flags == 0x0;
    # Adler-32 verification against `adlr` prevents false positives.
    plain = xp3dec_lfsr31_xor(raw, expected, 0)
    if (zlib.adler32(plain) & 0xFFFFFFFF) == expected:
        return plain, "lfsr31"

    return raw, ("encrypted_unknown" if entry.is_protected else "unverified_plain")


def build_xp3(files: Dict[str, bytes], *, encrypt_filter: Optional[str] = None) -> bytes:
    """
    Build an XP3 v1 archive from `{posix_rel_path: raw_bytes}`.

    When `encrypt_filter == "xp3dec_lfsr31"`, each entry's uncompressed payload is
    re-encrypted with the 31-byte LFSR XOR filter seeded by `adler32(raw)` before
    zlib compression (with `XP3_FILE_PROTECTED` flag set) so games running a global
    `TVPSetXP3ArchiveExtractionFilter` (e.g. `koikari.tpm`) decrypt it cleanly.
    """
    payload_chunks: List[bytes] = []
    index_chunks: List[bytes] = []
    cur_offset = len(XP3_MAGIC) + 8  # 19 bytes header
    use_lfsr31 = (encrypt_filter == "xp3dec_lfsr31")

    for rel_path in sorted(files.keys()):
        raw = files[rel_path]
        norm_name = rel_path.replace("\\", "/").lstrip("/")
        orig_size = len(raw)
        adler = zlib.adler32(raw) & 0xFFFFFFFF

        stream = xp3dec_lfsr31_xor(raw, adler, 0) if use_lfsr31 else raw
        file_flags = XP3_FILE_PROTECTED if use_lfsr31 else 0

        comp = zlib.compress(stream)
        if len(comp) < orig_size:
            stored = comp
            seg_flag = 1
        else:
            stored = stream
            seg_flag = 0
        arch_size = len(stored)

        payload_chunks.append(stored)

        name_u16 = norm_name.encode("utf-16-le")
        info_payload = struct.pack("<IQQH", file_flags, orig_size, arch_size, len(name_u16) // 2) + name_u16
        segm_payload = struct.pack("<IQQQ", seg_flag, cur_offset, orig_size, arch_size)
        adlr_payload = struct.pack("<I", adler)

        file_body = (
            b"info" + struct.pack("<Q", len(info_payload)) + info_payload
            + b"segm" + struct.pack("<Q", len(segm_payload)) + segm_payload
            + b"adlr" + struct.pack("<Q", len(adlr_payload)) + adlr_payload
        )
        index_chunks.append(b"File" + struct.pack("<Q", len(file_body)) + file_body)
        cur_offset += arch_size

    index_raw = b"".join(index_chunks)
    index_comp = zlib.compress(index_raw)
    index_offset = cur_offset

    header = XP3_MAGIC + struct.pack("<Q", index_offset)
    index_block = struct.pack("<BQQ", 1, len(index_comp), len(index_raw)) + index_comp
    return header + b"".join(payload_chunks) + index_block


# ---------------------------------------------------------------------------
# Encoding detection & plaintext readability validation for .ks scripts
# ---------------------------------------------------------------------------

def _is_plausible_ks_text(text: str, *, strict_unmarked: bool = False) -> bool:
    """Verify decoded text looks like genuine KAG/KAGEx script rather than ciphertext."""
    if not text:
        return True
    sample = text[:4096]
    if not sample:
        return True
    bad_ctrl = 0
    for ch in sample:
        o = ord(ch)
        if o == 0 or (o < 32 and ch not in ("\r", "\n", "\t")) or o == 0x7F or o == 0xFFFD:
            bad_ctrl += 1
    if bad_ctrl / len(sample) > 0.02:
        return False

    if strict_unmarked:
        # Random Shift-JIS/CP932 ciphertext produces dense halfwidth katakana (0xA1-0xDF)
        hw_kana = sum(1 for c in sample if 0xFF61 <= ord(c) <= 0xFF9F)
        if len(sample) >= 32 and (hw_kana / len(sample)) > 0.12:
            return False
        # Genuine KAG scripts >= 256 chars always contain line breaks
        if len(sample) >= 256 and "\n" not in sample and "\r" not in sample:
            return False
        # Require at least one structural KAG/Japanese punctuation marker
        if not any(tok in sample for tok in ("[", "@", "*", ";", "\n", "\r", "「", "」", "。", "、")):
            return False

    # Check for at least one KAG/text indicator (Japanese char, ASCII tag/comment/label, or printable ASCII)
    if JP_CHAR_RE.search(sample):
        return True
    if any(tok in sample for tok in ("[", "@", "*", ";", "\n")):
        printable = sum(1 for c in sample if c.isprintable() or c in ("\r", "\n", "\t"))
        return (printable / len(sample)) >= 0.90
    return False


def detect_ks_encoding(raw: bytes) -> Optional[Tuple[str, str]]:
    """
    Detect encoding of a `.ks` byte stream and return `(encoding_tag, decoded_text)`
    if it is genuine readable plaintext, or `None` if it appears encrypted/binary.

    Supported encoding tags: `"utf-16-le-bom"`, `"utf-16-be-bom"`, `"utf-8-sig"`,
    `"utf-8"`, `"cp932"`.
    """
    if not raw:
        return "utf-8", ""

    # Kirikiri built-in obfuscated text header (0xFE 0xFE 0x00/0x01/0x02)
    if len(raw) >= 3 and raw[0] == 0xFE and raw[1] == 0xFE and raw[2] in (0x00, 0x01, 0x02):
        return None

    if raw.startswith(b"\xff\xfe"):
        try:
            txt = raw[2:].decode("utf-16-le")
            if _is_plausible_ks_text(txt):
                return "utf-16-le-bom", txt
        except UnicodeDecodeError:
            pass
        return None

    if raw.startswith(b"\xfe\xff"):
        try:
            txt = raw[2:].decode("utf-16-be")
            if _is_plausible_ks_text(txt):
                return "utf-16-be-bom", txt
        except UnicodeDecodeError:
            pass
        return None

    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            txt = raw[3:].decode("utf-8")
            if _is_plausible_ks_text(txt):
                return "utf-8-sig", txt
        except UnicodeDecodeError:
            pass
        return None

    # Reject raw binary with NUL bytes when no UTF-16 BOM is present
    if b"\x00" in raw[:2048]:
        return None

    for enc in ("utf-8", "cp932"):
        try:
            txt = raw.decode(enc)
            if _is_plausible_ks_text(txt, strict_unmarked=True):
                return enc, txt
        except UnicodeDecodeError:
            continue
    return None


def encode_ks_text(text: str, encoding_tag: str) -> bytes:
    """Encode `.ks` text back to its original encoding tag."""
    if encoding_tag == "utf-16-le-bom":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding_tag == "utf-16-be-bom":
        return b"\xfe\xff" + text.encode("utf-16-be")
    if encoding_tag == "utf-8-sig":
        return b"\xef\xbb\xbf" + text.encode("utf-8")
    if encoding_tag == "utf-8":
        return text.encode("utf-8")
    if encoding_tag == "cp932":
        try:
            return text.encode("cp932")
        except UnicodeEncodeError:
            # Kirikiri2 / KrKrZ natively accepts UTF-16LE BOM for any .ks script
            return b"\xff\xfe" + text.encode("utf-16-le")
    return text.encode("utf-8")


# ---------------------------------------------------------------------------
# Quote-aware KAG / KAGEx `.ks` parser & span writer
# ---------------------------------------------------------------------------

def _scan_kag_tags(line: str) -> List[Tuple[int, int]]:
    """
    Scan all top-level KAG `[...]` tag spans on a single line.

    Quote-aware: ignores `[` and `]` inside `"..."` or `'...'` (with `\\"` / `\\'`).
    Nest-aware: tracks bracket depth for `[` outside quotes inside an open tag.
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
    if spans is None:
        spans = _scan_kag_tags(text)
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
    if spans is None:
        spans = _scan_kag_tags(text)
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
    if not spans:
        return text
    parts: List[str] = []
    prev = 0
    for s, e in spans:
        parts.append(text[prev:s])
        prev = e
    parts.append(text[prev:])
    return "".join(parts)


def _sanitize_tag_attr(text: str, quote_char: str) -> str:
    s = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if quote_char == '"':
        s = s.replace('"', "”")
    elif quote_char == "'":
        s = s.replace("'", "’")
    return s


def _extract_kag_tag_attributes(
    rel_ks_path: str,
    line_idx: int,
    core_line: str,
    eol: str,
    units: List[TextUnit],
    seq_ref: List[int],
    tag_spans: Optional[List[Tuple[int, int]]] = None,
) -> int:
    added = 0
    tag_matches: List[Tuple[str, str, int]] = []

    stripped = core_line.lstrip()
    if stripped.startswith("@"):
        m_at = AT_TAG_RE.match(core_line)
        if m_at:
            tag_matches.append((m_at.group(1), m_at.group(2), m_at.start(2)))
    else:
        spans = tag_spans if tag_spans is not None else _scan_kag_tags(core_line)
        for s, e in spans:
            inner = core_line[s + 1 : e - 1]
            m_tag = TAG_INNER_RE.match(inner)
            if m_tag:
                tag_matches.append((m_tag.group(1), m_tag.group(2), s + 1 + m_tag.start(2)))

    for tag_name, attr_str, attr_base in tag_matches:
        specs = KAG_TAG_ATTR_SPECS.get(tag_name.lower())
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
    source_encoding: str,
) -> Optional[DocumentIR]:
    lines = raw_text.splitlines(keepends=True)
    units: List[TextUnit] = []
    in_iscript = False
    in_macro = False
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

        # Skip [iscript]..[endscript] and @iscript..@endscript
        if lower.startswith("[iscript") or lower.startswith("@iscript"):
            in_iscript = True
            continue
        if lower.startswith("[endscript") or lower.startswith("@endscript"):
            in_iscript = False
            continue
        if in_iscript:
            continue

        # Skip [macro]..[endmacro] and @macro..@endmacro definitions
        if lower.startswith("[macro") or lower.startswith("@macro"):
            if "[endmacro" not in lower:
                in_macro = True
            continue
        if in_macro:
            if "[endmacro" in lower or lower.startswith("@endmacro"):
                in_macro = False
            continue

        # Skip blank lines, ; comments, *labels
        if not stripped or stripped.startswith(";") or stripped.startswith("*"):
            continue

        # @command line: extract whitelisted static attributes if any, otherwise skip
        if stripped.startswith("@"):
            _extract_kag_tag_attributes(rel_ks_path, line_idx, core_line, eol, units, seq_ref)
            continue

        # Bracket tag handling (quote-aware)
        line_spans = _scan_kag_tags(core_line) if "[" in core_line else []
        if line_spans:
            tag_added = _extract_kag_tag_attributes(
                rel_ks_path, line_idx, core_line, eol, units, seq_ref, tag_spans=line_spans
            )
            if _is_pure_tags_line(core_line, line_spans):
                continue
            if tag_added > 0 and not HAS_TEXT_CHAR_RE.search(_remove_tag_spans(core_line, line_spans)):
                continue

        # Plain dialogue / narration line (strip contiguous leading & trailing tags)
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

    clean_rel = rel_ks_path.replace("\\", "/").lstrip("/")
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", clean_rel.removesuffix(".ks"))
    rel_txt = f"scripts/{clean_rel.removesuffix('.ks')}.txt"

    return DocumentIR(
        doc_id=f"ks_{safe_id}",
        doc_kind="script",
        rel_txt_path=rel_txt,
        source_file=clean_rel,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        meta={
            "format": "ks",
            "ks_rel_path": clean_rel,
            "xp3_rel_path": clean_rel,
            "source_encoding": source_encoding,
        },
    )


def _is_psb_scn_bytes(raw: bytes) -> bool:
    """Return True if raw bytes start with an unencrypted Kirikiri PSB or MDF header."""
    return len(raw) >= 16 and (raw.startswith(b"PSB\x00") or raw.startswith(b"mdf\x00"))


def _scn_json_to_doc(
    xp3_rel_path: str,
    rel_json: str,
    entries: List[Dict[str, Any]],
) -> Optional[DocumentIR]:
    """Convert msg-tool `kirikiri-scn` JSON entries into a DocumentIR."""
    units: List[TextUnit] = []
    seq = 0
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        msg = item.get("message")
        if not isinstance(msg, str) or not msg.strip():
            continue
        spk = item.get("name")
        spk_str = spk.strip() if isinstance(spk, str) and spk.strip() else None
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=msg,
                speaker=spk_str,
                tokens=extract_critical_tokens(msg, profile="adv"),
                meta={
                    "entry_index": idx,
                    "xp3_rel_path": xp3_rel_path,
                    "json_rel": rel_json,
                },
            )
        )
    if not units:
        return None

    clean_rel = xp3_rel_path.replace("\\", "/").lstrip("/")
    stem_rel = re.sub(r"\.txt\.scn$|\.scn$", "", clean_rel, flags=re.IGNORECASE)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem_rel)
    rel_txt = f"scripts/{stem_rel}.txt"
    return DocumentIR(
        doc_id=f"scn_{safe_id}",
        doc_kind="script",
        rel_txt_path=rel_txt,
        source_file=clean_rel,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        meta={
            "format": "scn",
            "xp3_rel_path": clean_rel,
            "json_rel": rel_json,
        },
    )


def _normalize_krkr_rel_path(rel_posix: str, xp3_stems: set[str], label: str) -> str:
    """
    Strip leading `<archive_stem>/` added by KrkrExtract_Output (e.g. `data/foo.scn` -> `foo.scn`)
    when `<archive_stem>.xp3` exists in `game_dir`.
    """
    clean = rel_posix.replace("\\", "/").lstrip("/")
    if label == "KrkrExtract_Output" and "/" in clean:
        first, rest = clean.split("/", 1)
        if first.lower() in xp3_stems and rest:
            return rest
    return clean


def _apply_units_to_ks(raw_text: str, units_and_texts: List[Tuple[TextUnit, str]]) -> str:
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
        line_base = line_offsets[int(m["line_index"])]
        if op == "tag_attr":
            quote_char = str(m.get("quote", '"'))
            safe_val = _sanitize_tag_attr(new_text, quote_char)
            abs_edits.append((line_base + int(m["span_start"]), line_base + int(m["span_end"]), safe_val))
        else:
            abs_edits.append((line_base + int(m["span_start"]), line_base + int(m["span_end"]), new_text))

    abs_edits.sort(key=lambda e: e[0], reverse=True)
    out = raw_text
    for start, end, replacement in abs_edits:
        out = out[:start] + replacement + out[end:]
    return out


# ---------------------------------------------------------------------------
# Game directory probing helpers
# ---------------------------------------------------------------------------

def _find_game_exe(game_dir: Path) -> Optional[Path]:
    exes: List[Path] = []
    try:
        for p in game_dir.iterdir():
            if p.is_file() and p.suffix.lower() == ".exe":
                exes.append(p)
    except OSError:
        return None
    if not exes:
        return None

    non_util = [
        p for p in exes
        if not any(tok in p.stem.lower() for tok in _UTILITY_EXE_PATTERNS)
    ]
    candidates = non_util or exes
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    return candidates[0]


def _list_xp3_files(game_dir: Path) -> List[Path]:
    xp3s: List[Path] = []
    try:
        for p in game_dir.iterdir():
            if p.is_file() and p.suffix.lower() == ".xp3":
                xp3s.append(p)
    except OSError:
        return []

    def _sort_key(p: Path) -> Tuple[int, int, str]:
        low = p.name.lower()
        if low == "data.xp3":
            return (0, 0, low)
        m = PATCH_XP3_RE.match(low)
        if m:
            num = int(m.group(1)) if m.group(1) else 1
            return (2, num, low)
        return (1, 0, low)

    xp3s.sort(key=_sort_key)
    return xp3s


def _find_external_unpacked_scripts(
    game_dir: Path,
) -> Tuple[Optional[str], List[Tuple[str, Path, str]], List[Tuple[str, Path]]]:
    """
    Scan Mode A external unpacked directories (`KrkrExtract_Output/`, `data/`, `scenario/`)
    for readable plaintext `.ks` scripts and unencrypted Kirikiri PSB `.scn` scripts.

    Returns `(dir_label, ks_list, scn_list)`:
      - `ks_list`: `[(xp3_rel_posix, full_path, encoding_tag), ...]`
      - `scn_list`: `[(xp3_rel_posix, full_path), ...]`
    """
    xp3_stems = {p.stem.lower() for p in _list_xp3_files(game_dir) if is_xp3_file(p)}
    candidates = [
        ("KrkrExtract_Output", game_dir / "KrkrExtract_Output", True),
        ("data", game_dir / "data", True),
        ("scenario", game_dir / "scenario", False),
    ]
    for label, sub_dir, strip_base in candidates:
        if not sub_dir.is_dir():
            continue
        all_ks = [fp for fp in sorted(sub_dir.rglob("*.ks")) if fp.is_file()]
        all_scn = [fp for fp in sorted(sub_dir.rglob("*.scn")) if fp.is_file()]
        if not all_ks and not all_scn:
            continue

        found_ks_map: Dict[str, Tuple[str, Path, str]] = {}
        for fp in all_ks:
            try:
                raw = fp.read_bytes()
            except OSError:
                continue
            det = detect_ks_encoding(raw)
            if det is None:
                continue
            enc_tag, _ = det
            raw_rel = fp.relative_to(sub_dir if strip_base else game_dir).as_posix()
            xp3_rel = _normalize_krkr_rel_path(raw_rel, xp3_stems, label)
            found_ks_map[xp3_rel] = (xp3_rel, fp, enc_tag)

        # Guard: if an unpacked dir has >= 5 .ks files and >50% are ciphertext, reject .ks
        ks_ok = bool(found_ks_map) and (len(all_ks) < 5 or (len(found_ks_map) / len(all_ks)) >= 0.5)
        found_ks = [found_ks_map[k] for k in sorted(found_ks_map.keys())] if ks_ok else []

        found_scn_map: Dict[str, Tuple[str, Path]] = {}
        for fp in all_scn:
            try:
                with fp.open("rb") as fh:
                    head = fh.read(16)
            except OSError:
                continue
            if not _is_psb_scn_bytes(head):
                continue
            raw_rel = fp.relative_to(sub_dir if strip_base else game_dir).as_posix()
            xp3_rel = _normalize_krkr_rel_path(raw_rel, xp3_stems, label)
            found_scn_map[xp3_rel] = (xp3_rel, fp)
        found_scn = [found_scn_map[k] for k in sorted(found_scn_map.keys())]

        if found_ks or found_scn:
            return label, found_ks, found_scn
    return None, [], []


def _find_external_unpacked_ks(game_dir: Path) -> Tuple[Optional[str], List[Tuple[str, Path, str]]]:
    """Compatibility wrapper returning only plaintext `.ks` scripts from Mode A directories."""
    label, found_ks, _ = _find_external_unpacked_scripts(game_dir)
    return (label, found_ks) if found_ks else (None, [])


def _inspect_xp3_archives(xp3_files: List[Path]) -> Dict[str, Any]:
    """
    Inspect XP3 archives to classify whether they contain readable plaintext `.ks` / PSB `.scn`
    (directly or via self-verifying built-in filters) or require KrkrExtract decryption.
    """
    valid_xp3 = 0
    encrypted = False
    encrypt_reasons: List[str] = []
    used_filters: set[str] = set()
    readable_ks_count = 0
    readable_scn_count = 0
    total_ks_entries = 0
    total_scn_entries = 0
    total_entries = 0

    for xp3 in xp3_files:
        if not is_xp3_file(xp3):
            continue
        valid_xp3 += 1
        try:
            info = read_xp3_index(xp3)
        except (OSError, ValueError, zlib.error) as exc:
            encrypted = True
            encrypt_reasons.append(f"{xp3.name}: 索引解析失败 ({exc})")
            continue

        total_entries += len(info.entries)
        ks_entries = [e for e in info.entries if e.name.lower().endswith(".ks")]
        scn_entries = [e for e in info.entries if e.name.lower().endswith(".scn")]
        total_ks_entries += len(ks_entries)
        total_scn_entries += len(scn_entries)

        if ks_entries:
            # Verify up to 3 non-empty .ks samples (supports plaintext & adlr-verified LFSR31)
            checked = 0
            for entry in ks_entries:
                if entry.orig_size == 0 or not entry.segments:
                    continue
                checked += 1
                try:
                    sample_bytes, dec_mode = read_xp3_entry_bytes_decrypted(xp3, entry)
                    if dec_mode == "encrypted_unknown":
                        encrypted = True
                        encrypt_reasons.append(f"{xp3.name}/{entry.name}: 含 0x80000000 加密标志且内置过滤器未匹配")
                        break
                    if dec_mode == "lfsr31":
                        used_filters.add("xp3dec_lfsr31")
                    det = detect_ks_encoding(sample_bytes)
                except (OSError, ValueError, zlib.error):
                    det = None
                if det is None:
                    encrypted = True
                    encrypt_reasons.append(f"{xp3.name}/{entry.name}: 解压内容为密文或非可读文本")
                    break
                readable_ks_count += 1
                if checked >= 3:
                    break
        if scn_entries:
            checked = 0
            for entry in scn_entries:
                if entry.orig_size == 0 or not entry.segments:
                    continue
                checked += 1
                try:
                    sample_bytes, dec_mode = read_xp3_entry_bytes_decrypted(xp3, entry)
                    if dec_mode == "encrypted_unknown":
                        encrypted = True
                        encrypt_reasons.append(f"{xp3.name}/{entry.name}: .scn 含 0x80000000 加密标志且内置过滤器未匹配")
                        break
                    if dec_mode == "lfsr31":
                        used_filters.add("xp3dec_lfsr31")
                    ok_scn = _is_psb_scn_bytes(sample_bytes)
                except (OSError, ValueError, zlib.error):
                    ok_scn = False
                if not ok_scn:
                    encrypted = True
                    encrypt_reasons.append(f"{xp3.name}/{entry.name}: .scn 内容已加密或非标准 PSB")
                    break
                readable_scn_count += 1
                if checked >= 3:
                    break
        if not ks_entries and not scn_entries:
            if info.has_unknown_chunks or (info.entries and all("." not in e.name for e in info.entries[:16])):
                encrypted = True
                encrypt_reasons.append(f"{xp3.name}: 文件名混淆或含非标准块")

    if valid_xp3 > 0 and total_ks_entries == 0 and total_scn_entries == 0:
        encrypted = True
        if not encrypt_reasons:
            encrypt_reasons.append("XP3 中未发现明文 .ks / .scn 文件名（可能为混淆/加密索引）")

    return {
        "valid_xp3_count": valid_xp3,
        "total_entries": total_entries,
        "total_ks_entries": total_ks_entries,
        "total_scn_entries": total_scn_entries,
        "readable_ks_samples": readable_ks_count,
        "readable_scn_samples": readable_scn_count,
        "encrypted": encrypted,
        "encrypt_reasons": encrypt_reasons,
        "decrypt_filters": sorted(used_filters),
    }


def _choose_patch_xp3_name(game_dir: Path, requested_name: Optional[str] = None) -> str:
    if requested_name and requested_name.strip():
        name = requested_name.strip()
        return name if name.lower().endswith(".xp3") else f"{name}.xp3"
    existing_lower = set()
    if game_dir.is_dir():
        try:
            existing_lower = {p.name.lower() for p in game_dir.iterdir() if p.is_file()}
        except OSError:
            existing_lower = set()
    if "patch.xp3" not in existing_lower:
        return "patch.xp3"
    idx = 2
    while f"patch{idx}.xp3" in existing_lower:
        idx += 1
    return f"patch{idx}.xp3"


# ---------------------------------------------------------------------------
# Kirikiri2 / KrKrZ Dual-Mode Adapter
# ---------------------------------------------------------------------------

class KirikiriXp3Adapter(GameAdapter):
    """Pure-Python Kirikiri2 / KrKrZ (.xp3 + KrkrExtract_Output) dual-mode adapter."""

    name = "kirikiri_xp3"
    family = "adv"
    priority = 17

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        xp3_files = _list_xp3_files(game_dir)
        valid_xp3_files = [p for p in xp3_files if is_xp3_file(p)]

        # Avoid colliding with TyranoScript loose directories when no XP3 exists
        if not valid_xp3_files and (
            (game_dir / "tyrano").is_dir() or (game_dir / "resources" / "app.asar").is_file()
        ):
            return None

        has_krkr_markers = bool(valid_xp3_files) or (game_dir / "KrkrExtract_Output").is_dir()
        if not has_krkr_markers:
            try:
                has_krkr_markers = any(
                    p.suffix.lower() == ".tpm" or p.name.lower() in ("krmovie.dll", "krflash.dll")
                    for p in game_dir.iterdir()
                )
            except OSError:
                has_krkr_markers = False

        if not has_krkr_markers:
            return None

        sig_files = []
        try:
            sig_files = sorted(p.name for p in game_dir.iterdir() if p.is_file() and p.suffix.lower() == ".sig")
        except OSError:
            pass
        game_exe = _find_game_exe(game_dir)

        # Mode A (priority): external unpacked plaintext .ks / PSB .scn directory
        ext_label, ext_ks, ext_scn = _find_external_unpacked_scripts(game_dir)
        if ext_label and (ext_ks or ext_scn):
            return DetectionResult(
                adapter_name=self.name,
                engine_family="adv",
                engine_label=f"Kirikiri2 / KrKrZ (外部解包目录: {ext_label})",
                confidence=0.96,
                encoding="utf-8",
                details={
                    "source_mode": "external_unpacked",
                    "external_dir": ext_label,
                    "ks_count": len(ext_ks),
                    "scn_count": len(ext_scn),
                    "xp3_count": len(valid_xp3_files),
                    "needs_krkrextract": False,
                    "has_sig_files": bool(sig_files),
                    "game_exe": str(game_exe) if game_exe else "",
                },
            )

        if not valid_xp3_files:
            return None

        # Mode B: inspect XP3 archives directly (supports plaintext & adlr-verified built-in filters)
        probe = _inspect_xp3_archives(valid_xp3_files)
        if not probe["encrypted"] and (probe["readable_ks_samples"] > 0 or probe["readable_scn_samples"] > 0):
            dec_filters = probe.get("decrypt_filters") or []
            label = (
                f"Kirikiri2 / KrKrZ (XP3 内置解密: {', '.join(dec_filters)})"
                if dec_filters
                else "Kirikiri2 / KrKrZ (标准未加密 XP3)"
            )
            return DetectionResult(
                adapter_name=self.name,
                engine_family="adv",
                engine_label=label,
                confidence=0.95,
                encoding="utf-8",
                details={
                    "source_mode": "xp3_direct",
                    "xp3_count": probe["valid_xp3_count"],
                    "ks_count": probe["total_ks_entries"],
                    "scn_count": probe["total_scn_entries"],
                    "decrypt_filters": dec_filters,
                    "needs_krkrextract": False,
                    "has_sig_files": bool(sig_files),
                    "game_exe": str(game_exe) if game_exe else "",
                },
            )

        # Encrypted / ciphertext XP3 without unpacked plaintext .ks -> guide KrkrExtract
        return DetectionResult(
            adapter_name=self.name,
            engine_family="adv",
            engine_label="Kirikiri2 / KrKrZ (加密 XP3 · 需 KrkrExtract 解包)",
            confidence=0.90,
            encoding="utf-8",
            details={
                "source_mode": "xp3_encrypted",
                "xp3_count": probe["valid_xp3_count"],
                "needs_krkrextract": True,
                "has_sig_files": bool(sig_files),
                "game_exe": str(game_exe) if game_exe else "",
                "encrypt_reasons": probe["encrypt_reasons"][:5],
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()

        # Mode A: external unpacked directory
        ext_label, ext_ks, ext_scn = _find_external_unpacked_scripts(game_dir)
        ks_items: List[Tuple[str, str, str]] = []  # (xp3_rel_posix, decoded_text, enc_tag)
        scn_items: List[Tuple[str, Path]] = []     # (xp3_rel_posix, backup_scn_path)
        source_mode = "external_unpacked"
        decrypt_filters_used: List[str] = []

        if ext_label and (ext_ks or ext_scn):
            source_mode = "external_unpacked"
            for rel, fp, enc_tag in ext_ks:
                raw = fp.read_bytes()
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst)
                det = detect_ks_encoding(raw)
                if det is None:
                    continue
                ks_items.append((rel, det[1], det[0]))
            for rel, fp in ext_scn:
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst)
                scn_items.append((rel, dst))
        else:
            # Mode B: direct unencrypted XP3
            xp3_files = [p for p in _list_xp3_files(game_dir) if is_xp3_file(p)]
            if not xp3_files:
                raise FileNotFoundError(f"在 {game_dir} 中未找到 Kirikiri XP3 封包或明文 .ks/.scn 剧本。")

            probe = _inspect_xp3_archives(xp3_files)
            if probe["encrypted"] or (probe["readable_ks_samples"] == 0 and probe["readable_scn_samples"] == 0):
                reasons = "；".join(probe.get("encrypt_reasons") or []) or "封包已加密或不含明文 .ks/.scn"
                raise RuntimeError(
                    f"检测到加密的 Kirikiri2 / KrKrZ 封包（{reasons}），尚未找到明文 .ks/.scn 剧本。"
                    "请先点击面板中的「拉起 KrkrExtract」将 data.xp3 解包到游戏目录的 KrkrExtract_Output/ 后，再点击「一键提取」。"
                )

            source_mode = "xp3_direct"
            decrypt_filters_used = list(probe.get("decrypt_filters") or [])
            merged_ks: Dict[str, Tuple[bytes, str, str]] = {}
            merged_scn: Dict[str, bytes] = {}
            for xp3 in xp3_files:
                try:
                    info = read_xp3_index(xp3)
                except (OSError, ValueError, zlib.error):
                    continue
                for entry in info.entries:
                    low_name = entry.name.lower()
                    if low_name.endswith(".ks"):
                        try:
                            raw, dec_mode = read_xp3_entry_bytes_decrypted(xp3, entry)
                        except (OSError, ValueError, zlib.error):
                            continue
                        if dec_mode == "encrypted_unknown":
                            continue
                        det = detect_ks_encoding(raw)
                        if det is None:
                            continue
                        merged_ks[entry.name] = (raw, det[1], det[0])
                    elif low_name.endswith(".scn"):
                        try:
                            raw, dec_mode = read_xp3_entry_bytes_decrypted(xp3, entry)
                        except (OSError, ValueError, zlib.error):
                            continue
                        if dec_mode == "encrypted_unknown":
                            continue
                        if _is_psb_scn_bytes(raw):
                            merged_scn[entry.name] = raw

            for rel in sorted(merged_ks.keys()):
                raw, txt, enc_tag = merged_ks[rel]
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw)
                ks_items.append((rel, txt, enc_tag))
            for rel in sorted(merged_scn.keys()):
                raw = merged_scn[rel]
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(raw)
                scn_items.append((rel, dst))

        docs: List[DocumentIR] = []
        for rel, txt, enc_tag in ks_items:
            doc = _extract_ks_document(rel, txt, source_encoding=enc_tag)
            if doc is not None:
                docs.append(doc)

        # PSB .scn extraction via bundled msg-tool.exe (batch per-directory for speed)
        if scn_items:
            tool_bin = locate_tool("msg-tool")
            if tool_bin is None:
                raise FileNotFoundError(
                    f"检测到 {len(scn_items)} 个 Kirikiri PSB .scn 剧本，但未找到 bin/adv/msg-tool.exe。"
                    "请从 https://github.com/lifegpc/msg-tool/releases 下载并放到 bin/adv/msg-tool.exe。"
                )
            scn_stage_dir = workspace.extracted_dir / "scn_stage"
            scn_json_dir = workspace.extracted_dir / "scn_json"
            if scn_stage_dir.exists():
                shutil.rmtree(scn_stage_dir)
            scn_stage_dir.mkdir(parents=True, exist_ok=True)
            scn_json_dir.mkdir(parents=True, exist_ok=True)

            for rel, backup_fp in scn_items:
                staged = scn_stage_dir / Path(rel)
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_fp, staged)

            proc = subprocess.run(
                [str(tool_bin), "export", "-t", "kirikiri-scn", str(scn_stage_dir), str(scn_json_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0 and not any(scn_json_dir.rglob("*.json")):
                raise RuntimeError(f"msg-tool 批量解析 .scn 失败：{proc.stderr or proc.stdout}")

            for rel, _ in scn_items:
                # msg-tool outputs `<stem>.json` (replacing .scn) or `<name>.json`
                cand1 = scn_json_dir / Path(rel).with_suffix(".json")
                cand2 = scn_json_dir / Path(f"{rel}.json")
                out_json = cand1 if cand1.is_file() else (cand2 if cand2.is_file() else None)
                if out_json is None:
                    continue
                try:
                    entries = json.loads(out_json.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(entries, list):
                    rel_json = out_json.relative_to(scn_json_dir).as_posix()
                    doc = _scn_json_to_doc(rel, rel_json, entries)
                    if doc is not None:
                        docs.append(doc)

            shutil.rmtree(scn_stage_dir, ignore_errors=True)

        if not docs:
            raise RuntimeError(f"未从 {game_dir} 的 Kirikiri .ks/.scn 剧本中提取到可翻译文本。")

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

        game_exe = _find_game_exe(game_dir)
        sig_files = []
        try:
            sig_files = sorted(p.name for p in game_dir.iterdir() if p.is_file() and p.suffix.lower() == ".sig")
        except OSError:
            pass

        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            engine_family="adv",
            adapter_name=self.name,
            engine_label=(
                f"Kirikiri2 / KrKrZ (外部解包目录: {ext_label})"
                if source_mode == "external_unpacked"
                else (
                    f"Kirikiri2 / KrKrZ (XP3 内置解密: {', '.join(decrypt_filters_used)})"
                    if decrypt_filters_used
                    else "Kirikiri2 / KrKrZ (标准未加密 XP3)"
                )
            ),
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "source_mode": source_mode,
                "external_dir": ext_label if source_mode == "external_unpacked" else None,
                "decrypt_filters": decrypt_filters_used,
                "needs_krkrextract": False,
                "has_sig_files": bool(sig_files),
                "game_exe": str(game_exe) if game_exe else "",
                "total_ks_scanned": len(ks_items),
                "total_scn_scanned": len(scn_items),
            },
            stats={
                "total_documents": len(docs),
                "database_documents": 0,
                "script_documents": len(docs),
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
        extra = opts.extra or {}
        partial = bool(extra.get("partial", False))
        loose_output = bool(extra.get("loose_output", False))

        manifest = workspace.assert_adapter_locked(self.name)
        docs = workspace.load_all_document_maps()

        outputs: List[Path] = []
        overrides: Dict[str, bytes] = {}
        updated_units = 0

        scn_json_dir = workspace.extracted_dir / "scn_json"
        scn_patched_dir = workspace.extracted_dir / "scn_json_patched"
        scn_rebuilt_dir = workspace.extracted_dir / "scn_rebuilt"
        tool_bin: Optional[Path] = None

        for doc in docs:
            if doc.doc_id not in translated_docs:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")

            fmt = str(doc.meta.get("format") or "ks")
            uid_map = translated_docs[doc.doc_id]

            if fmt == "scn":
                if tool_bin is None:
                    tool_bin = locate_tool("msg-tool")
                    if tool_bin is None:
                        raise FileNotFoundError(
                            "回封 Kirikiri PSB .scn 需要 bin/adv/msg-tool.exe，但未检测到该工具。"
                        )
                rel_path = str(doc.meta["xp3_rel_path"])
                rel_json = str(doc.meta["json_rel"])
                orig_scn_fp = workspace.unpacked_dir / Path(rel_path)
                orig_json_fp = scn_json_dir / Path(rel_json)

                entries = json.loads(orig_json_fp.read_text(encoding="utf-8-sig"))
                for u in doc.units:
                    if u.uid not in uid_map:
                        raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                    idx = int(u.meta["entry_index"])
                    entries[idx]["message"] = uid_map[u.uid]
                    updated_units += 1

                patched_json_fp = scn_patched_dir / Path(rel_json)
                patched_json_fp.parent.mkdir(parents=True, exist_ok=True)
                patched_json_fp.write_text(
                    json.dumps(entries, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                rebuilt_scn_fp = scn_rebuilt_dir / Path(rel_path)
                rebuilt_scn_fp.parent.mkdir(parents=True, exist_ok=True)
                proc = subprocess.run(
                    [str(tool_bin), "import", "-t", "kirikiri-scn", str(orig_scn_fp), str(patched_json_fp), str(rebuilt_scn_fp)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode != 0 or not rebuilt_scn_fp.is_file():
                    raise RuntimeError(f"msg-tool 回写 .scn 失败（{rel_path}）：{proc.stderr or proc.stdout}")
                new_bytes = rebuilt_scn_fp.read_bytes()
            else:
                rel_path = str(doc.meta.get("xp3_rel_path") or doc.meta["ks_rel_path"])
                source_enc = str(doc.meta.get("source_encoding") or "utf-8")
                src_fp = workspace.unpacked_dir / Path(rel_path)
                raw_bytes = src_fp.read_bytes()

                det = detect_ks_encoding(raw_bytes)
                if det is not None:
                    raw_text = det[1]
                else:
                    raw_text = raw_bytes.decode("utf-8", errors="replace")

                pairs: List[Tuple[TextUnit, str]] = []
                for u in doc.units:
                    if u.uid not in uid_map:
                        raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                    pairs.append((u, uid_map[u.uid]))

                new_text = _apply_units_to_ks(raw_text, pairs)
                updated_units += len(pairs)
                new_bytes = encode_ks_text(new_text, source_enc)

            overrides[rel_path] = new_bytes

            if loose_output:
                out_fp = workspace.patch_output_dir / Path(rel_path)
                out_fp.parent.mkdir(parents=True, exist_ok=True)
                out_fp.write_bytes(new_bytes)
                outputs.append(out_fp)

        if not loose_output:
            if not overrides:
                raise RuntimeError("没有可回封的已翻译 .ks/.scn 文档。")
            # Kirikiri's `Storages.addAutoPath("patch.xp3>")` only searches the root of patch.xp3,
            # whereas scripts in data.xp3 live under subdirectories (e.g. `scenario/main/0_1.ks`)
            # and are referenced by bare filename (`0_1.ks`). Add unique root-level aliases so both
            # bare-name and relative-path lookups hit patch.xp3.
            xp3_files_to_pack: Dict[str, bytes] = dict(overrides)
            base_counts: Dict[str, int] = {}
            for rel_p in overrides:
                bname = rel_p.rsplit("/", 1)[-1]
                base_counts[bname.lower()] = base_counts.get(bname.lower(), 0) + 1
            for rel_p, data_bytes in overrides.items():
                if "/" in rel_p:
                    bname = rel_p.rsplit("/", 1)[-1]
                    if base_counts.get(bname.lower(), 0) == 1 and bname not in xp3_files_to_pack:
                        xp3_files_to_pack[bname] = data_bytes

            dec_filters = list((manifest.adapter_meta or {}).get("decrypt_filters") or [])
            enc_filter = "xp3dec_lfsr31" if "xp3dec_lfsr31" in dec_filters else None

            patch_name = _choose_patch_xp3_name(Path(manifest.game_dir), opts.output_filename)
            out_xp3 = workspace.patch_output_dir / patch_name
            out_xp3.parent.mkdir(parents=True, exist_ok=True)
            out_xp3.write_bytes(build_xp3(xp3_files_to_pack, encrypt_filter=enc_filter))
            # Immediate self-verification
            read_xp3_index(out_xp3)
            outputs.append(out_xp3)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
