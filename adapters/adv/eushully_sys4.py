"""Pure-Python bidirectional adapter for Eushully AGE / System 4 engine (SYS4INI.BIN + .ALF + SYS4*.BIN).

Supports Eushully titles such as 天冥のコンキスタ (Tenmei no Conquista), 封緘のグラセスタ,
神採りアルケミーマイスター, 魔導巧殻, etc.:
  - S4IC / S4AC LZSS index reader (SYS4INI.BIN + APPEND*.AAI) and direct slice reader
    for uncompressed DATA*.ALF / APPEND*.ALF archives (with loose root *.BIN override).
  - SYS4 binary script parser & lossless tail-append rebuilder:
      * Decodes bitwise-NOT (byte ^ 0xFF) 4-byte-aligned CP932 strings referenced via
        (type=2, word_offset) operands in the bytecode stream.
      * Automatically merges contiguous dialogue + ruby (opcode 110 + 406 + 110) fragments
        into complete sentences for AI translation, and clears merged trailing operands to
        a shared empty string on inject without shifting a single bytecode word or jump target.
      * Appends GBK-encoded translations to the end of the string pool and shifts the
        trailing 3 index tables (tbl1/tbl2/tbl3) + header word offsets cleanly.
      * Leverages AGE.EXE native loose-file override: outputs ONLY modified *.BIN files
        directly into 05_patch_output/ (zero .ALF repacking required).
  - AGE.EXE GBK + 4GB LAA patcher (patch_eushully_exe_gbk):
      * Patches LOGFONTA lfCharSet (0x01 DEFAULT_CHARSET -> 0x86 GB2312_CHARSET),
        replaces Japanese font faces (ＭＳ ゴシック / MS UI Gothic -> 黑体 / SimHei),
        and sets IMAGE_FILE_LARGE_ADDRESS_AWARE (4GB Patch) to reduce long-battle crashes.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

S4_INDEX_MAIN_MAGIC = b"S4IC"
S4_INDEX_APPEND_MAGIC = b"S4AC"
SYS4_SCRIPT_MAGIC_PREFIX = b"SYS4"

_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")

_SKIP_STRINGS = frozenset(
    {
        "ＭＳ ゴシック",
        "ＭＳ Ｐゴシック",
        "ＭＳ 明朝",
        "ＭＳ Ｐ明朝",
        "MS UI Gothic",
        "メイリオ",
    }
)

_ASSET_EXT_RE = re.compile(r"\.(?:agf|bin|alf|wav|xwm|ogg|bmp|png|dat|ini|dll|exe)$", re.I)

_GBK_FALLBACK_MAP: Dict[str, str] = {
    "\u266a": "～",  # ♪
    "\u266b": "～",  # ♫
    "\u2665": "♥",
    "\u2661": "♡",
    "\u30fb": "·",   # ・
    "\u301c": "～",  # 〜
    "\u2014": "—",
    "\u2015": "—",
    "\u22ef": "…",
    "\u00b7": "·",
    "\u2022": "·",
}


# ---------------------------------------------------------------------------
# Eushully S4IC / S4AC LZSS decompressor & index parser
# ---------------------------------------------------------------------------

def lzss_decompress_eushully(src: bytes, unpacked_size: int) -> bytes:
    """Decompress Eushully 4096-byte ring-buffer LZSS (init pos=0xFEE, zero-filled, bit=1 literal)."""
    ring = bytearray(0x1000)
    rpos = 0xFEE
    out = bytearray()
    i = 0
    n = len(src)
    while len(out) < unpacked_size and i < n:
        flags = src[i]
        i += 1
        for bit in range(8):
            if len(out) >= unpacked_size or i >= n:
                break
            if flags & (1 << bit):
                b = src[i]
                i += 1
                out.append(b)
                ring[rpos] = b
                rpos = (rpos + 1) & 0xFFF
            else:
                if i + 1 >= n:
                    break
                b1 = src[i]
                b2 = src[i + 1]
                i += 2
                offset = b1 | ((b2 & 0xF0) << 4)
                length = (b2 & 0x0F) + 3
                for _ in range(length):
                    if len(out) >= unpacked_size:
                        break
                    c = ring[offset]
                    offset = (offset + 1) & 0xFFF
                    out.append(c)
                    ring[rpos] = c
                    rpos = (rpos + 1) & 0xFFF
    return bytes(out)


@dataclass
class AlfFileEntry:
    name: str
    archive_name: str
    offset: int
    size: int


def parse_s4_index_file(raw: bytes) -> Tuple[List[str], List[AlfFileEntry]]:
    """Parse SYS4INI.BIN (S4IC) or APPEND*.AAI (S4AC) into (archive_names, file_entries)."""
    if len(raw) < 0x120:
        raise ValueError("SYS4 索引文件过短")
    magic4 = raw[:4]
    if magic4 == S4_INDEX_MAIN_MAGIC:
        hdr_off = 0x12C
    elif magic4 == S4_INDEX_APPEND_MAGIC:
        hdr_off = 0x10C
    else:
        raise ValueError(f"不是有效的 Eushully S4IC/S4AC 索引文件：{magic4!r}")

    if hdr_off + 12 > len(raw):
        raise ValueError("SYS4 索引压缩头越界")
    unpacked_size, _u2, packed_size = struct.unpack_from("<3I", raw, hdr_off)
    if hdr_off + 12 + packed_size > len(raw):
        raise ValueError("SYS4 索引压缩数据越界")

    dec = lzss_decompress_eushully(raw[hdr_off + 12 : hdr_off + 12 + packed_size], unpacked_size)
    if len(dec) < 8:
        raise ValueError("SYS4 索引解压结果异常")

    num_arcs = struct.unpack_from("<I", dec, 0)[0]
    pos = 4
    arc_names: List[str] = []
    for _ in range(num_arcs):
        if pos + 256 > len(dec):
            raise ValueError("SYS4 封包名表越界")
        nm = dec[pos : pos + 256].split(b"\x00", 1)[0].decode("cp932", errors="replace")
        arc_names.append(nm)
        pos += 256

    if pos + 4 > len(dec):
        raise ValueError("SYS4 文件数越界")
    num_files = struct.unpack_from("<I", dec, pos)[0]
    pos += 4

    entries: List[AlfFileEntry] = []
    for _ in range(num_files):
        if pos + 80 > len(dec):
            break
        rec = dec[pos : pos + 80]
        pos += 80
        fname = rec[:64].split(b"\x00", 1)[0].decode("cp932", errors="replace")
        arc_idx, _file_idx, off, sz = struct.unpack_from("<4I", rec, 64)
        if 0 <= arc_idx < len(arc_names):
            entries.append(AlfFileEntry(name=fname, archive_name=arc_names[arc_idx], offset=off, size=sz))

    return arc_names, entries


# ---------------------------------------------------------------------------
# SYS4*.BIN script parser & lossless tail-append rebuilder
# ---------------------------------------------------------------------------

@dataclass
class Sys4BinScript:
    magic: bytes           # 8 bytes, e.g. b"SYS4482 "
    hdr_prefix: Tuple[int, ...]  # 7 u32s (hdr[0..6])
    tbl1_cnt: int
    tbl1_off: int
    tbl2_cnt: int
    tbl2_off: int
    tbl3_cnt: int
    tbl3_off: int
    code_and_strings: bytes  # bytes[0x3C : 0x3C + tbl1_off * 4]
    trailing_tables: bytes   # bytes[0x3C + tbl1_off * 4 :]


def parse_sys4_bin(raw: bytes) -> Sys4BinScript:
    """Parse a Eushully SYS4 compiled .BIN script."""
    if len(raw) < 0x3C or not raw[:4] == SYS4_SCRIPT_MAGIC_PREFIX:
        raise ValueError("不是有效的 Eushully SYS4 .BIN 脚本")
    magic = raw[:8]
    hdr = struct.unpack_from("<13I", raw, 8)
    t1_cnt, t1_off, t2_cnt, t2_off, t3_cnt, t3_off = hdr[7:13]
    payload_bytes = len(raw) - 0x3C
    if payload_bytes % 4 != 0:
        raise ValueError(f"SYS4 正文非 4 字节对齐：{payload_bytes}")
    total_words = payload_bytes // 4
    if t1_off > total_words or t2_off > total_words or t3_off + t3_cnt != total_words:
        raise ValueError(
            f"SYS4 表偏移校验失败：t1=({t1_cnt}@{t1_off}), t2=({t2_cnt}@{t2_off}), "
            f"t3=({t3_cnt}@{t3_off}), total_words={total_words}"
        )
    split_byte = 0x3C + t1_off * 4
    return Sys4BinScript(
        magic=magic,
        hdr_prefix=hdr[:7],
        tbl1_cnt=t1_cnt,
        tbl1_off=t1_off,
        tbl2_cnt=t2_cnt,
        tbl2_off=t2_off,
        tbl3_cnt=t3_cnt,
        tbl3_off=t3_off,
        code_and_strings=raw[0x3C:split_byte],
        trailing_tables=raw[split_byte:],
    )


def serialize_sys4_bin(script: Sys4BinScript) -> bytes:
    """Serialize a Sys4BinScript back to binary SYS4 .BIN bytes."""
    hdr = struct.pack(
        "<13I",
        *script.hdr_prefix,
        script.tbl1_cnt,
        script.tbl1_off,
        script.tbl2_cnt,
        script.tbl2_off,
        script.tbl3_cnt,
        script.tbl3_off,
    )
    return script.magic + hdr + script.code_and_strings + script.trailing_tables


def _encode_gbk_safe(text: str) -> bytes:
    """Always encode in GBK to match GB2312_CHARSET / CP936 rendering."""
    cleaned = text
    for src_ch, dst_ch in _GBK_FALLBACK_MAP.items():
        if src_ch in cleaned:
            cleaned = cleaned.replace(src_ch, dst_ch)
    try:
        return cleaned.encode("gbk")
    except UnicodeEncodeError:
        out = bytearray()
        for ch in cleaned:
            try:
                out.extend(ch.encode("gbk"))
            except UnicodeEncodeError:
                out.extend(b"?")
        return bytes(out)


def _encode_sys4_string_padded(text: str) -> bytes:
    """Encode string as bitwise-NOT GBK, null-terminated and padded with 0xFF to 4-byte boundary."""
    gbk = _encode_gbk_safe(text)
    inv = bytearray(b ^ 0xFF for b in gbk)
    inv.append(0xFF)  # null terminator (^ 0xFF)
    while len(inv) % 4 != 0:
        inv.append(0xFF)
    return bytes(inv)


def _decode_sys4_string_at(body: bytes, word_off: int) -> Optional[str]:
    """Decode a valid 4-byte-aligned bitwise-NOT CP932 string at word_off, or None."""
    bo = word_off * 4
    if bo < 0 or bo >= len(body):
        return None
    end = body.find(b"\xFF", bo)
    if end <= bo or end - bo > 8192:
        return None
    pad_end = ((end + 4) // 4) * 4
    if pad_end > len(body):
        return None
    if not all(b == 0xFF for b in body[end:pad_end]):
        return None
    seg = bytes(b ^ 0xFF for b in body[bo:end])
    try:
        s = seg.decode("cp932", errors="strict")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < 0x20 and ch not in ("\r", "\n", "\t") for ch in s):
        return None
    # Normalize Eushully private-use glyphs (CP932 0xF040..0xF043) to clean punctuation
    if "\ue000" in s or "\ue001" in s or "\ue002" in s or "\ue003" in s:
        s = (
            s.replace("\ue000", "…")
            .replace("\ue001\ue002\ue003", "——")
            .replace("\ue001\ue003", "——")
            .replace("\ue001", "—")
            .replace("\ue002", "—")
            .replace("\ue003", "—")
        )
    return s


def _is_false_positive_str_operand(
    words: Tuple[int, ...],
    total_words: int,
    type_idx: int,
) -> bool:
    """
    Detect bytecode collisions where an integer immediate value `2` (type=0, val=2)
    is immediately followed by the next instruction's opcode (e.g. `402`), which
    accidentally looks like a `(type=2, str_word_off=402)` string operand.
    Example seen in GSINIT.BIN and LAINIT.BIN:
      [85, 3, var_id, 0, 2]  [402, 5, var_id, 2, str_off]
                         ^type_idx  ^opcode 402 (NOT a string offset!)
    """
    if type_idx < 1 or type_idx + 1 >= total_words:
        return True
    if words[type_idx] != 2:
        return True
    next_word = words[type_idx + 1]
    # Case 1: Preceded by opcode 85 (var_set): [85, 3, var_id, 0, 2]
    if (
        type_idx >= 4
        and words[type_idx - 4] == 85
        and words[type_idx - 3] == 3
        and words[type_idx - 1] == 0
    ):
        return True
    # Case 2: Preceded by integer type tag 0 and followed by [402, 5, ...]
    if (
        words[type_idx - 1] == 0
        and next_word == 402
        and type_idx + 2 < total_words
        and words[type_idx + 2] == 5
    ):
        return True
    return False


def _is_translatable_sys4_text(s: str) -> bool:
    if not s or not s.strip():
        return False
    if s in _SKIP_STRINGS:
        return False
    if _ASSET_EXT_RE.search(s.strip()):
        return False
    return bool(_JP_CHAR_RE.search(s))


def extract_sys4_bin_items(script: Sys4BinScript) -> List[Dict[str, Any]]:
    """
    Extract translatable strings from a Sys4BinScript in execution order.
    Merges contiguous dialogue + ruby chains ([110, 0, 0, 2, w] + [406, 0, 0, 2, bw, 2, rw] + ...)
    into single coherent units while preserving exact bytecode operand indices for lossless inject.
    """
    body = script.code_and_strings
    total_words = len(body) // 4
    if total_words < 5:
        return []
    words = struct.unpack_from(f"<{total_words}I", body, 0)

    items: List[Dict[str, Any]] = []
    consumed_code_idxs: set = set()

    i = 0
    while i < total_words - 1:
        if i in consumed_code_idxs:
            i += 1
            continue

        # Pattern A: Contiguous dialogue + ruby chain starting with [110, 0, 0, 2, w]
        if (
            i + 4 < total_words
            and words[i] == 110
            and words[i + 1] == 0
            and words[i + 2] == 0
            and words[i + 3] == 2
        ):
            w0 = words[i + 4]
            if i + 5 <= w0 < total_words:
                s0 = _decode_sys4_string_at(body, w0)
                if s0 is not None:
                    parts: List[str] = [s0]
                    primary_idx = i + 4
                    clear_idxs: List[int] = []
                    consumed_code_idxs.add(i + 4)
                    cur = i + 5

                    # Absorb immediately following 406 (ruby) and 110 (continuation) opcodes
                    while cur < total_words:
                        if (
                            cur + 6 < total_words
                            and words[cur] == 406
                            and words[cur + 1] == 0
                            and words[cur + 2] == 0
                            and words[cur + 3] == 2
                            and words[cur + 5] == 2
                        ):
                            bw = words[cur + 4]
                            rw = words[cur + 6]
                            bs = _decode_sys4_string_at(body, bw) if (cur + 7 <= bw < total_words) else None
                            rs = _decode_sys4_string_at(body, rw) if (cur + 7 <= rw < total_words) else None
                            if bs is not None and rs is not None:
                                parts.append(bs)
                                clear_idxs.append(cur + 4)
                                clear_idxs.append(cur + 6)
                                consumed_code_idxs.add(cur + 4)
                                consumed_code_idxs.add(cur + 6)
                                cur += 7
                                continue
                        if (
                            cur + 4 < total_words
                            and words[cur] == 110
                            and words[cur + 1] == 0
                            and words[cur + 2] == 0
                            and words[cur + 3] == 2
                        ):
                            nw = words[cur + 4]
                            ns = _decode_sys4_string_at(body, nw) if (cur + 5 <= nw < total_words) else None
                            if ns is not None:
                                parts.append(ns)
                                clear_idxs.append(cur + 4)
                                consumed_code_idxs.add(cur + 4)
                                cur += 5
                                continue
                        break

                    merged = "".join(parts)
                    if _is_translatable_sys4_text(merged):
                        items.append(
                            {
                                "kind": "dialogue",
                                "primary_code_idx": primary_idx,
                                "clear_code_idxs": clear_idxs,
                                "orig_word_off": w0,
                                "text": merged,
                            }
                        )
                    i = cur
                    continue

        # Pattern B: Standalone ruby [406, 0, 0, 2, bw, 2, rw] not preceded by 110
        if (
            i + 6 < total_words
            and words[i] == 406
            and words[i + 1] == 0
            and words[i + 2] == 0
            and words[i + 3] == 2
            and words[i + 5] == 2
        ):
            bw = words[i + 4]
            rw = words[i + 6]
            bs = _decode_sys4_string_at(body, bw) if (i + 7 <= bw < total_words) else None
            rs = _decode_sys4_string_at(body, rw) if (i + 7 <= rw < total_words) else None
            if bs is not None and rs is not None:
                consumed_code_idxs.add(i + 4)
                consumed_code_idxs.add(i + 6)
                if _is_translatable_sys4_text(bs):
                    items.append(
                        {
                            "kind": "ruby_standalone",
                            "primary_code_idx": i + 4,
                            "clear_code_idxs": [i + 6],
                            "orig_word_off": bw,
                            "text": bs,
                        }
                    )
                i += 7
                continue

        # Pattern C: General (type=2, str_word) operand (database 402, choice, label, etc.)
        if words[i] == 2 and (i + 1) not in consumed_code_idxs:
            if not _is_false_positive_str_operand(words, total_words, i):
                w = words[i + 1]
                if i + 2 <= w < total_words:
                    s = _decode_sys4_string_at(body, w)
                    if s is not None and _is_translatable_sys4_text(s):
                        consumed_code_idxs.add(i + 1)
                        op = words[i - 3] if i >= 3 else 0
                        items.append(
                            {
                                "kind": "var_or_choice" if op == 402 else "string",
                                "primary_code_idx": i + 1,
                                "clear_code_idxs": [],
                                "orig_word_off": w,
                                "text": s,
                            }
                        )
                        i += 2
                        continue

        i += 1

    return items


_BIN_FONT_NAME_MAP: Dict[str, str] = {
    "ＭＳ ゴシック": "黑体",
    "ＭＳ Ｐゴシック": "黑体",
    "游ゴシック": "黑体",
    "メイリオ": "黑体",
    "IPA Pゴシック": "黑体",
    "ＭＳ 明朝": "宋体",
    "ＭＳ Ｐ明朝": "宋体",
    "游明朝": "宋体",
    "IPA P明朝": "宋体",
}

# Pure fullwidth symbol / placeholder strings (e.g. "？？？？", "－－－－", "●●●●")
# that are skipped by translation extraction (no kana/kanji) and would otherwise remain in
# CP932 bytes (e.g. "？" = 0x8148 -> "丠" under GBK). Re-encoding them to GBK during inject
# restores clean "？？？？" placeholders without requiring re-extraction or re-translation.
_PURE_SYMBOL_PLACEHOLDER_RE = re.compile(
    r"^[？！－―─━●○◎★☆◆◇■□▲△▼▽※＊×÷＋＝・…～：；／＼（）【】「」『』＜＞　０-９Ａ-Ｚａ-ｚ0-9A-Za-z\s\?\!\-\.\*\/\+]+$"
)


def collect_sys4_symbol_and_font_fixes(
    script: Sys4BinScript,
    skip_code_idxs: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """
    Find untranslated pure-symbol placeholders (e.g. '？？？？') and hardcoded Japanese font
    names (e.g. 'ＭＳ ゴシック' in INITCONFIG0.BIN) in a Sys4BinScript so inject() can
    re-encode them cleanly into GBK.
    """
    body = script.code_and_strings
    total_words = len(body) // 4
    if total_words < 5:
        return []
    words = struct.unpack_from(f"<{total_words}I", body, 0)
    skip = skip_code_idxs or set()
    fixes: List[Dict[str, Any]] = []

    for i in range(total_words - 1):
        if words[i] != 2:
            continue
        code_idx = i + 1
        if code_idx in skip:
            continue
        w = words[code_idx]
        if not (i + 2 <= w < total_words):
            continue
        if _is_false_positive_str_operand(words, total_words, i):
            continue
        s = _decode_sys4_string_at(body, w)
        if not s:
            continue
        if s in _BIN_FONT_NAME_MAP:
            fixes.append(
                {
                    "primary_code_idx": code_idx,
                    "clear_code_idxs": [],
                    "translated": _BIN_FONT_NAME_MAP[s],
                }
            )
            continue
        if not _PURE_SYMBOL_PLACEHOLDER_RE.match(s):
            continue
        # Only rewrite if CP932 bytes actually differ from GBK bytes (i.e. contains fullwidth SJIS symbols)
        try:
            b_sjis = s.encode("cp932")
            b_gbk = s.encode("gbk")
        except UnicodeEncodeError:
            continue
        if b_sjis != b_gbk:
            fixes.append(
                {
                    "primary_code_idx": code_idx,
                    "clear_code_idxs": [],
                    "translated": s,
                }
            )
    return fixes


def rebuild_sys4_bin_with_translations(
    script: Sys4BinScript,
    updates: List[Dict[str, Any]],
) -> Sys4BinScript:
    """
    Losslessly rebuild a Sys4BinScript by appending GBK-encoded translations to the end of
    code_and_strings, patching ONLY the exact bytecode word indices, and shifting tbl1/2/3
    header offsets by delta_words. Zero bytecode instructions or jump offsets move.
    """
    if not updates:
        return script

    buf = bytearray(script.code_and_strings)
    orig_words = len(buf) // 4
    orig_word_tuple = struct.unpack_from(f"<{orig_words}I", buf, 0)
    empty_word_off: Optional[int] = None

    def _append_str(text: str) -> int:
        word_off = len(buf) // 4
        buf.extend(_encode_sys4_string_padded(text))
        return word_off

    for upd in updates:
        primary_idx = int(upd["primary_code_idx"])
        # Safety guard: skip legacy extracted false-positive opcode collisions
        # (e.g. opcode 402 immediately following [85, 3, var_id, 0, 2]) so existing
        # translated workspaces can re-inject cleanly without re-extracting.
        if primary_idx >= 1 and _is_false_positive_str_operand(orig_word_tuple, orig_words, primary_idx - 1):
            continue
        tr_text = str(upd["translated"])
        new_word_off = _append_str(tr_text)
        struct.pack_into("<I", buf, primary_idx * 4, new_word_off)

        clear_idxs = upd.get("clear_code_idxs") or []
        if clear_idxs:
            if empty_word_off is None:
                empty_word_off = _append_str("")
            for cidx in clear_idxs:
                struct.pack_into("<I", buf, int(cidx) * 4, empty_word_off)

    delta_words = (len(buf) // 4) - orig_words
    return Sys4BinScript(
        magic=script.magic,
        hdr_prefix=script.hdr_prefix,
        tbl1_cnt=script.tbl1_cnt,
        tbl1_off=script.tbl1_off + delta_words,
        tbl2_cnt=script.tbl2_cnt,
        tbl2_off=script.tbl2_off + delta_words,
        tbl3_cnt=script.tbl3_cnt,
        tbl3_off=script.tbl3_off + delta_words,
        code_and_strings=bytes(buf),
        trailing_tables=script.trailing_tables,
    )


# ---------------------------------------------------------------------------
# AGE.EXE GBK + Font + 4GB LAA Patcher
# ---------------------------------------------------------------------------

# LOGFONTA initializer in AGE.EXE:
#   mov dword [reg+disp8], 0x01000000 (lfCharSet = DEFAULT_CHARSET 0x01)
#   [optional 0..4 scheduled bytes]
#   mov dword [reg+disp8], 0x00000000
_AGE_LOGFONT_CHARSET_RE = re.compile(
    rb"(\xC7[\x40-\x47].\x00\x00\x00)(\x01)(.{0,4}\xC7[\x40-\x47].\x00\x00\x00\x00)",
    re.DOTALL,
)

# Hardcoded SJIS lead-byte check in AGE.EXE string-width splitter:
#   cmp al, 0x81; jb ...; cmp al, 0xA0; jb is_lead; cmp al, 0xE0; jb ...
# Relax 0xA0 -> 0xFF so all GBK lead bytes (0x81..0xFE) are treated as 2-byte chars.
_AGE_SJIS_LEAD_CHECK_RE = re.compile(
    rb"(\x3C\x81\x72\x04\x3C)(\xA0)(\x72\x04\x3C\xE0\x72\x07)"
)

# Hardcoded CRT setlocale(LC_CTYPE, "jpn" / "japanese") strings used by CTextLayout
# before mbstowcs_s. Under "jpn" (CP932), GBK bytes trigger EILSEQ -> buf_size=0 ->
# __fastfail(FAST_FAIL_INVALID_ARG, 0xC0000409). Patching to "chs" switches CRT to CP936.
_AGE_LOCALE_REPLACEMENTS: List[Tuple[bytes, bytes]] = [
    (b"\x00jpn\x00", b"\x00chs\x00"),
    (b"\x00japanese\x00", b"\x00chs\x00\x00\x00\x00\x00\x00"),
]

# Halfwidth katakana (0xA0..0xDF) checks in AGE.EXE text layout & glyph renderer:
#   cmp reg, 0x20; jb ...; cmp reg, 0x7F; jb is_1byte;
#   lea eax, [reg - 0xA0] (8D 8? 60 FF FF FF); cmp ax, 0x3F (66 83 F8 3F); jbe/ja ...
# and 8-bit variant:
#   add al, 0x60 (04 60); cmp al, 0x3F (3C 3F); jbe/ja ...
# Under GBK (CP936), 0xA1..0xDF are double-byte lead bytes (covering ~90% of common Hanzi).
# Treating 0xA0..0xDF as 1-byte chars causes GetGlyphOutlineA to render '?' for them.
# Neutralizing `jbe` (76 xx -> 90 90) and forcing `ja` (77 xx -> EB xx) routes all 0x80..0xFF
# bytes to the 2-byte decoder while leaving ASCII (0x20..0x7E) and controls (0x00..0x1F) intact.
_AGE_HALFWIDTH_32_RE = re.compile(
    rb"(\x83[\xf8-\xff]\x20\x72\x05\x83[\xf8-\xff]\x7f\x72.\x8d[\x80-\x87]\x60\xff\xff\xff\x66\x83\xf8\x3f)([\x76\x77])(.)",
    re.DOTALL,
)
_AGE_HALFWIDTH_8_RE = re.compile(
    rb"((?:\x3c\x20\x72\x04\x3c\x7f\x72.|\x80[\xf8-\xff]\x20\x72\x05\x80[\xf8-\xff]\x7f\x72.\x8a[\xc0-\xc7])\x04\x60\x3c\x3f)([\x76\x77])(.)",
    re.DOTALL,
)
_AGE_HALFWIDTH_LEA8_RE = re.compile(
    rb"(\x80[\xf8-\xff]\x20\x72\x05\x80[\xf8-\xff]\x7f\x72.\x8d[\x40-\x7f]\x60\x3c\x3f)([\x76\x77])(.)",
    re.DOTALL,
)

# Unchecked FindFontIndexByName(-1) vector::at() crash in AGE.EXE glyph metrics fallback:
#   B8 00 01 00 00        mov eax, 0x100
#   66 39 45 08           cmp word ptr [ebp+8], ax
#   0F 83 <rel32>         jae <epilogue>
#   56 8B CF E8           push esi; mov ecx, edi; call FindFontIndexByName
# When FindFontIndexByName returned -1 and char_code < 0x100, falling through indexes
# m_fontNames.at(-1) and throws std::out_of_range("invalid vector<T> subscript").
# Patching `0F 83 <rel32>` -> `E9 <rel32+1> 90` (jmp epilogue; nop) prevents the crash.
_AGE_UNCHECKED_FONT_FALLBACK_RE = re.compile(
    rb"(\xB8\x00\x01\x00\x00\x66\x39\x45\x08)(\x0F\x83(.{4}))(\x56\x8B\xCF\xE8)",
    re.DOTALL,
)

# CreateWindowExA call site in AGE.EXE main window creation:
#   8D 85 <disp32>        lea eax, [ebp+disp32]   ; lpWindowName (from SYS4INI.BIN SJIS title)
#   50                    push eax
#   B8 08 00 00 00        mov eax, 8              ; WS_EX_TOPMOST
#   68 <lpClassName>      push offset "ARCGameEngine"
#   0F 45 C1              cmovne eax, ecx
#   50                    push eax                ; dwExStyle
#   FF 15 <iat>           call dword ptr [CreateWindowExA]
# Replacing the 7-byte `lea eax, [ebp+disp32]; push eax` with `push <gbk_title_va>; nop; nop`
# localizes the window title without touching SYS4INI.BIN, APPEND*.AAI matching, or save paths.
_AGE_CREATEWINDOW_TITLE_RE = re.compile(
    rb"(\x8D\x85.{4}\x50)(\xB8\x08\x00\x00\x00\x68.{4}\x0F\x45\xC1\x50\xFF\x15.{4})",
    re.DOTALL,
)

_AGE_FONT_REPLACEMENTS: List[Tuple[bytes, bytes]] = [
    ("ＭＳ ゴシック".encode("cp932") + b"\x00", "黑体".encode("gbk") + b"\x00"),
    ("ＭＳ Ｐゴシック".encode("cp932") + b"\x00", "黑体".encode("gbk") + b"\x00"),
    ("ＭＳ Ｐ明朝".encode("cp932") + b"\x00", "宋体".encode("gbk") + b"\x00"),
    ("IPA Pゴシック".encode("cp932") + b"\x00", "黑体".encode("gbk") + b"\x00"),
    ("IPA P明朝".encode("cp932") + b"\x00", "宋体".encode("gbk") + b"\x00"),
    (b"MS UI Gothic\x00", b"SimHei\x00"),
]


def patch_eushully_exe_gbk(
    exe_bytes: bytes,
    enable_laa: bool = True,
    window_title: Optional[str] = None,
) -> Tuple[bytes, Dict[str, int]]:
    """
    Patch Eushully AGE.EXE for clean Simplified Chinese GBK display + 4GB LAA:
      - CRT setlocale strings ("jpn"/"japanese" -> "chs") so CTextLayout::mbstowcs_s uses CP936
      - LOGFONTA lfCharSet: DEFAULT_CHARSET (0x01) -> GB2312_CHARSET (0x86)
      - SJIS lead-byte range (0x81..0x9F/0xE0.. -> 0x81..0xFE)
      - Hardcoded Japanese font faces -> Chinese font faces (黑体 / 宋体 / SimHei)
      - Optional CreateWindowExA lpWindowName -> GBK localized window title (preserves SYS4INI/APPEND/saves)
      - PE Characteristics: set IMAGE_FILE_LARGE_ADDRESS_AWARE (0x0020) for 4GB memory limit
    """
    buf = bytearray(exe_bytes)
    stats = {
        "logfont_patched": 0,
        "sjis_lead_patched": 0,
        "halfwidth_patched": 0,
        "font_fallback_patched": 0,
        "locale_patched": 0,
        "fonts_patched": 0,
        "title_patched": 0,
        "laa_patched": 0,
    }

    code_start = 0
    code_end = len(buf)
    pe_sections: List[Tuple[int, int, int, int, int]] = []  # (va, vsz, rptr, rsz, chars)
    img_base = 0x00400000
    has_aslr = False
    try:
        if buf[:2] == b"MZ" and len(buf) > 0x40:
            pe_off = struct.unpack_from("<I", buf, 0x3C)[0]
            if buf[pe_off : pe_off + 4] == b"PE\x00\x00":
                # 1. Optional 4GB LAA flag
                if enable_laa:
                    chars = struct.unpack_from("<H", buf, pe_off + 22)[0]
                    if not (chars & 0x0020):
                        struct.pack_into("<H", buf, pe_off + 22, chars | 0x0020)
                        stats["laa_patched"] = 1
                num_sec = struct.unpack_from("<H", buf, pe_off + 6)[0]
                opt_sz = struct.unpack_from("<H", buf, pe_off + 20)[0]
                if opt_sz >= 32 and pe_off + 24 + 32 <= len(buf):
                    img_base = struct.unpack_from("<I", buf, pe_off + 24 + 28)[0]
                if opt_sz >= 72 and pe_off + 24 + 72 <= len(buf):
                    dll_chars = struct.unpack_from("<H", buf, pe_off + 24 + 70)[0]
                    has_aslr = bool(dll_chars & 0x0040)
                sec_base = pe_off + 24 + opt_sz
                for i in range(num_sec):
                    so = sec_base + i * 40
                    if so + 40 > len(buf):
                        break
                    vsz, va, rsz, rptr = struct.unpack_from("<IIII", buf, so + 8)
                    sec_chars = struct.unpack_from("<I", buf, so + 36)[0]
                    pe_sections.append((va, vsz, rptr, rsz, sec_chars))
                if pe_sections:
                    _va0, _vsz0, rptr0, rsz0, _c0 = pe_sections[0]
                    if rptr0 + rsz0 <= len(buf):
                        code_start = rptr0
                        code_end = rptr0 + rsz0
    except Exception:
        pass

    code_slice = bytes(buf[code_start:code_end])
    for m in _AGE_LOGFONT_CHARSET_RE.finditer(code_slice):
        buf[code_start + m.start(2)] = 0x86
        stats["logfont_patched"] += 1

    for m in _AGE_SJIS_LEAD_CHECK_RE.finditer(code_slice):
        buf[code_start + m.start(2)] = 0xFF
        stats["sjis_lead_patched"] += 1

    for rx in (_AGE_HALFWIDTH_32_RE, _AGE_HALFWIDTH_8_RE, _AGE_HALFWIDTH_LEA8_RE):
        for m in rx.finditer(code_slice):
            op = m.group(2)
            pos_op = code_start + m.start(2)
            if op == b"\x76":  # jbe is_1byte -> nop; nop
                buf[pos_op : pos_op + 2] = b"\x90\x90"
            else:  # ja is_2byte -> jmp is_2byte
                buf[pos_op] = 0xEB
            stats["halfwidth_patched"] += 1

    for m in _AGE_UNCHECKED_FONT_FALLBACK_RE.finditer(code_slice):
        rel32 = struct.unpack_from("<i", m.group(3), 0)[0]
        patch_pos = code_start + m.start(2)
        buf[patch_pos : patch_pos + 6] = b"\xE9" + struct.pack("<i", rel32 + 1) + b"\x90"
        stats["font_fallback_patched"] += 1

    for src_loc, dst_loc in _AGE_LOCALE_REPLACEMENTS:
        if len(dst_loc) != len(src_loc):
            continue
        pos = 0
        while True:
            idx = buf.find(src_loc, pos)
            if idx < 0:
                break
            buf[idx : idx + len(src_loc)] = dst_loc
            stats["locale_patched"] += 1
            pos = idx + len(src_loc)

    for sjis_b, gbk_b in _AGE_FONT_REPLACEMENTS:
        if len(gbk_b) > len(sjis_b):
            continue
        repl = gbk_b.ljust(len(sjis_b), b"\x00")
        pos = 0
        while True:
            idx = buf.find(sjis_b, pos)
            if idx < 0:
                break
            buf[idx : idx + len(sjis_b)] = repl
            stats["fonts_patched"] += 1
            pos = idx + len(sjis_b)

    if window_title and not has_aslr and pe_sections:
        title_gbk = window_title.strip().encode("gbk", errors="replace")[:56] + b"\x00"
        m_cw = _AGE_CREATEWINDOW_TITLE_RE.search(code_slice)
        if m_cw is not None:
            slot_va: Optional[int] = None
            for va, _vsz, rptr, rsz, sec_chars in pe_sections[1:]:
                # Require readable, non-discardable, non-executable data section with trailing null slack
                if not (sec_chars & 0x40000000) or (sec_chars & 0x02000000) or (sec_chars & 0x20000000):
                    continue
                if rptr <= 0 or rptr + rsz > len(buf) or rsz < len(title_gbk) + 8:
                    continue
                nz = len(bytes(buf[rptr : rptr + rsz]).rstrip(b"\x00"))
                slot_off = (rptr + rsz - len(title_gbk)) & ~3
                if slot_off >= rptr + nz + 4 and slot_off + len(title_gbk) <= rptr + rsz:
                    buf[slot_off : slot_off + len(title_gbk)] = title_gbk
                    slot_va = img_base + va + (slot_off - rptr)
                    break
            if slot_va is not None:
                patch_pos = code_start + m_cw.start(1)
                buf[patch_pos : patch_pos + 7] = b"\x68" + struct.pack("<I", slot_va) + b"\x90\x90"
                stats["title_patched"] = 1

    return bytes(buf), stats


def _resolve_sys4_window_title(
    game_dir: Optional[Path],
    docs: List[DocumentIR],
    translated_docs: Dict[str, Dict[str, str]],
) -> Optional[str]:
    """
    Resolve a clean GBK-compatible Chinese window title for AGE.EXE:
      1. Read the original CP932 title from SYS4INI.BIN[0x08:0xF0].
      2. Match exact unit translation or Eushully font-sample string
         (e.g. '「天冥のコンキスタＳＡＭＰＬＥ０１２３４」' -> '天冥的征服者').
      3. Fall back to the original title if no translation is found (still re-encoded to GBK).
    """
    jp_title = ""
    if game_dir and game_dir.is_dir():
        for p in game_dir.iterdir():
            if p.is_file() and p.name.upper() == "SYS4INI.BIN":
                try:
                    raw = p.read_bytes()
                    if len(raw) >= 0x40 and raw[:4] == S4_INDEX_MAIN_MAGIC:
                        jp_title = raw[0x08:0xF0].split(b"\x00", 1)[0].decode("cp932", errors="ignore").strip()
                except Exception:
                    pass
                break
    if not jp_title:
        return None

    # Pass 1: exact match in translated docs
    for doc in docs:
        uid_map = translated_docs.get(doc.doc_id)
        if not uid_map:
            continue
        for unit in doc.units:
            if unit.source.strip() == jp_title:
                tr = (uid_map.get(unit.uid) or "").strip()
                if tr and tr != jp_title:
                    return tr

    # Pass 2: Eushully font preview string wrapper (e.g. 「<title>ＳＡＭＰＬＥ０１２３４」)
    for doc in docs:
        uid_map = translated_docs.get(doc.doc_id)
        if not uid_map:
            continue
        for unit in doc.units:
            src = unit.source.strip()
            if jp_title in src and len(src) > len(jp_title):
                idx = src.find(jp_title)
                prefix = src[:idx]
                suffix = src[idx + len(jp_title) :]
                tr = (uid_map.get(unit.uid) or "").strip()
                if tr and tr.startswith(prefix) and (not suffix or tr.endswith(suffix)):
                    end = len(tr) - len(suffix) if suffix else len(tr)
                    cand = tr[len(prefix) : end].strip()
                    if cand and len(cand) <= 40:
                        return cand

    return jp_title


# ---------------------------------------------------------------------------
# Discovery & document grouping helpers
# ---------------------------------------------------------------------------

def _collect_all_bin_sources(game_dir: Path) -> Tuple[List[str], Dict[str, Tuple[str, str, Optional[str], int, int]]]:
    """
    Collect all unique .BIN files across SYS4INI.BIN, APPEND*.AAI, and loose root *.BIN.
    Returns (index_files_found, {UPPER_NAME: (kind, orig_name, arc_name, offset, size)}).
    Loose root *.BIN overrides ALF archive entries (matching AGE.EXE runtime priority).
    """
    index_files: List[str] = []
    bin_sources: Dict[str, Tuple[str, str, Optional[str], int, int]] = {}

    sys4ini = None
    aai_files: List[Path] = []
    for p in sorted(game_dir.iterdir()):
        if not p.is_file():
            continue
        up = p.name.upper()
        if up == "SYS4INI.BIN":
            sys4ini = p
        elif up.endswith(".AAI"):
            aai_files.append(p)

    ordered_indices: List[Path] = []
    if sys4ini is not None:
        ordered_indices.append(sys4ini)
    ordered_indices.extend(aai_files)

    for idx_fp in ordered_indices:
        try:
            _arcs, entries = parse_s4_index_file(idx_fp.read_bytes())
        except Exception:
            continue
        index_files.append(idx_fp.name)
        for ent in entries:
            if ent.name.upper().endswith(".BIN"):
                bin_sources[ent.name.upper()] = ("ALF", ent.name, ent.archive_name, ent.offset, ent.size)

    for p in sorted(game_dir.iterdir()):
        if p.is_file() and p.suffix.upper() == ".BIN" and p.name.upper() != "SYS4INI.BIN":
            bin_sources[p.name.upper()] = ("LOOSE", p.name, None, 0, p.stat().st_size)

    return index_files, bin_sources


def _classify_bin_group(bin_name: str) -> Tuple[str, str]:
    """
    Classify a SYS4 .BIN filename into (doc_kind, group_key):
      - database: *INIT*.BIN grouped by functional domain
      - script: SC* / SP* grouped by append/chapter prefix, plus system_ui
    """
    up = bin_name.upper()
    m_app = re.match(r"^\$(\d+)\$(.+)$", up)
    app_id = m_app.group(1) if m_app else None
    clean = m_app.group(2) if m_app else up
    stem = Path(clean).stem

    if "INIT" in stem:
        if stem.startswith(("IT", "EQ", "WP", "AR")):
            return "database", "db_items"
        if stem.startswith(("SK", "SP", "MA", "MG")):
            return "database", "db_skills"
        if stem.startswith(("US", "ST", "CL", "CN", "CI", "CH", "UN")):
            return "database", "db_units_status"
        return "database", "db_init_misc"

    if stem.startswith("SC"):
        if app_id:
            return "script", f"sc_append_{int(app_id):02d}"
        m_num = re.match(r"^SC(\d)", stem)
        if m_num:
            return "script", f"sc_ch{m_num.group(1)}"
        return "script", "sc_misc"

    if stem.startswith("SP"):
        if app_id:
            return "script", f"sp_append_{int(app_id):02d}"
        return "script", "sp_events"

    return "script", "system_ui"


def _probe_eushully_sys4(game_dir: Path) -> Optional[Dict[str, Any]]:
    """Detect Eushully AGE / SYS4 game directory."""
    sys4ini = None
    for p in sorted(game_dir.iterdir()):
        if p.is_file() and p.name.upper() == "SYS4INI.BIN":
            sys4ini = p
            break
    if sys4ini is None:
        return None
    try:
        raw = sys4ini.read_bytes()
        if raw[:4] != S4_INDEX_MAIN_MAGIC:
            return None
        arcs, entries = parse_s4_index_file(raw)
    except Exception:
        return None
    if not arcs or not entries:
        return None
    # Verify at least one ALF archive exists in game_dir
    existing_arcs = [a for a in arcs if (game_dir / a).is_file()]
    if not existing_arcs:
        return None
    index_files, bin_sources = _collect_all_bin_sources(game_dir)
    return {
        "index_files": index_files,
        "archives": existing_arcs,
        "bin_count": len(bin_sources),
        "magic_ver": raw[:8].decode("ascii", errors="replace").strip(),
    }


# ---------------------------------------------------------------------------
# GameAdapter implementation
# ---------------------------------------------------------------------------

class EushullySys4Adapter(GameAdapter):
    """Pure-Python bidirectional adapter for Eushully AGE / System 4 engine."""

    name = "eushully_sys4"
    family = "adv"
    priority = 18

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        info = _probe_eushully_sys4(game_dir)
        if not info:
            return None
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=f"Eushully AGE / SYS4 ({info['magic_ver']}, {info['bin_count']} .BIN)",
            confidence=0.98,
            encoding="utf-8",
            details=info,
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        info = _probe_eushully_sys4(game_dir)
        if not info:
            raise FileNotFoundError(f"未在 {game_dir} 检测到有效的 Eushully SYS4INI.BIN / ALF 封包")

        index_files, bin_sources = _collect_all_bin_sources(game_dir)
        bins_cache_dir = workspace.unpacked_dir / "bins"
        bins_cache_dir.mkdir(parents=True, exist_ok=True)

        # Backup clean AGE.EXE (or main exe) to 01_unpacked/ so later re-injects have clean originals
        for exe_fp in sorted(p for p in game_dir.iterdir() if p.is_file() and p.suffix.lower() == ".exe"):
            if exe_fp.name.upper() in ("AGE.EXE",):
                try:
                    shutil.copy2(exe_fp, workspace.unpacked_dir / exe_fp.name)
                except Exception:
                    pass

        alf_handles: Dict[str, Any] = {}

        def _read_bin_bytes(src_info: Tuple[str, str, Optional[str], int, int]) -> Optional[bytes]:
            kind, orig_name, arc_name, off, sz = src_info
            if kind == "LOOSE":
                fp = game_dir / orig_name
                return fp.read_bytes() if fp.is_file() else None
            if not arc_name:
                return None
            arc_fp = game_dir / arc_name
            if not arc_fp.is_file():
                return None
            if arc_name not in alf_handles:
                alf_handles[arc_name] = open(arc_fp, "rb")
            fh = alf_handles[arc_name]
            fh.seek(off)
            return fh.read(sz)

        grouped: "OrderedDict[Tuple[str, str], Dict[str, Any]]" = OrderedDict()
        extracted_bin_count = 0

        try:
            for up_name in sorted(bin_sources.keys()):
                src_info = bin_sources[up_name]
                raw_bin = _read_bin_bytes(src_info)
                if not raw_bin or raw_bin[:4] != SYS4_SCRIPT_MAGIC_PREFIX:
                    continue
                try:
                    script = parse_sys4_bin(raw_bin)
                except Exception:
                    continue
                items = extract_sys4_bin_items(script)
                if not items:
                    if collect_sys4_symbol_and_font_fixes(script):
                        (bins_cache_dir / src_info[1]).write_bytes(raw_bin)
                    continue

                orig_name = src_info[1]
                # Cache only translatable .BIN files into 01_unpacked/bins/ (saves GBs vs copying ALFs)
                (bins_cache_dir / orig_name).write_bytes(raw_bin)
                extracted_bin_count += 1

                doc_kind, gkey = _classify_bin_group(orig_name)
                bkey = (doc_kind, gkey)
                if bkey not in grouped:
                    grouped[bkey] = {"units": [], "markers": [], "seq": 0}
                bucket = grouped[bkey]
                file_first = True

                for item in items:
                    bucket["seq"] += 1
                    uid = f"{bucket['seq']:04d}"
                    if file_first:
                        bucket["markers"].append(
                            MarkerEntry(before_uid=uid, text=f"---------- 【SYS4 :: {orig_name}】 ----------")
                        )
                        file_first = False

                    text = str(item["text"])
                    kind = str(item["kind"])
                    field_name = "dialogue" if kind == "dialogue" else "entry"
                    ctx = f"{orig_name}@W{item['primary_code_idx']}"
                    unit_meta: Dict[str, Any] = {
                        "bin_name": orig_name,
                        "kind": kind,
                        "primary_code_idx": int(item["primary_code_idx"]),
                        "clear_code_idxs": [int(x) for x in item.get("clear_code_idxs") or []],
                        "orig_word_off": int(item["orig_word_off"]),
                    }
                    bucket["units"].append(
                        TextUnit(
                            uid=uid,
                            source=text,
                            speaker=None,
                            field_name=field_name,
                            context=ctx,
                            tokens=extract_critical_tokens(text, profile="adv"),
                            meta=unit_meta,
                        )
                    )
        finally:
            for fh in alf_handles.values():
                try:
                    fh.close()
                except Exception:
                    pass

        docs: List[DocumentIR] = []
        # Emit database docs first, then script docs
        ordered_keys = sorted(grouped.keys(), key=lambda x: (0 if x[0] == "database" else 1, x[1]))
        for doc_kind, gkey in ordered_keys:
            bucket = grouped[(doc_kind, gkey)]
            if not bucket["units"]:
                continue
            rel_dir = "database" if doc_kind == "database" else "scripts"
            doc_id = gkey if gkey.startswith("db_") else f"script_{gkey}"
            docs.append(
                DocumentIR(
                    doc_id=doc_id,
                    doc_kind=doc_kind,
                    rel_txt_path=f"{rel_dir}/{gkey}.txt",
                    source_file="SYS4INI.BIN",
                    token_profile="adv",
                    encoding="utf-8",
                    units=bucket["units"],
                    markers=bucket["markers"],
                    meta={"group": gkey},
                )
            )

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
            engine_family=self.family,
            adapter_name=self.name,
            engine_label=f"Eushully AGE / SYS4 ({info['magic_ver']})",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "index_files": index_files,
                "magic_ver": info["magic_ver"],
                "extracted_bins": extracted_bin_count,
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
        bins_cache_dir = workspace.unpacked_dir / "bins"
        if not bins_cache_dir.is_dir():
            raise FileNotFoundError(f"缺少原始 .BIN 缓存目录：{bins_cache_dir}")

        docs = workspace.load_all_document_maps()
        updates_by_bin: Dict[str, List[Dict[str, Any]]] = {}

        for doc in docs:
            if doc.doc_id not in translated_docs:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                tr = uid_map[unit.uid]
                if tr == unit.source:
                    # Even when translated text equals source (e.g. 天使, 魔族, 魔王),
                    # CP932 bytes differ from GBK bytes for CJK characters, so only skip
                    # when the encoded bytes are already identical (pure ASCII).
                    try:
                        if tr.encode("gbk") == unit.source.encode("cp932"):
                            continue
                    except UnicodeEncodeError:
                        pass
                bin_name = str(unit.meta["bin_name"])
                updates_by_bin.setdefault(bin_name, []).append(
                    {
                        "primary_code_idx": int(unit.meta["primary_code_idx"]),
                        "clear_code_idxs": list(unit.meta.get("clear_code_idxs") or []),
                        "translated": tr,
                    }
                )

        out_dir = workspace.patch_output_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        prog_cb = options.progress_cb if (options is not None and callable(options.progress_cb)) else None

        # Also scan cached .BIN files (plus any uncached .BINs in game_dir/ALFs for legacy workspaces)
        # for untranslated SJIS pure-symbol placeholders (e.g. '？？？？' in INFOCH/INFOSK/INFOVO/etc.)
        # and hardcoded Japanese font names (e.g. 'ＭＳ ゴシック' in INITCONFIG0.BIN / CHECKCONFIG.BIN)
        # so they render cleanly under GBK without showing '丠丠丠丠' or '俵倣 僑傅憐償'.
        game_dir = Path(manifest.game_dir) if manifest.game_dir else None
        cached_upper = {
            p.name.upper() for p in bins_cache_dir.iterdir()
            if p.is_file() and p.suffix.upper() == ".BIN"
        }
        if game_dir and game_dir.is_dir():
            try:
                _idx_files, all_bin_sources = _collect_all_bin_sources(game_dir)
                alf_handles_inj: Dict[str, Any] = {}
                try:
                    for up_name, src_info in sorted(all_bin_sources.items()):
                        if up_name in cached_upper:
                            continue
                        kind, orig_name, arc_name, off, sz = src_info
                        raw_bin: Optional[bytes] = None
                        if kind == "LOOSE":
                            fp = game_dir / orig_name
                            if fp.is_file():
                                raw_bin = fp.read_bytes()
                        elif arc_name:
                            arc_fp = game_dir / arc_name
                            if arc_fp.is_file():
                                if arc_name not in alf_handles_inj:
                                    alf_handles_inj[arc_name] = open(arc_fp, "rb")
                                fh = alf_handles_inj[arc_name]
                                fh.seek(off)
                                raw_bin = fh.read(sz)
                        if not raw_bin or not raw_bin.startswith(SYS4_SCRIPT_MAGIC_PREFIX):
                            continue
                        try:
                            sc_probe = parse_sys4_bin(raw_bin)
                        except Exception:
                            continue
                        if collect_sys4_symbol_and_font_fixes(sc_probe):
                            (bins_cache_dir / orig_name).write_bytes(raw_bin)
                            cached_upper.add(up_name)
                finally:
                    for fh in alf_handles_inj.values():
                        try:
                            fh.close()
                        except Exception:
                            pass
            except Exception:
                pass

        all_cached_bins = sorted(
            p.name for p in bins_cache_dir.iterdir()
            if p.is_file() and p.suffix.upper() == ".BIN"
        )
        for bin_name in all_cached_bins:
            try:
                raw_bin = (bins_cache_dir / bin_name).read_bytes()
                if not raw_bin.startswith(SYS4_SCRIPT_MAGIC_PREFIX):
                    continue
                sc_probe = parse_sys4_bin(raw_bin)
            except Exception:
                continue
            existing_updates = updates_by_bin.get(bin_name, [])
            skip_idxs = {int(u["primary_code_idx"]) for u in existing_updates}
            for u in existing_updates:
                for ci in u.get("clear_code_idxs") or []:
                    skip_idxs.add(int(ci))
            extra_fixes = collect_sys4_symbol_and_font_fixes(sc_probe, skip_code_idxs=skip_idxs)
            if extra_fixes:
                updates_by_bin.setdefault(bin_name, []).extend(extra_fixes)

        outputs: List[Path] = []
        target_bins = sorted(updates_by_bin.keys())
        total_bins = len(target_bins)

        for idx, bin_name in enumerate(target_bins, start=1):
            src_fp = bins_cache_dir / bin_name
            if not src_fp.is_file():
                raise FileNotFoundError(f"缺少原始脚本缓存：{src_fp}")
            script = parse_sys4_bin(src_fp.read_bytes())
            rebuilt = rebuild_sys4_bin_with_translations(script, updates_by_bin[bin_name])
            rebuilt_bytes = serialize_sys4_bin(rebuilt)
            # Immediate self-verification
            parse_sys4_bin(rebuilt_bytes)
            out_fp = out_dir / bin_name
            out_fp.write_bytes(rebuilt_bytes)
            outputs.append(out_fp)
            if prog_cb is not None and (idx % 10 == 0 or idx == total_bins):
                try:
                    prog_cb(idx, total_bins, bin_name)
                except Exception:
                    pass

        # Patch AGE.EXE (GBK charset + Chinese fonts + window title + 4GB LAA) from clean backup if present
        exe_candidates: Dict[str, Path] = {}
        win_title = _resolve_sys4_window_title(game_dir, docs, translated_docs)
        for src_dir in (game_dir, workspace.unpacked_dir):
            if src_dir and src_dir.is_dir():
                for exe_fp in sorted(p for p in src_dir.iterdir() if p.is_file() and p.name.upper() == "AGE.EXE"):
                    exe_candidates[exe_fp.name.lower()] = exe_fp
        for exe_fp in sorted(exe_candidates.values(), key=lambda p: p.name.lower()):
            try:
                patched_exe, pstats = patch_eushully_exe_gbk(
                    exe_fp.read_bytes(),
                    enable_laa=True,
                    window_title=win_title,
                )
                if (
                    pstats["logfont_patched"] > 0
                    or pstats["locale_patched"] > 0
                    or pstats["fonts_patched"] > 0
                    or pstats["title_patched"] > 0
                    or pstats["laa_patched"] > 0
                ):
                    out_exe_fp = out_dir / exe_fp.name
                    out_exe_fp.write_bytes(patched_exe)
                    outputs.append(out_exe_fp)
            except Exception:
                continue

        # Bundle UniversalInjectorFramework (version.dll + uif_config.json) when AGE.EXE is present
        # so ALL 27 CreateFontIndirectA & EnumFontFamiliesExA calls uniformly use SimHei + GB2312_CHARSET (134).
        if exe_candidates:
            plugin_root = Path(__file__).resolve().parents[2]
            uif_dll = plugin_root / "bin" / "adv" / "UIF" / "version.dll"
            if uif_dll.is_file():
                out_dll = out_dir / "version.dll"
                shutil.copy2(uif_dll, out_dll)
                outputs.append(out_dll)
                uif_cfg = {
                    "injector": {
                        "enable": True,
                        "print_loaded_modules": False,
                    },
                    "allocate_console": False,
                    "font_manager": {
                        "enable": True,
                        "spoof_enumeration": {
                            "enable": True,
                            "filter_pitch_and_family": 0,
                            "filter_charset": 0,
                            "spoof_charset": 128,
                        },
                        "spoof_creation": {
                            "enable": True,
                            "override_face": "SimHei",
                            "override_charset": 134,
                        },
                    },
                }
                out_cfg = out_dir / "uif_config.json"
                out_cfg.write_text(json.dumps(uif_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                outputs.append(out_cfg)

        manifest.stats["last_injected_bins"] = len(target_bins)
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
