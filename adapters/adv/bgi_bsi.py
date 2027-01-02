"""
BGI / Ethornell (BurikoCompiledScriptVer1.00) + Steam ._bsi bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Works on BOTH unpacked folders AND raw Steam BGI game directories (.arc archives)
- Lossless binary ._bsi parser & serializer (byte-for-byte identity verified)
- Lossless BURIKO ARC20 reader/writer & DSC FORMAT 1.00 decompressor
- BGI bytecode instruction parser (0x140 dialogue/narration, _SelectEx choices,
  0xF6 script jumps, 0xF7 label dispatch table) for 1-to-1 speaker & scene alignment
- Supports both default per-section split view and optional H-scene merged view
  while preserving exact (bsi_section, bsi_index) coordinates in map.json for 0-error inject
"""

from __future__ import annotations

import os
import re
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from adapters.adv.bgi_arc import (
    Arc20Entry,
    decompress_dsc,
    is_arc20_file,
    is_dsc,
    list_arc20_names,
    parse_arc20,
    serialize_arc20,
)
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

BGI_MAGIC = b"BurikoCompiledScriptVer1.00\x00"

OP_PUSH_INT = 0x00000001
OP_PUSH_STR = 0x00000003
OP_STORE_CHOICE_V1 = 0x00000009
OP_CALL_FUNC = 0x0000001C
OP_JUMP_SCRIPT = 0x000000F6
OP_LABEL_DEF = 0x000000F7
OP_DISPLAY_TEXT = 0x00000140
OP_SELECT_V1 = 0x00000164

JUMP_TAG_RE = re.compile(r"^[A-Za-z0-9]+_(?:hscene|R18scene|SteamVer)\d+_[ab]$", re.IGNORECASE)
ED_MOVIE_RE = re.compile(r"^[A-Za-z0-9]+_ED\.mpg$", re.IGNORECASE)
RUBY_TAG_RE = re.compile(r"<r([^>]+)>(.*?)</?r>")
EMPHASIS_DOT_RE = re.compile(r"^[・･]+$")

# Verified execution order for AC2 H-subscripts where R18scene and hscene segments chain together.
KNOWN_H_SEQUENCES: Dict[str, Dict[str, List[str]]] = {
    "ac2_19ichika": {
        "AC2_R18scene301_a": ["AC2_R18scene301_a"],
        "AC2_R18scene302_a": ["AC2_R18scene302_a", "AC2_hscene301_a", "AC2_R18scene303_a"],
        "AC2_R18scene304_a": ["AC2_R18scene304_a", "AC2_hscene302_a", "AC2_R18scene305_a"],
        "AC2_R18scene306_a": [
            "AC2_R18scene306_a",
            "AC2_hscene303_a",
            "AC2_R18scene307_a",
            "AC2_hscene304_a",
            "AC2_R18scene308_a",
        ],
    },
    "ac2_29nana": {
        "AC2_R18scene401_a": ["AC2_R18scene401_a"],
        "AC2_R18scene402_a": ["AC2_R18scene402_a", "AC2_hscene401_a", "AC2_R18scene403_a"],
        "AC2_R18scene404_a": ["AC2_R18scene404_a", "AC2_hscene402_a", "AC2_R18scene405_a"],
        "AC2_hscene403_a": ["AC2_hscene403_a"],
        "AC2_R18scene406_a": ["AC2_R18scene406_a", "AC2_hscene404_a", "AC2_R18scene407_a"],
    },
    "ac2_39kaguya": {
        "AC2_R18scene501_a": ["AC2_R18scene501_a", "AC2_hscene501_a", "AC2_R18scene502_a"],
        "AC2_hscene502_a": ["AC2_hscene502_a", "AC2_R18scene503_a"],
        "AC2_hscene503_a": ["AC2_hscene503_a", "AC2_R18scene504_a"],
    },
}

BsiSections = List[Tuple[str, List[Tuple[str, str]]]]


@dataclass
class BgiEvent:
    kind: str  # "line" | "choice" | "jump" | "ed" | "label"
    speaker_jp: Optional[str] = None
    text_jp: str = ""
    choices_jp: Optional[List[str]] = None
    jump_script: str = ""
    jump_label: str = ""
    # Bytecode operand offsets (for native BGI tail-append pointer rewrite)
    text_operand_offset: Optional[int] = None
    speaker_operand_offset: Optional[int] = None
    raw_speaker_jp: Optional[str] = None
    choice_operand_offsets: Optional[List[int]] = None
    raw_choices_jp: Optional[List[str]] = None


@dataclass
class BsiCandidate:
    """Represents a ._bsi file either loose on disk or packed inside a BURIKO ARC20 archive."""

    name: str
    loose_path: Optional[Path] = None
    arc_path: Optional[Path] = None

    @property
    def is_packed(self) -> bool:
        return self.arc_path is not None

    @property
    def display_path(self) -> str:
        if self.arc_path is not None:
            return f"{self.arc_path}::{self.name}"
        return str(self.loose_path)


def clean_ruby_tags(text: str) -> str:
    """Strip emphasis dots and convert furigana <r ruby>base</r> to base（ruby）."""
    def _repl(match: re.Match[str]) -> str:
        ruby, main_text = match.group(1), match.group(2)
        if EMPHASIS_DOT_RE.fullmatch(ruby):
            return main_text
        return f"{main_text}（{ruby}）"

    return RUBY_TAG_RE.sub(_repl, text)


def _read_u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _read_cp932_cstring(
    data: bytes, abs_offset: int, str_start: int, encoding: str = "cp932"
) -> Optional[str]:
    if abs_offset < str_start or abs_offset >= len(data):
        return None
    end = data.find(b"\x00", abs_offset)
    if end == -1:
        end = len(data)
    raw = data[abs_offset:end]
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        return raw.decode(encoding, errors="replace")


def is_bgi_script(path: Path) -> bool:
    """Check whether path starts with the 28-byte BurikoCompiledScriptVer1.00 magic."""
    try:
        with path.open("rb") as f:
            return f.read(len(BGI_MAGIC)) == BGI_MAGIC
    except OSError:
        return False


def parse_bsi(data: bytes) -> BsiSections:
    """
    Parse a Steam multi-language ._bsi binary buffer into an ordered list of
    (section_name, [(key, value), ...]).
    Raises ValueError if the buffer is malformed or has trailing garbage.
    """
    if len(data) < 4:
        raise ValueError("._bsi 数据长度不足 4 字节")

    off = 0
    num_sec = struct.unpack_from("<I", data, off)[0]
    off += 4
    if num_sec == 0 or num_sec > 10000:
        raise ValueError(f"异常的 ._bsi 区块数：{num_sec}")

    sections: BsiSections = []
    for _ in range(num_sec):
        e = data.find(b"\x00", off)
        if e == -1:
            raise ValueError(f"._bsi 区块名缺少 NUL 终止符（offset={off}）")
        sec_name = data[off:e].decode("utf-8")
        off = e + 1
        if off + 4 > len(data):
            raise ValueError(f"._bsi 区块 '{sec_name}' 缺少条目计数")
        cnt = struct.unpack_from("<I", data, off)[0]
        off += 4
        pairs: List[Tuple[str, str]] = []
        for _ in range(cnt):
            e1 = data.find(b"\x00", off)
            if e1 == -1:
                raise ValueError(f"._bsi 区块 '{sec_name}' 键缺少 NUL 终止符")
            k = data[off:e1].decode("utf-8")
            off = e1 + 1
            e2 = data.find(b"\x00", off)
            if e2 == -1:
                raise ValueError(f"._bsi 区块 '{sec_name}' 值缺少 NUL 终止符")
            v = data[off:e2].decode("utf-8")
            off = e2 + 1
            pairs.append((k, v))
        sections.append((sec_name, pairs))

    if off != len(data):
        raise ValueError(f"._bsi 尾部存在未解析字节：{off} != {len(data)}")
    return sections


def serialize_bsi(sections: BsiSections) -> bytes:
    """Serialize ordered ._bsi sections back into exact binary format."""
    chunks: List[bytes] = [struct.pack("<I", len(sections))]
    for sec_name, pairs in sections:
        chunks.append(sec_name.encode("utf-8"))
        chunks.append(b"\x00")
        chunks.append(struct.pack("<I", len(pairs)))
        for k, v in pairs:
            chunks.append(k.encode("utf-8"))
            chunks.append(b"\x00")
            chunks.append(v.encode("utf-8"))
            chunks.append(b"\x00")
    return b"".join(chunks)


def is_valid_bsi_file(path: Path) -> bool:
    try:
        parse_bsi(path.read_bytes())
        return True
    except (OSError, ValueError, UnicodeDecodeError):
        return False


def _is_valid_bgi_table_string(
    raw_s: bytes, *, encoding: str, data: bytes, end: int
) -> bool:
    """Return True iff ``raw_s`` looks like a genuine NUL-terminated string-table entry,
    not an incidental little-endian bytecode word (e.g. ``05 00 00 00`` or ``20 00 00 00``).
    """
    if not raw_s:
        return False
    # Reject control bytes (< 0x20 except tab/LF/FF/CR) and DEL (0x7F)
    has_printable = False
    for b in raw_s:
        if b < 0x20:
            if b not in (9, 10, 12, 13):
                return False
        elif b == 0x7F:
            return False
        else:
            has_printable = True
    if not has_printable:
        return False
    # A 1-byte ASCII char followed by three NUL bytes before EOF is a 32-bit LE bytecode word
    if (
        len(raw_s) == 1
        and raw_s[0] < 0x80
        and end + 3 <= len(data)
        and data[end : end + 3] == b"\x00\x00\x00"
    ):
        return False
    try:
        text = raw_s.decode(encoding)
    except UnicodeDecodeError:
        return False
    return all(
        (ord(c) >= 0x20 and not (0xE000 <= ord(c) <= 0xF8FF)) or c in "\r\n\t\f"
        for c in text
    )


def _detect_string_table_start(
    data: bytes, code_start: int, encoding: str = "cp932"
) -> int:
    total_len = len(data)
    min_str_abs = total_len
    off = code_start
    while off + 8 <= min_str_abs:
        if _read_u32(data, off) == OP_PUSH_STR:
            rel = _read_u32(data, off + 4)
            abs_off = code_start + rel
            if off + 8 <= abs_off < min_str_abs and data[abs_off] != 0:
                end = data.find(b"\x00", abs_off)
                if end != -1 and end > abs_off:
                    if _is_valid_bgi_table_string(
                        data[abs_off:end], encoding=encoding, data=data, end=end
                    ):
                        min_str_abs = abs_off
        off += 4
    return min_str_abs


def _collect_label_table(
    data: bytes, code_start: int, str_start: int, encoding: str = "cp932"
) -> Tuple[Dict[int, List[str]], int]:
    labels_by_offset: Dict[int, List[str]] = {}
    table_start = str_start
    for off in range(code_start + 8, str_start - 12, 4):
        if _read_u32(data, off) != OP_LABEL_DEF:
            continue
        if _read_u32(data, off - 8) != OP_PUSH_STR:
            continue
        if _read_u32(data, off + 4) != OP_PUSH_INT:
            continue
        label_abs = code_start + _read_u32(data, off - 4)
        label = _read_cp932_cstring(data, label_abs, str_start, encoding=encoding)
        if not label:
            continue
        target_abs = code_start + _read_u32(data, off + 8)
        if code_start <= target_abs < str_start:
            labels_by_offset.setdefault(target_abs, []).append(label)
            entry_start = off - 8
            if entry_start < table_start:
                table_start = entry_start
    return labels_by_offset, table_start


def _extract_select_choices_with_offsets(
    data: bytes, code_start: int, str_start: int, select_op_off: int, encoding: str = "cp932"
) -> List[Tuple[int, str]]:
    """Return ordered list of ``(push_str_operand_offset, raw_choice_text)`` for a ``_SelectEx`` call."""
    choices: List[Tuple[int, str]] = []
    k = 0
    while True:
        op_off = select_op_off - (6 + 11 * k) * 4
        if op_off < code_start or op_off + 8 > len(data):
            break
        if _read_u32(data, op_off) != OP_PUSH_STR:
            break
        str_abs = code_start + _read_u32(data, op_off + 4)
        text = _read_cp932_cstring(data, str_abs, str_start, encoding=encoding)
        if not text:
            break
        choices.append((op_off + 4, text))
        k += 1
    choices.reverse()
    return choices


def _extract_select_choices(
    data: bytes, code_start: int, str_start: int, select_op_off: int, encoding: str = "cp932"
) -> List[str]:
    return [
        clean_ruby_tags(text)
        for _, text in _extract_select_choices_with_offsets(
            data, code_start, str_start, select_op_off, encoding=encoding
        )
    ]


def is_headerless_bgi_script(data: bytes, encoding: str = "cp932") -> bool:
    """Return True iff ``data`` is an early BGI v1 compiled script without the 28B magic header.

    Validates that:
    - Buffer does not start with ``BGI_MAGIC`` and has length >= 32
    - First uint32 is a valid BGI v1 bytecode prologue opcode (e.g. ``0x10``, ``0x01``, ``0x03``, ``0x7F``)
    - A valid trailing string table exists and bytecode contains at least one valid
      ``OP_PUSH_STR`` + ``OP_DISPLAY_TEXT`` (``0x140``) or BGI v1 choice store (``0x09``)
    """
    if len(data) < 32 or data.startswith(BGI_MAGIC):
        return False
    first_op = _read_u32(data, 0)
    if first_op not in (0x00000010, 0x00000001, 0x00000003, 0x0000007F):
        return False
    ss = _detect_string_table_start(data, 0, encoding=encoding)
    if ss < 16 or ss >= len(data):
        return False

    scan_end = min(ss, len(data) - 3)
    for off in range(0, scan_end, 4):
        op = _read_u32(data, off)
        if op == OP_DISPLAY_TEXT and off >= 16:
            if _read_u32(data, off - 8) == OP_PUSH_STR:
                p4 = _read_u32(data, off - 16)
                p3 = _read_u32(data, off - 12)
                if p4 == OP_PUSH_STR or (p4 == 0 and p3 == 0):
                    s = _read_cp932_cstring(data, _read_u32(data, off - 4), ss, encoding=encoding)
                    if s is not None:
                        return True
        elif (
            op == OP_PUSH_STR
            and off >= 12
            and off + 12 <= len(data)
            and off + 8 < ss
            and _read_u32(data, off + 8) == OP_STORE_CHOICE_V1
            and _read_u32(data, off - 12) == 0x04
            and _read_u32(data, off - 8) == 0x22
            and _read_u32(data, off - 4) == 0x20
        ):
            s = _read_cp932_cstring(data, _read_u32(data, off + 4), ss, encoding=encoding)
            if s:
                return True
    return False


def get_bgi_code_start(data: bytes, encoding: str = "cp932") -> int:
    """Return bytecode start offset for a headed ``BurikoCompiledScriptVer1.00`` or headerless BGI v1 script."""
    if data.startswith(BGI_MAGIC) and len(data) >= 32:
        return 28 + _read_u32(data, 28)
    if is_headerless_bgi_script(data, encoding=encoding):
        return 0
    raise ValueError("不是有效的 BurikoCompiledScriptVer1.00 或 BGI v1 编译脚本")


def parse_bgi_events(data: bytes, encoding: str = "cp932") -> List[BgiEvent]:
    """Parse BGI compiled script bytecode (headed or headerless v1) into an ordered event stream."""
    cs = get_bgi_code_start(data, encoding=encoding)
    if cs >= len(data):
        return []
    ss = _detect_string_table_start(data, cs, encoding=encoding)
    labels_by_offset, code_end = _collect_label_table(data, cs, ss, encoding=encoding)
    sorted_label_offsets = sorted(labels_by_offset.keys())
    next_lbl_idx = 0

    events: List[BgiEvent] = []
    pending_v1_choices: List[Tuple[int, str]] = []
    last_ed = False
    scan_end = min(code_end, len(data) - 3)

    def _flush_v1_choices() -> None:
        nonlocal last_ed
        if pending_v1_choices:
            events.append(
                BgiEvent(
                    kind="choice",
                    choices_jp=[clean_ruby_tags(t) for _, t in pending_v1_choices],
                    choice_operand_offsets=[op_off for op_off, _ in pending_v1_choices],
                    raw_choices_jp=[t for _, t in pending_v1_choices],
                )
            )
            pending_v1_choices.clear()
            last_ed = False

    for off in range(cs, scan_end, 4):
        while (
            next_lbl_idx < len(sorted_label_offsets)
            and sorted_label_offsets[next_lbl_idx] <= off
        ):
            lbl_off = sorted_label_offsets[next_lbl_idx]
            next_lbl_idx += 1
            for lbl in labels_by_offset[lbl_off]:
                if JUMP_TAG_RE.match(lbl):
                    events.append(BgiEvent(kind="label", jump_label=lbl))

        op = _read_u32(data, off)

        if op == OP_SELECT_V1:
            _flush_v1_choices()
            continue

        if op == OP_DISPLAY_TEXT and off >= cs + 16:
            p2 = _read_u32(data, off - 8)
            p1 = _read_u32(data, off - 4)
            if p2 != OP_PUSH_STR:
                continue
            raw_jp = _read_cp932_cstring(data, cs + p1, ss, encoding=encoding)
            if raw_jp is None:
                continue
            p4 = _read_u32(data, off - 16)
            p3 = _read_u32(data, off - 12)
            spk_jp: Optional[str] = None
            spk_op_off: Optional[int] = None
            if p4 == OP_PUSH_STR:
                spk_jp = _read_cp932_cstring(data, cs + p3, ss, encoding=encoding)
                if spk_jp is not None:
                    spk_op_off = off - 12
            elif not (p4 == 0 and p3 == 0):
                continue

            _flush_v1_choices()
            events.append(
                BgiEvent(
                    kind="line",
                    speaker_jp=clean_ruby_tags(spk_jp).strip() if spk_jp else None,
                    text_jp=raw_jp,
                    text_operand_offset=off - 4,
                    speaker_operand_offset=spk_op_off,
                    raw_speaker_jp=spk_jp,
                )
            )
            last_ed = False
            continue

        if op == OP_JUMP_SCRIPT and off >= cs + 16:
            p4 = _read_u32(data, off - 16)
            p3 = _read_u32(data, off - 12)
            p2 = _read_u32(data, off - 8)
            p1 = _read_u32(data, off - 4)
            if p4 == OP_PUSH_STR and p2 == OP_PUSH_STR:
                tgt_scr = _read_cp932_cstring(data, cs + p3, ss, encoding=encoding) or ""
                tgt_lbl = _read_cp932_cstring(data, cs + p1, ss, encoding=encoding) or ""
                if JUMP_TAG_RE.match(tgt_lbl):
                    events.append(
                        BgiEvent(kind="jump", jump_script=tgt_scr, jump_label=tgt_lbl)
                    )
                    last_ed = False
            continue

        if op == OP_PUSH_STR and off + 12 <= len(data) and off + 8 < code_end:
            s_val = _read_cp932_cstring(data, cs + _read_u32(data, off + 4), ss, encoding=encoding)
            if not s_val:
                continue
            if (
                off >= cs + 12
                and _read_u32(data, off + 8) == OP_STORE_CHOICE_V1
                and _read_u32(data, off - 12) == 0x04
                and _read_u32(data, off - 8) == 0x22
                and _read_u32(data, off - 4) == 0x20
            ):
                pending_v1_choices.append((off + 4, s_val))
                continue
            if s_val == "_SelectEx" and _read_u32(data, off + 8) == OP_CALL_FUNC:
                choice_pairs = _extract_select_choices_with_offsets(
                    data, cs, ss, off, encoding=encoding
                )
                if choice_pairs:
                    events.append(
                        BgiEvent(
                            kind="choice",
                            choices_jp=[clean_ruby_tags(t) for _, t in choice_pairs],
                            choice_operand_offsets=[op_off for op_off, _ in choice_pairs],
                            raw_choices_jp=[t for _, t in choice_pairs],
                        )
                    )
                    last_ed = False
                continue
            if ED_MOVIE_RE.match(s_val) and not last_ed:
                events.append(BgiEvent(kind="ed"))
                last_ed = True
                continue

    _flush_v1_choices()
    return events


def _scan_bgi_assets(
    game_dir: Path, max_depth: int = 3
) -> Tuple[List[BsiCandidate], Dict[str, Path], Dict[str, Tuple[Path, str]]]:
    """
    Scan game_dir up to max_depth for:
      1. Loose or ARC20-packed ._bsi files
      2. Loose BGI compiled scripts
      3. ARC20-packed entry index (entry_name_lower -> (arc_path, entry_name))
    Uses fast header-only directory scanning for .arc files so multi-GB archives cost < 5ms.
    """
    bsi_candidates: List[BsiCandidate] = []
    loose_scripts: Dict[str, Path] = {}
    arc_entries_index: Dict[str, Tuple[Path, str]] = {}

    root = game_dir.resolve()
    root_parts = len(root.parts)

    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_parts
        dirnames[:] = [
            d
            for d in dirnames
            if d
            not in (
                "01_unpacked",
                "02_extracted",
                "03_to_translate",
                "04_translated",
                "05_patch_output",
                "导出剧本",
                "UserData",
            )
        ]
        if depth >= max_depth:
            dirnames[:] = []

        for fn in sorted(filenames):
            fp = cur / fn
            fn_l = fn.lower()
            if fn_l.endswith("._bsi") or fn_l.endswith(".bsi"):
                if is_valid_bsi_file(fp):
                    bsi_candidates.append(BsiCandidate(name=fn, loose_path=fp))
            elif fn_l.endswith(".arc"):
                if is_arc20_file(fp):
                    try:
                        names = list_arc20_names(fp)
                    except (OSError, ValueError):
                        continue
                    for ent_name in names:
                        ent_l = ent_name.lower()
                        if ent_l.endswith("._bsi") or ent_l.endswith(".bsi"):
                            bsi_candidates.append(BsiCandidate(name=ent_name, arc_path=fp))
                        else:
                            arc_entries_index.setdefault(ent_l, (fp, ent_name))
            elif not fn_l.endswith(
                (".txt", ".json", ".png", ".jpg", ".ogg", ".wav", ".exe", ".dll", ".mpg", ".gdb", ".hvl")
            ):
                if is_bgi_script(fp):
                    stem_l = (fp.stem if fp.suffix else fp.name).lower()
                    loose_scripts.setdefault(stem_l, fp)

    return bsi_candidates, loose_scripts, arc_entries_index


def _choose_primary_bsi(candidates: Sequence[BsiCandidate]) -> Optional[BsiCandidate]:
    if not candidates:
        return None
    priority_names = ("sc._bsi", "jp._bsi", "tc._bsi", "en._bsi")
    for pname in priority_names:
        for c in candidates:
            if c.name.lower() == pname:
                return c
    return candidates[0]


def _load_bgi_script_bytes(
    sec_lower: str,
    loose_scripts: Dict[str, Path],
    arc_entries_index: Dict[str, Tuple[Path, str]],
    arc_cache: Dict[Path, Dict[str, bytes]],
) -> Optional[bytes]:
    """Load raw BurikoCompiledScriptVer1.00 bytes from loose file or ARC20 (+ DSC 1.00)."""
    if sec_lower in loose_scripts:
        return loose_scripts[sec_lower].read_bytes()

    if sec_lower in arc_entries_index:
        arc_path, ent_name = arc_entries_index[sec_lower]
        if arc_path not in arc_cache:
            entries = parse_arc20(arc_path.read_bytes())
            arc_cache[arc_path] = {e.name.lower(): e.data for e in entries}
        raw = arc_cache[arc_path].get(ent_name.lower())
        if raw is None:
            return None
        if is_dsc(raw):
            try:
                raw = decompress_dsc(raw)
            except (ValueError, IndexError, struct.error):
                return None
        if raw.startswith(BGI_MAGIC):
            return raw

    return None


def _safe_filename(section_name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", section_name).strip("[]")


@dataclass
class _IndexedEvent:
    kind: str
    speaker: Optional[str] = None
    bsi_section: str = ""
    bsi_index: int = -1
    bsi_key: str = ""
    raw_value: str = ""
    marker_text: str = ""
    jump_script: str = ""
    jump_label: str = ""


def _build_indexed_events(
    sec_name: str,
    pairs: List[Tuple[str, str]],
    bgi_bytes: Optional[bytes],
    name_map: Dict[str, str],
) -> List[_IndexedEvent]:
    """Align a ._bsi script section with its BGI bytecode events (if available)."""
    if bgi_bytes is not None:
        raw_events = parse_bgi_events(bgi_bytes)
        line_count = sum(1 for e in raw_events if e.kind == "line")
        if line_count == len(pairs):
            indexed: List[_IndexedEvent] = []
            idx = 0
            for ev in raw_events:
                if ev.kind == "line":
                    k, v = pairs[idx]
                    spk = name_map.get(ev.speaker_jp, ev.speaker_jp) if ev.speaker_jp else None
                    indexed.append(
                        _IndexedEvent(
                            kind="line",
                            speaker=spk,
                            bsi_section=sec_name,
                            bsi_index=idx,
                            bsi_key=k,
                            raw_value=v,
                        )
                    )
                    idx += 1
                elif ev.kind == "choice" and ev.choices_jp:
                    lines = "\n".join(f"### 【选项 {i}】 {c}" for i, c in enumerate(ev.choices_jp, 1))
                    indexed.append(_IndexedEvent(kind="marker", marker_text=lines))
                elif ev.kind == "ed":
                    indexed.append(
                        _IndexedEvent(kind="marker", marker_text="========== 【ED / 尾声】 ==========")
                    )
                elif ev.kind == "jump":
                    indexed.append(
                        _IndexedEvent(
                            kind="jump",
                            jump_script=ev.jump_script,
                            jump_label=ev.jump_label,
                        )
                    )
                elif ev.kind == "label":
                    indexed.append(_IndexedEvent(kind="label", jump_label=ev.jump_label))
            return indexed

    # Fallback: plain 1-to-1 entries without BGI bytecode alignment
    return [
        _IndexedEvent(
            kind="line",
            speaker=None,
            bsi_section=sec_name,
            bsi_index=idx,
            bsi_key=k,
            raw_value=v,
        )
        for idx, (k, v) in enumerate(pairs)
    ]


def _split_subscript_segments(events: List[_IndexedEvent]) -> Dict[str, List[_IndexedEvent]]:
    segs: Dict[str, List[_IndexedEvent]] = {}
    cur: Optional[str] = None
    for ev in events:
        if ev.kind == "label":
            cur = ev.jump_label
            segs.setdefault(cur, [])
        elif ev.kind == "jump":
            continue
        elif cur is not None:
            segs[cur].append(ev)
    return segs


def _events_to_document_ir(
    doc_id: str,
    rel_txt_path: str,
    source_file: str,
    events: List[_IndexedEvent],
    include_markers: bool,
    clean_ruby: bool,
) -> DocumentIR:
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []
    pending_markers: List[str] = []

    seq_num = 0
    for ev in events:
        if ev.kind == "marker":
            if include_markers and ev.marker_text:
                pending_markers.append(ev.marker_text)
        elif ev.kind == "line":
            seq_num += 1
            uid = f"{seq_num:04d}"
            for mt in pending_markers:
                markers.append(MarkerEntry(before_uid=uid, text=mt))
            pending_markers.clear()

            src_text = clean_ruby_tags(ev.raw_value) if clean_ruby else ev.raw_value
            units.append(
                TextUnit(
                    uid=uid,
                    source=src_text,
                    speaker=ev.speaker,
                    tokens=extract_critical_tokens(src_text, profile="adv"),
                    meta={
                        "bsi_section": ev.bsi_section,
                        "bsi_index": ev.bsi_index,
                        "bsi_key": ev.bsi_key,
                    },
                )
            )

    for mt in pending_markers:
        markers.append(MarkerEntry(before_uid=None, text=mt))

    return DocumentIR(
        doc_id=doc_id,
        doc_kind="script",
        rel_txt_path=rel_txt_path,
        source_file=source_file,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        markers=markers,
    )


class BgiBsiAdapter(GameAdapter):
    """Native zero-dependency BGI/Ethornell + ._bsi (+ ARC20/DSC 1.00) bidirectional adapter."""

    name = "bgi_bsi"
    family = "adv"
    priority = 10

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.exists():
            return None
        bsi_candidates, loose_scripts, arc_entries = _scan_bgi_assets(game_dir)
        primary_bsi = _choose_primary_bsi(bsi_candidates)
        if primary_bsi is None:
            return None

        packed = primary_bsi.is_packed
        label = (
            "BGI / Ethornell (BURIKO ARC20 + ._bsi)"
            if packed
            else "BGI / Ethornell (._bsi)"
        )
        return DetectionResult(
            adapter_name=self.name,
            engine_family="adv",
            engine_label=label,
            confidence=0.98 if (loose_scripts or packed) else 0.85,
            encoding="utf-8",
            details={
                "primary_bsi": primary_bsi.display_path,
                "packed_in_arc": packed,
                "bsi_files": [c.display_path for c in bsi_candidates],
                "loose_bgi_script_count": len(loose_scripts),
                "arc_indexed_entries": len(arc_entries),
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

        bsi_candidates, loose_scripts, arc_entries_index = _scan_bgi_assets(game_dir)
        source_arc_name: Optional[str] = None

        if opts.bsi_path:
            bsi_loose = Path(opts.bsi_path).resolve()
            if not bsi_loose.is_file():
                raise FileNotFoundError(f"指定的 ._bsi 文件不存在：{bsi_loose}")
            bsi_name = bsi_loose.name
            bsi_backup_path = workspace.unpacked_dir / bsi_name
            shutil.copy2(bsi_loose, bsi_backup_path)
        else:
            primary = _choose_primary_bsi(bsi_candidates)
            if primary is None:
                raise FileNotFoundError(f"在 {game_dir} 中未找到有效的 ._bsi 文件")
            bsi_name = primary.name
            bsi_backup_path = workspace.unpacked_dir / bsi_name
            if primary.arc_path is not None:
                # Backup original .arc into 01_unpacked/ (read-only copy) and extract target ._bsi
                source_arc_name = primary.arc_path.name
                arc_backup_path = workspace.unpacked_dir / source_arc_name
                shutil.copy2(primary.arc_path, arc_backup_path)
                arc_entries = parse_arc20(arc_backup_path.read_bytes())
                matched_bytes: Optional[bytes] = None
                for ent in arc_entries:
                    if ent.name.lower() == bsi_name.lower():
                        matched_bytes = ent.data
                        break
                if matched_bytes is None:
                    raise RuntimeError(f"在 {source_arc_name} 中未找到 {bsi_name}")
                if is_dsc(matched_bytes):
                    matched_bytes = decompress_dsc(matched_bytes)
                bsi_backup_path.write_bytes(matched_bytes)
            else:
                assert primary.loose_path is not None
                raw_bsi = primary.loose_path.read_bytes()
                if is_dsc(raw_bsi):
                    raw_bsi = decompress_dsc(raw_bsi)
                bsi_backup_path.write_bytes(raw_bsi)

        sections = parse_bsi(bsi_backup_path.read_bytes())

        # Build speaker display map from [name2] if available
        name_map: Dict[str, str] = {}
        for sec_name, pairs in sections:
            if sec_name == "[name2]":
                name_map = dict(pairs)
                break

        # Separate database sections ([...]) vs script sections
        db_sections: List[Tuple[str, List[Tuple[str, str]]]] = []
        script_sections: List[Tuple[str, List[Tuple[str, str]]]] = []
        for sec_name, pairs in sections:
            if sec_name.startswith("["):
                db_sections.append((sec_name, pairs))
            else:
                script_sections.append((sec_name, pairs))

        docs: List[DocumentIR] = []

        # 2. Extract database sections into 03_to_translate/database/
        for sec_name, pairs in db_sections:
            safe_name = _safe_filename(sec_name)
            doc_id = f"db_{safe_name}"
            rel_txt = f"database/{safe_name}.txt"
            units: List[TextUnit] = []
            for idx, (k, v) in enumerate(pairs):
                uid = f"{idx + 1:04d}"
                src_text = clean_ruby_tags(v) if opts.clean_ruby else v
                units.append(
                    TextUnit(
                        uid=uid,
                        source=src_text,
                        context=f"{sec_name} key={k}" if k != v else None,
                        tokens=extract_critical_tokens(src_text, profile="adv"),
                        meta={
                            "bsi_section": sec_name,
                            "bsi_index": idx,
                            "bsi_key": k,
                        },
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id=doc_id,
                    doc_kind="database",
                    rel_txt_path=rel_txt,
                    source_file=bsi_name,
                    token_profile="adv",
                    encoding="utf-8",
                    units=units,
                    meta={"bsi_section": sec_name},
                )
            )

        # 3. Build indexed events for all script sections (auto-decompressing ARC20+DSC if needed)
        indexed_by_sec: Dict[str, List[_IndexedEvent]] = {}
        sec_name_by_lower: Dict[str, str] = {}
        arc_cache: Dict[Path, Dict[str, bytes]] = {}
        aligned_scripts: List[str] = []

        for sec_name, pairs in script_sections:
            sec_l = sec_name.lower()
            sec_name_by_lower[sec_l] = sec_name
            bgi_bytes = _load_bgi_script_bytes(
                sec_l, loose_scripts, arc_entries_index, arc_cache
            )
            if bgi_bytes is not None:
                aligned_scripts.append(sec_l)
            indexed_by_sec[sec_name] = _build_indexed_events(
                sec_name, pairs, bgi_bytes, name_map
            )

        # 4. Optional H-scene merge view
        consumed_subscripts: set[str] = set()
        if opts.merge_h_scenes:
            sub_segs_by_lower: Dict[str, Dict[str, List[_IndexedEvent]]] = {}
            for sec_name, evs in indexed_by_sec.items():
                segs = _split_subscript_segments(evs)
                if segs:
                    sub_segs_by_lower[sec_name.lower()] = segs

            merged_by_sec: Dict[str, List[_IndexedEvent]] = {}
            consumed_lines_by_sub: Dict[str, int] = {}

            for sec_name, evs in indexed_by_sec.items():
                new_evs: List[_IndexedEvent] = []
                for ev in evs:
                    if ev.kind == "jump" and ev.jump_script:
                        tgt_l = ev.jump_script.lower()
                        if tgt_l in sub_segs_by_lower and tgt_l != sec_name.lower():
                            segs = sub_segs_by_lower[tgt_l]
                            seq_labels: List[str] = []
                            if tgt_l in KNOWN_H_SEQUENCES and ev.jump_label in KNOWN_H_SEQUENCES[tgt_l]:
                                seq_labels = KNOWN_H_SEQUENCES[tgt_l][ev.jump_label]
                            elif ev.jump_label in segs:
                                seq_labels = [ev.jump_label]

                            if seq_labels and all(lbl in segs for lbl in seq_labels):
                                new_evs.append(
                                    _IndexedEvent(
                                        kind="marker",
                                        marker_text=f"---------- 【H场景开始：{ev.jump_label}】 ----------",
                                    )
                                )
                                for lbl in seq_labels:
                                    seg_evs = segs[lbl]
                                    new_evs.extend(seg_evs)
                                    consumed_lines_by_sub[tgt_l] = consumed_lines_by_sub.get(
                                        tgt_l, 0
                                    ) + sum(1 for x in seg_evs if x.kind == "line")
                                new_evs.append(
                                    _IndexedEvent(
                                        kind="marker",
                                        marker_text=f"========== 【H场景结束：{ev.jump_label}】 ==========",
                                    )
                                )
                                continue
                    elif ev.kind == "label":
                        continue
                    new_evs.append(ev)
                merged_by_sec[sec_name] = new_evs

            for tgt_l, consumed_cnt in consumed_lines_by_sub.items():
                tgt_sec = sec_name_by_lower.get(tgt_l)
                if tgt_sec is None:
                    continue
                total_cnt = sum(1 for x in indexed_by_sec[tgt_sec] if x.kind == "line")
                if consumed_cnt == total_cnt and total_cnt > 0:
                    consumed_subscripts.add(tgt_sec)

            if consumed_subscripts:
                indexed_by_sec = merged_by_sec

        # 5. Emit script DocumentIRs
        for sec_name, _ in script_sections:
            if sec_name in consumed_subscripts:
                continue
            evs = indexed_by_sec[sec_name]
            doc_id = f"script_{_safe_filename(sec_name)}"
            rel_txt = f"scripts/{_safe_filename(sec_name)}.txt"
            doc = _events_to_document_ir(
                doc_id=doc_id,
                rel_txt_path=rel_txt,
                source_file=bsi_name,
                events=evs,
                include_markers=opts.include_markers,
                clean_ruby=opts.clean_ruby,
            )
            doc.meta["bsi_section"] = sec_name
            docs.append(doc)

        # 6. Write maps and anchored .txt files
        manifest_docs: List[Dict[str, object]] = []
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
            engine_family="adv",
            adapter_name=self.name,
            engine_label=(
                "BGI / Ethornell (BURIKO ARC20 + ._bsi)"
                if source_arc_name
                else "BGI / Ethornell (._bsi)"
            ),
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "bsi_backup_name": bsi_name,
                "source_arc_name": source_arc_name,
                "merge_h_scenes": opts.merge_h_scenes,
                "clean_ruby": opts.clean_ruby,
                "aligned_bgi_scripts": sorted(aligned_scripts),
                "consumed_subscripts": sorted(consumed_subscripts),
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
        opts = options or InjectOptions()
        manifest = workspace.assert_adapter_locked(self.name)

        bsi_backup_name = manifest.adapter_meta.get("bsi_backup_name")
        if not bsi_backup_name:
            raise RuntimeError("manifest.json 缺少 adapter_meta.bsi_backup_name")

        bsi_backup_path = workspace.unpacked_dir / str(bsi_backup_name)
        if not bsi_backup_path.is_file():
            raise FileNotFoundError(f"缺少原始只读备份：{bsi_backup_path}")

        sections = parse_bsi(bsi_backup_path.read_bytes())
        sec_lookup: Dict[str, List[Tuple[str, str]]] = {
            sec_name: list(pairs) for sec_name, pairs in sections
        }

        docs = workspace.load_all_document_maps()
        updated_count = 0
        for doc in docs:
            if doc.doc_id not in translated_docs:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                sec_name = unit.meta["bsi_section"]
                bsi_idx = int(unit.meta["bsi_index"])
                bsi_key = str(unit.meta["bsi_key"])
                target_list = sec_lookup[sec_name]
                orig_key, _ = target_list[bsi_idx]
                if orig_key != bsi_key:
                    raise RuntimeError(
                        f"回封键校验失败：{sec_name}[{bsi_idx}] 期望 {bsi_key!r}，实际 {orig_key!r}"
                    )
                target_list[bsi_idx] = (orig_key, uid_map[unit.uid])
                updated_count += 1

        rebuilt_sections: BsiSections = [
            (sec_name, sec_lookup[sec_name]) for sec_name, _ in sections
        ]
        out_bytes = serialize_bsi(rebuilt_sections)

        # Immediate self-verification: re-parse generated binary and check structural parity
        verify_sections = parse_bsi(out_bytes)
        if len(verify_sections) != len(sections):
            raise RuntimeError("回封自检失败：区块数量不一致")
        for (orig_name, orig_pairs), (new_name, new_pairs) in zip(sections, verify_sections):
            if orig_name != new_name or len(orig_pairs) != len(new_pairs):
                raise RuntimeError(f"回封自检失败：区块 {orig_name} 条目数不一致")

        out_name = opts.output_filename or str(bsi_backup_name)
        workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
        out_bsi_path = workspace.patch_output_dir / out_name
        out_bsi_path.write_bytes(out_bytes)
        outputs: List[Path] = [out_bsi_path]

        # If extracted from a BURIKO ARC20 archive (e.g., data06000.arc), also repack it!
        source_arc_name = manifest.adapter_meta.get("source_arc_name")
        if source_arc_name:
            arc_backup_path = workspace.unpacked_dir / str(source_arc_name)
            if not arc_backup_path.is_file():
                raise FileNotFoundError(f"缺少原始 .arc 备份：{arc_backup_path}")
            orig_entries = parse_arc20(arc_backup_path.read_bytes())
            new_entries: List[Arc20Entry] = []
            replaced_arc_entry = False
            for ent in orig_entries:
                if ent.name.lower() == str(bsi_backup_name).lower():
                    new_entries.append(Arc20Entry(name=ent.name, data=out_bytes, reserved=ent.reserved))
                    replaced_arc_entry = True
                else:
                    new_entries.append(ent)
            if not replaced_arc_entry:
                raise RuntimeError(f"回封 .arc 失败：未在 {source_arc_name} 中找到条目 {bsi_backup_name}")

            rebuilt_arc = serialize_arc20(new_entries)
            # Self-verify repacked .arc
            verify_arc = parse_arc20(rebuilt_arc)
            if len(verify_arc) != len(orig_entries):
                raise RuntimeError("回封 .arc 自检失败：归档条目数不一致")

            out_arc_path = workspace.patch_output_dir / str(source_arc_name)
            out_arc_path.write_bytes(rebuilt_arc)
            outputs.append(out_arc_path)

        manifest.stats["last_injected_units"] = updated_count
        manifest.stats["last_output_files"] = [str(p) for p in outputs]
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
