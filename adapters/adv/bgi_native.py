"""
Pure-Python native Japanese BGI / Ethornell adapter (BURIKO ARC20 + DSC 1.00 + bytecode).

Targets native Japanese BGI / Ethornell titles that do NOT ship Steam ``._bsi`` files
(e.g., Cabbage Soft titles such as ジュエリー・ハーツ・アカデミア ``jeweha.exe``):
- Fast header-only BURIKO ARC20 directory probing (avoids reading multi-GB CG/voice packs)
- Direct bytecode extraction from ``BurikoCompiledScriptVer1.00`` (dialogue, speaker names,
  and ``_SelectEx`` choices) with exact ``OP_PUSH_STR`` 4-byte operand offsets
- Lossless tail-append pointer-rewrite injection (zero shift of bytecode or original string table;
  supports ``partial=True`` preview builds and writes uncompressed scripts back into ARC20)
- Win32 PE GBK no-Locale-Emulator ``.exe`` patcher (``CreateFontA`` charset, ``MultiByteToWideChar`` /
  ``WideCharToMultiByte`` CP932->CP936, Shift-JIS lead-byte range relaxation, and in-place font names)
"""

from __future__ import annotations

import logging
import re
import shutil
import struct
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from adapters.adv.bgi_arc import (
    Arc20Entry,
    decompress_dsc,
    is_bgi_arc_file,
    is_dsc,
    parse_bgi_arc,
    read_bgi_arc_directory,
    serialize_bgi_arc,
)
from adapters.adv.bgi_bsi import (
    BGI_MAGIC,
    OP_PUSH_STR,
    clean_ruby_tags,
    get_bgi_code_start,
    is_headerless_bgi_script,
    parse_bgi_events,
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
from core.validator import sanitize_for_target_encoding
from core.workspace import GameWorkspace

logger = logging.getLogger(__name__)

# System/resource archive names that never hold story dialogue scripts.
_SKIP_ARC_NAMES = frozenset({"sysgrp.arc", "sysprg.arc", "system.arc"})

# Entry extensions that are clearly non-script assets (CG, audio, video, binary data).
_NON_SCRIPT_EXTS = frozenset(
    {
        ".ogg",
        ".wav",
        ".mp3",
        ".png",
        ".bmp",
        ".jpg",
        ".jpeg",
        ".tga",
        ".webp",
        ".mpg",
        ".mpeg",
        ".wmv",
        ".avi",
        ".mp4",
        ".dat",
        ".bin",
        ".gdb",
        ".hvl",
        ".txt",
        ".ini",
        ".cfg",
        ".dll",
        ".exe",
        ".ttf",
        ".otf",
        ".cur",
        ".ico",
        ".arc",
        "._bsi",
        ".bsi",
    }
)

# Max single-entry size when peeking for BGI compiled scripts (16 MiB).
_MAX_SCRIPT_ENTRY_BYTES = 16 * 1024 * 1024

_NON_GAME_EXE_RE = re.compile(
    r"^(?:unins\d*|uninstall|setup|dxsetup|vcredist|config|launcher|updater|crash).*\.exe$",
    re.IGNORECASE,
)

# BGI modern charset priority table in .rdata: [SHIFTJIS(0x80), CHINESEBIG5(0x88), GB2312(0x86), ANSI(0x00)]
_BGI_CHARSET_TABLE_SIG = struct.pack("<4I", 0x80, 0x88, 0x86, 0x00)
_BGI_CHARSET_TABLE_PATCH = struct.pack("<4I", 0x86, 0x88, 0x86, 0x00)

# Shift-JIS lead-byte range check patterns in .text (0x81..0x9F / 0xE0..0xFC -> 0x81..0xFE)
_SJIS_LEAD_AL_RE = re.compile(
    rb"\x3c\x81\x72.\x3c(\x9f)\x76.\x3c\xe0\x72.\x3c\xfc\x76",
    re.S,
)
_SJIS_LEAD_R8_RE = re.compile(
    rb"\x80([\xf8-\xff])\x81\x72.\x80\1(\x9f)\x76.\x80\1\xe0\x72.\x80\1\xfc\x76",
    re.S,
)
# MSVC x64 Shift-JIS lead-byte helper:
#   lea eax, [r32+0x60]; cmp al, 0x3f; jbe +0x13; cmp r8, 0x80; jbe +0x0e;
#   add r8, 0x03; cmp r8, 0x01; jbe +0x06; mov eax, 1; ret; xor eax, eax; ret
_SJIS_LEAD_X64_MSVC_RE = re.compile(
    rb"\x8d([\x40-\x43])\x60\x3c\x3f\x76\x13"
    rb"\x80([\xf8-\xfb])\x80\x76\x0e"
    rb"\x80([\xc0-\xc3])\x03\x80\2\x01\x76\x06"
    rb"\xb8\x01\x00\x00\x00\xc3\x33\xc0\xc3",
    re.S,
)

_JP_FONT_NAMES: Tuple[str, ...] = (
    "ＭＳ Ｐゴシック",
    "ＭＳ ゴシック",
    "ＭＳ Ｐ明朝",
    "ＭＳ 明朝",
    "MS UI Gothic",
    "MS Gothic",
    "MS Mincho",
    "メイリオ",
    "Meiryo",
    "游ゴシック",
    "Yu Gothic",
    "游明朝",
    "Yu Mincho",
)

DEFAULT_BGI_FONT_NAME = "微软雅黑"

BGI_FONT_PRESET_MAP: Dict[str, str] = {
    "ms_yahei": "微软雅黑",
    "simhei": "黑体",
    "simsun": "宋体",
    "kaiti": "楷体",
    "source_han_sans": "思源黑体",
    "source_han_serif": "思源宋体",
}


def resolve_bgi_font_name(
    font_name: Optional[str] = None,
    font_preset: Optional[str] = None,
    font_custom: Optional[str] = None,
) -> str:
    """Resolve an explicit font name or UI preset/custom into a real Chinese Windows GDI font name."""
    raw_name = str(font_name or "").strip()
    if raw_name and raw_name.lower() not in ("none", "custom"):
        return BGI_FONT_PRESET_MAP.get(raw_name.lower(), raw_name)
    preset = str(font_preset or "").strip().lower()
    custom = str(font_custom or "").strip()
    if preset == "custom":
        return custom or DEFAULT_BGI_FONT_NAME
    if preset in BGI_FONT_PRESET_MAP:
        return BGI_FONT_PRESET_MAP[preset]
    if custom:
        return custom
    return DEFAULT_BGI_FONT_NAME
_FONT_FALLBACK_CHAIN: Tuple[str, ...] = ("黑体", "SimHei")

# System archives that carry ._bp UI/font/title/prompt scripts
_SYSTEM_BP_ARCS: Tuple[str, ...] = ("system.arc", "sysprg.arc")

# 30-byte Shift-JIS vs GBK fullwidth digits lookup table ("０".."９", each NUL-terminated)
_SJIS_FULLWIDTH_DIGITS_TABLE = b"".join(
    ch.encode("cp932") + b"\x00" for ch in "０１２３４５６７８９"
)
_GBK_FULLWIDTH_DIGITS_TABLE = b"".join(
    ch.encode("gbk") + b"\x00" for ch in "０１２３４５６７８９"
)

# Standalone 2-byte Shift-JIS punctuation & geometric wait/marker C-strings -> GBK equivalents (equal 2B length)
_BP_SJIS_PUNCT_CHARS = "\u3000／「」『』（）“”【】《》‘’▼▽◆◇●○■□▲△★☆"
_BP_SJIS_PUNCT_MAP: Dict[bytes, bytes] = {
    ch.encode("cp932"): ch.encode("gbk")
    for ch in _BP_SJIS_PUNCT_CHARS
    if len(ch.encode("cp932")) == 2
    and len(ch.encode("gbk")) == 2
    and ch.encode("cp932") != ch.encode("gbk")
}

# Compound speaker-bracket format strings (e.g. "【%s】", "【%s】\n") in ._bp string tables
_BP_SPEAKER_BRACKET_MAP: Dict[str, bytes] = {
    "【": "【".encode("gbk"),  # CP932 81 79 -> GBK A1 BE
    "】": "】".encode("gbk"),  # CP932 81 7A -> GBK A1 BF
    "《": "《".encode("gbk"),  # CP932 81 73 -> GBK A1 B6 (e.g. logwnd._bp 《%s》)
    "》": "》".encode("gbk"),  # CP932 81 74 -> GBK A1 B7
}

# Built-in equal-or-shorter-length CP932 -> GBK UI label replacements for system ._bp scripts
_BP_UI_LABEL_REPLACEMENTS_BY_ENTRY: Dict[str, Dict[bytes, bytes]] = {
    "logwnd._bp": {
        "選択肢".encode("cp932"): "选项".encode("gbk"),
        "マップ画面".encode("cp932"): "地图画面".encode("gbk"),
    },
    "dstslct._bp": {
        "マップ画面".encode("cp932"): "地图画面".encode("gbk"),
    },
    "usdtwnd._bp": {
        "TG版01".encode("cp932"): "TG版01".encode("gbk"),
        "TG版02".encode("cp932"): "TG版02".encode("gbk"),
    },
    "userdata._bp": {
        "データの保存に失敗しました\n\nハードディスクの空き容量が不足している可能性があります".encode("cp932"): (
            "存档保存失败\n\n硬盘剩余空间可能不足".encode("gbk")
        ),
    },
    "title._bp": {
        "指定されたユーザーデータから異常が検出されたので読み込みを中止します".encode("cp932"): (
            "检测到指定的存档数据异常，已中止读取".encode("gbk")
        ),
    },
}

# Date/time format unit characters in ._bp templates (e.g. "%02d月%02d日%02d時%02d分", "--月--日")
_BP_DATETIME_CHAR_MAP: Dict[str, bytes] = {
    "年": "年".encode("gbk"),  # CP932 94 4E -> GBK C4 EA
    "月": "月".encode("gbk"),  # CP932 8C 8E -> GBK D4 C2
    "日": "日".encode("gbk"),  # CP932 93 FA -> GBK C8 D5
    "時": "时".encode("gbk"),  # CP932 8E 9E -> GBK CA B1
    "分": "分".encode("gbk"),  # CP932 95 AA -> GBK B7 D6
    "秒": "秒".encode("gbk"),  # CP932 95 62 -> GBK C3 EB
}
_BP_DATETIME_UNIT_RE = re.compile(r"(?:%[0-9]*d|--)[年月日時分秒]")

_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_COMMON_SYSTEM_KANJI_TERMS: Tuple[str, ...] = (
    "体験版",
    "選択肢",
    "終了",
    "設定",
    "保存",
    "読込",
    "確認",
    "画面",
    "音量",
    "文字",
    "表示",
    "速度",
    "履歴",
    "既読",
    "未読",
    "自動",
    "削除",
    "上書",
    "初期化",
    "既定",
    "標準",
)

# Target ._bp entries for system string extraction (lowercase) -> (purpose_label, mode)
# mode: "title_only" (only title / trial variants), "all_clean" (all non-debug user-facing strings)
_SYSTEM_BP_TARGETS: Dict[str, Tuple[str, str]] = {
    "ipl._bp": ("窗口标题/存档默认名", "title_only"),
    "cnfgsmpltxt2._bp": ("字体预览样本", "all_clean"),
    "usdtwnd._bp": ("窗口标题/存档默认名", "all_clean"),
    "yesnownd._bp": ("系统提示", "all_clean"),
}

_JP_OR_CJK_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")

# Debug / internal engine log strings in ._bp that should NEVER be extracted for translation
_SYSTEM_BP_DEBUG_SUBSTRINGS: Tuple[str, ...] = (
    "コモン領域",
    "環境構造体",
    "実験リソース",
    "Block :",
    "Keyword :",
    "センテンスの取得に失敗",
    "ネームプレートは存在しません",
    "ショートカット作成に必要な情報の取得に失敗",
    "無効なメッセージ",
    "循環制御",
    "プリロード対象",
    "無効な形式",
    "フォルダ名の取得に失敗",
    "データフォルダを作成",
    "インストールメディア",
    "タイトルバー",
    "何らかの要因により",
)


def _safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def _is_candidate_script_entry(entry_name: str, size: int) -> bool:
    """Quickly filter out macros (leading '_') and obvious media assets by extension/size."""
    if not entry_name or entry_name.startswith("_"):
        return False
    if size < 32 or size > _MAX_SCRIPT_ENTRY_BYTES:
        return False
    low = entry_name.lower()
    for ext in _NON_SCRIPT_EXTS:
        if low.endswith(ext):
            return False
    return True


def _try_decompress_bgi_script(raw: bytes) -> Optional[bytes]:
    """Decompress DSC 1.00 if needed and return raw bytes iff it is a headed or headerless BGI script."""
    if is_dsc(raw):
        try:
            raw = decompress_dsc(raw)
        except (ValueError, IndexError, struct.error):
            return None
    if raw.startswith(BGI_MAGIC) or is_headerless_bgi_script(raw):
        return raw
    return None


def _encode_gbk_bytes(text: str, encoding: str = "gbk", source_text: str = "") -> bytes:
    """Sanitize and encode text to GBK (or target encoding) with safe fallback."""
    cleaned = sanitize_for_target_encoding(text, encoding, source_text=source_text)
    try:
        return cleaned.encode(encoding)
    except UnicodeEncodeError:
        return cleaned.encode(encoding, errors="replace")


def _select_font_bytes_for_slot(font_name: str, max_bytes: int) -> Optional[bytes]:
    """Encode ``font_name`` in GBK if it fits ``max_bytes``; otherwise fall back to shorter Chinese fonts."""
    candidates: List[str] = [font_name]
    for fb in _FONT_FALLBACK_CHAIN:
        if fb not in candidates:
            candidates.append(fb)
    for cand in candidates:
        b = _encode_gbk_bytes(cand, encoding="gbk")
        if b and len(b) <= max_bytes:
            return b
    return None


def _select_font_bytes_utf16_for_slot(font_name: str, max_bytes: int) -> Optional[bytes]:
    """Encode ``font_name`` in UTF-16LE if it fits ``max_bytes``; otherwise fall back to shorter Chinese fonts."""
    candidates: List[str] = [font_name]
    for fb in _FONT_FALLBACK_CHAIN:
        if fb not in candidates:
            candidates.append(fb)
    for cand in candidates:
        b = cand.encode("utf-16le")
        if b and len(b) <= max_bytes:
            return b
    return None


def _is_valid_bp_string_segment(seg: bytes) -> bool:
    """Return True iff ``seg`` is a valid printable ASCII/CP932/GBK C-string segment."""
    if not seg:
        return True
    if any(b < 0x20 and b not in (9, 10, 12, 13) for b in seg):
        return False
    for enc in ("cp932", "gbk"):
        try:
            text = seg.decode(enc)
        except UnicodeDecodeError:
            continue
        if all(
            (ord(c) >= 0x20 and not (0xE000 <= ord(c) <= 0xF8FF)) or c in "\r\n\t\f"
            for c in text
        ):
            return True
    return False


def _detect_bp_string_table_start(raw_bp: bytes) -> int:
    """
    Locate the start offset of the trailing NUL-separated string table in a
    decompressed BGI ``._bp`` script by scanning backwards from EOF.

    Always returns an offset ``>= 16`` (or ``len(raw_bp)`` if shorter) so the
    leading bytecode region ``[0, str_table_start)`` is strictly isolated.
    """
    n = len(raw_bp)
    if n <= 16:
        return n
    end = n
    while end > 16 and raw_bp[end - 1] == 0:
        end -= 1
    st = end
    pos = end
    while pos > 16:
        prev_nul = raw_bp.rfind(b"\x00", 0, pos)
        seg_start = max(16, prev_nul + 1)
        seg = raw_bp[seg_start:pos]
        if seg:
            if not _is_valid_bp_string_segment(seg):
                break
            st = seg_start
        if prev_nul < 16:
            break
        pos = prev_nul
    return max(st, 16)


def patch_bp_fullwidth_digits(raw_bp: bytes) -> Tuple[bytes, int]:
    """
    Replace the 30-byte Shift-JIS fullwidth digits lookup table
    (``０``..``９`` as NUL-terminated CP932 pairs) in-place with the
    equal-length GBK fullwidth digits lookup table, strictly inside the
    trailing string table ``[str_table_start, len(raw_bp))``.

    Returns ``(patched_bytes, hit_count)``.
    """
    raw = decompress_dsc(raw_bp) if is_dsc(raw_bp) else raw_bp
    st = _detect_bp_string_table_start(raw)
    needle = _SJIS_FULLWIDTH_DIGITS_TABLE
    repl = _GBK_FULLWIDTH_DIGITS_TABLE
    buf = bytearray(raw)
    hits = 0
    pos = st
    while True:
        idx = buf.find(needle, pos)
        if idx < 0:
            break
        buf[idx : idx + len(needle)] = repl
        hits += 1
        pos = idx + len(needle)
    assert buf[:st] == raw[:st]
    return bytes(buf), hits


def patch_bp_sjis_punctuation(raw_bp: bytes) -> Tuple[bytes, int]:
    """
    Replace standalone 2-byte Shift-JIS punctuation C-strings (``\\x00<cp932_2B>\\x00``)
    such as ``\\u3000`` (``81 40``), ``／`` (``81 5e``), ``「」『』（）“”【】《》‘’``
    AND compound speaker-bracket format strings (e.g. ``【%s】``, ``【%s】\\n``)
    with their equal-length 2-byte GBK equivalents, strictly inside the trailing
    string table ``[str_table_start, len(raw_bp))``.

    Returns ``(patched_bytes, hit_count)``.
    """
    raw = decompress_dsc(raw_bp) if is_dsc(raw_bp) else raw_bp
    st = _detect_bp_string_table_start(raw)
    buf = bytearray(raw)
    orig_len = len(buf)
    hits = 0

    for old_2b, new_2b in _BP_SJIS_PUNCT_MAP.items():
        needle = old_2b + b"\x00"
        pos = st
        while True:
            idx = buf.find(needle, pos)
            if idx < 0:
                break
            if idx == st or buf[idx - 1] == 0:
                buf[idx : idx + 2] = new_2b
                hits += 1
                pos = idx + 3
            else:
                pos = idx + 1

    # Also patch compound speaker/backlog bracket format strings containing '%' + '【'/'】'/'《'/'》' (no kana)
    pos = st
    n = len(buf)
    while pos < n:
        end = buf.find(b"\x00", pos)
        if end < 0:
            end = n
        seg = bytes(buf[pos:end])
        if len(seg) > 2 and b"%" in seg:
            try:
                text = seg.decode("cp932")
            except UnicodeDecodeError:
                text = ""
            if text and any(ch in text for ch in _BP_SPEAKER_BRACKET_MAP) and not _KANA_RE.search(text):
                rebuilt = bytearray()
                changed = False
                for ch in text:
                    repl_b = _BP_SPEAKER_BRACKET_MAP.get(ch)
                    if repl_b is not None:
                        rebuilt.extend(repl_b)
                        changed = True
                    else:
                        rebuilt.extend(ch.encode("cp932"))
                if changed and len(rebuilt) == len(seg):
                    buf[pos:end] = rebuilt
                    hits += 1
        pos = end + 1

    assert len(buf) == orig_len
    assert buf[:st] == raw[:st]
    return bytes(buf), hits


def patch_bp_ui_labels(raw_bp: bytes, entry_name: str = "") -> Tuple[bytes, int]:
    """
    Replace known built-in Japanese UI label strings (such as backlog ``選択肢``/``マップ画面``
    in ``logwnd._bp``, map screen label in ``dstslct._bp``, save-error dialogs in
    ``userdata._bp``/``title._bp``, and bonus save tags in ``usdtwnd._bp``) in-place
    with equal-or-shorter-length GBK equivalents.
    """
    repl = _BP_UI_LABEL_REPLACEMENTS_BY_ENTRY.get(entry_name.lower())
    if not repl:
        raw = decompress_dsc(raw_bp) if is_dsc(raw_bp) else raw_bp
        return raw, 0
    return patch_bp_strings_inplace(raw_bp, repl)


def patch_bp_datetime_formats(raw_bp: bytes) -> Tuple[bytes, int]:
    """
    Replace CP932 date/time unit kanji (``年/月/日/時/分/秒``) with equal-length
    2-byte GBK equivalents (``年/月/日/时/分/秒``) inside ``._bp`` date/time format
    templates (such as ``No.%02d%02d %02d月%02d日``, ``%02d月%02d日%02d時%02d分``,
    ``--月--日--時--分``), strictly inside the trailing string table ``[str_table_start, len(raw_bp))``.

    Returns ``(patched_bytes, hit_count)``.
    """
    raw = decompress_dsc(raw_bp) if is_dsc(raw_bp) else raw_bp
    st = _detect_bp_string_table_start(raw)
    buf = bytearray(raw)
    orig_len = len(buf)
    hits = 0

    pos = st
    n = len(buf)
    while pos < n:
        end = buf.find(b"\x00", pos)
        if end < 0:
            end = n
        seg = bytes(buf[pos:end])
        if len(seg) >= 4:
            try:
                text = seg.decode("cp932")
            except UnicodeDecodeError:
                text = ""
            if text and not _KANA_RE.search(text) and _BP_DATETIME_UNIT_RE.search(text):
                rebuilt = bytearray()
                changed = False
                for ch in text:
                    repl_b = _BP_DATETIME_CHAR_MAP.get(ch)
                    if repl_b is not None:
                        rebuilt.extend(repl_b)
                        changed = True
                    else:
                        rebuilt.extend(ch.encode("cp932"))
                if changed and len(rebuilt) == len(seg):
                    buf[pos:end] = rebuilt
                    hits += 1
        pos = end + 1

    assert len(buf) == orig_len
    assert buf[:st] == raw[:st]
    return bytes(buf), hits


def _truncate_gbk_bytes(
    text: str, max_bytes: int, *, source_text: str = ""
) -> Tuple[bytes, bool]:
    """Encode text to GBK, safely truncating at character boundaries if it exceeds ``max_bytes``."""
    cleaned = sanitize_for_target_encoding(text, "gbk", source_text=source_text)
    full = _encode_gbk_bytes(cleaned, encoding="gbk", source_text=source_text)
    if len(full) <= max_bytes:
        return full, False
    out = bytearray()
    for ch in cleaned:
        try:
            cb = ch.encode("gbk")
        except UnicodeEncodeError:
            cb = b"?"
        if len(out) + len(cb) > max_bytes:
            break
        out.extend(cb)
    return bytes(out), True


def patch_bp_strings_inplace(
    raw_bp: bytes,
    replacements: Mapping[bytes, bytes],
) -> Tuple[bytes, int]:
    """
    Safely patch NUL-terminated strings in a BGI ``._bp`` script buffer in-place.

    - Auto-decompresses DSC 1.00 if needed.
    - Matches exact NUL-terminated C-string slots (preceded by ``\\x00`` or buffer start,
      followed by ``\\x00``) to prevent partial-suffix corruption.
    - Only overwrites when ``len(new_bytes) <= len(old_bytes)``, padding remaining bytes
      with ``\\x00`` so file length and all bytecode/string offsets remain 100% invariant.

    Returns ``(patched_bytes, hit_count)``.
    """
    raw = decompress_dsc(raw_bp) if is_dsc(raw_bp) else raw_bp
    st = _detect_bp_string_table_start(raw)
    buf = bytearray(raw)
    orig_len = len(buf)
    hits = 0

    # Longest-first order avoids any ambiguity when one string is a substring of another
    ordered = sorted(
        ((old_b.rstrip(b"\x00"), new_b.rstrip(b"\x00")) for old_b, new_b in replacements.items()),
        key=lambda kv: len(kv[0]),
        reverse=True,
    )

    for old_b, new_b in ordered:
        if not old_b or len(new_b) > len(old_b):
            continue
        needle = old_b + b"\x00"
        padded = new_b + b"\x00" * (len(old_b) - len(new_b))
        pos = st
        while True:
            idx = buf.find(needle, pos)
            if idx < 0:
                break
            # Enforce exact C-string start boundary within string table
            if idx == st or buf[idx - 1] == 0:
                buf[idx : idx + len(old_b)] = padded
                hits += 1
                pos = idx + len(needle)
            else:
                pos = idx + 1

    assert len(buf) == orig_len
    assert buf[:st] == raw[:st]
    return bytes(buf), hits


def _build_font_bp_replacements(font_name: str) -> Dict[bytes, bytes]:
    """Build ``{cp932_font_bytes: gbk_font_bytes}`` for all known Japanese font names."""
    repl: Dict[bytes, bytes] = {}
    for jp_font in _JP_FONT_NAMES:
        old_b = jp_font.encode("cp932")
        new_b = _select_font_bytes_for_slot(font_name, len(old_b))
        if new_b is not None:
            repl[old_b] = new_b
    return repl


def _iter_bp_cp932_cstrings(raw_bp: bytes) -> List[Tuple[int, bytes, str]]:
    """
    Extract printable NUL-terminated CP932 strings containing Japanese/CJK chars
    strictly from the trailing string table ``[str_table_start, len(raw_bp))``.
    """
    out: List[Tuple[int, bytes, str]] = []
    pos = _detect_bp_string_table_start(raw_bp)
    n = len(raw_bp)
    while pos < n:
        end = raw_bp.find(b"\x00", pos)
        if end < 0:
            end = n
        chunk = raw_bp[pos:end]
        if len(chunk) >= 4:
            try:
                text = chunk.decode("cp932")
            except UnicodeDecodeError:
                pos = end + 1
                continue
            if (
                _JP_OR_CJK_RE.search(text)
                and ";" not in text
                and all((ch >= " " and not ("\ue000" <= ch <= "\uf8ff")) or ch in "\r\n\t" for ch in text)
            ):
                out.append((pos, chunk, text))
        pos = end + 1
    return out


def _is_trial_edition_suffix(text: str) -> bool:
    stripped = text.lstrip("\u3000 ")
    return stripped == "体験版" or stripped.startswith("体験版")


def _split_speaker_name(raw_spk: str) -> Tuple[str, Optional[str]]:
    """Split BGI ``显示名／内部ID`` speaker string into ``(display_name, internal_suffix)``."""
    if "／" in raw_spk:
        disp, internal = raw_spk.split("／", 1)
        if disp and internal:
            return disp, internal
    return raw_spk, None


def _is_debug_or_font_bp_string(text: str) -> bool:
    if text in _JP_FONT_NAMES:
        return True
    if any(sub in text for sub in _SYSTEM_BP_DEBUG_SUBSTRINGS):
        return True
    if "%s" in text or "%d" in text or "%.8X" in text:
        return True
    return False


def _extract_system_bp_strings(
    game_dir: Path,
) -> List[Dict[str, Any]]:
    """
    Scan ``system.arc`` and ``sysprg.arc`` for translatable user-facing strings
    (window title, save default name, font preview sample, yes/no prompts).

    Returns an ordered deduplicated list of dicts:
      ``{"text": str, "max_bytes": int, "purpose": str, "locations": [[arc, entry], ...]}``
    """
    # Pass 1: collect raw strings per (arc_name, entry_name) for known target ._bp files
    raw_by_entry: Dict[Tuple[str, str], List[Tuple[int, bytes, str]]] = {}
    for arc_name in _SYSTEM_BP_ARCS:
        arc_path = game_dir / arc_name
        if not arc_path.is_file() or not is_bgi_arc_file(arc_path):
            continue
        try:
            _fmt, entries = parse_bgi_arc(arc_path.read_bytes())
        except (OSError, ValueError):
            continue
        for ent in entries:
            ent_low = ent.name.lower()
            if ent_low not in _SYSTEM_BP_TARGETS:
                continue
            try:
                dec = decompress_dsc(ent.data) if is_dsc(ent.data) else ent.data
            except (ValueError, IndexError, struct.error):
                continue
            raw_by_entry[(arc_name, ent.name)] = _iter_bp_cp932_cstrings(dec)

    # Identify the primary window title string(s) in ipl._bp:
    # 1) string immediately following 'タイトルバー', or
    # 2) strings shared with usdtwnd._bp, or
    # 3) strings sharing a >=6-char prefix with the primary title (e.g. trial edition variants).
    usdt_texts: set[str] = set()
    for (_an, en), cstrs in raw_by_entry.items():
        if en.lower() == "usdtwnd._bp":
            for _off, _b, t in cstrs:
                if not _is_debug_or_font_bp_string(t):
                    usdt_texts.add(t)

    ipl_title_seeds: List[str] = []
    for (_an, en), cstrs in raw_by_entry.items():
        if en.lower() != "ipl._bp":
            continue
        for idx, (_off, _b, t) in enumerate(cstrs):
            if t == "タイトルバー" and idx + 1 < len(cstrs):
                nxt = cstrs[idx + 1][2]
                if not _is_debug_or_font_bp_string(nxt):
                    ipl_title_seeds.append(nxt)
            elif t in usdt_texts and len(t) >= 6:
                ipl_title_seeds.append(t)
    # Fallback for early BGI v1 ipl._bp that lacks a 'タイトルバー' label
    if not ipl_title_seeds:
        for (_an, en), cstrs in raw_by_entry.items():
            if en.lower() != "ipl._bp":
                continue
            for _off, _b, t in cstrs:
                if len(t) >= 4 and not _is_debug_or_font_bp_string(t):
                    ipl_title_seeds.append(t)

    # Pass 2: deduplicate across archives/entries while preserving order and recording all locations
    collected: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for (arc_name, ent_name), cstrs in raw_by_entry.items():
        purpose, mode = _SYSTEM_BP_TARGETS[ent_name.lower()]
        for _off, raw_b, text in cstrs:
            if _is_debug_or_font_bp_string(text):
                continue
            is_title_match = any(
                text == seed or (len(seed) >= 6 and text.startswith(seed[:6]))
                for seed in ipl_title_seeds
            )
            is_trial = _is_trial_edition_suffix(text)
            if mode == "title_only":
                if not (is_title_match or is_trial):
                    continue
            else:
                # Filter out short/noisy pseudo-strings lacking kana, title match, or known system terms
                if (
                    not is_title_match
                    and not is_trial
                    and not _KANA_RE.search(text)
                    and not any(term in text for term in _COMMON_SYSTEM_KANJI_TERMS)
                ):
                    continue
            loc = [arc_name, ent_name]
            if text not in collected:
                collected[text] = {
                    "text": text,
                    "max_bytes": len(raw_b),
                    "purpose": purpose,
                    "locations": [loc],
                }
            else:
                if loc not in collected[text]["locations"]:
                    collected[text]["locations"].append(loc)
                # Keep minimum byte budget if the same string ever appears in a tighter slot
                if len(raw_b) < collected[text]["max_bytes"]:
                    collected[text]["max_bytes"] = len(raw_b)

    return list(collected.values())


def _resolve_system_arc_source(
    workspace: GameWorkspace, manifest: ProjectManifest, arc_name: str
) -> Optional[Path]:
    """Locate a clean read-only copy of ``system.arc`` / ``sysprg.arc`` for legacy & new workspaces."""
    unpacked_copy = workspace.unpacked_dir / "arcs" / arc_name
    if unpacked_copy.is_file():
        return unpacked_copy

    # Check earliest backup snapshot under 06_game_backup/ before falling back to game_dir
    backup_root = workspace.root / "06_game_backup"
    if backup_root.is_dir():
        for snap_dir in sorted(backup_root.iterdir(), key=lambda p: p.name):
            cand = snap_dir / arc_name
            if cand.is_file():
                return cand

    if manifest.game_dir:
        game_copy = Path(manifest.game_dir) / arc_name
        if game_copy.is_file():
            return game_copy
    return None


def _find_main_game_exe(game_dir: Path) -> Optional[Path]:
    """Locate the primary Win32 game executable in game_dir."""
    exes = sorted(game_dir.glob("*.exe"), key=lambda p: p.name.lower())
    if not exes:
        return None
    filtered = [p for p in exes if not _NON_GAME_EXE_RE.match(p.name)]
    candidates = filtered or exes
    # Explicit BGI engine binary name takes precedence over larger auxiliary launchers (e.g. ESS.exe)
    for cand in candidates:
        if cand.name.lower() == "bgi.exe":
            return cand
    # Prefer the largest executable (main engine binary vs tiny helper stubs)
    return max(candidates, key=lambda p: p.stat().st_size)


def _probe_native_script_arcs(
    game_dir: Path, *, max_check_per_arc: int = 8
) -> List[Dict[str, Any]]:
    """Fast header-only + selective-peek scan for BURIKO ARC20 / PackFile archives holding BGI scripts."""
    found: List[Dict[str, Any]] = []
    for arc_path in sorted(game_dir.glob("*.arc"), key=lambda p: p.name.lower()):
        if arc_path.name.lower() in _SKIP_ARC_NAMES:
            continue
        if not is_bgi_arc_file(arc_path):
            continue
        try:
            arc_fmt, data_base, dir_entries = read_bgi_arc_directory(arc_path)
        except (OSError, ValueError):
            continue

        # Skip archives that contain Steam ._bsi files (owned by bgi_bsi)
        if any(name.lower().endswith(("._bsi", ".bsi")) for name, _, _, _ in dir_entries):
            continue

        cand_entries = [
            (name, rel_off, size)
            for name, rel_off, size, _ in dir_entries
            if _is_candidate_script_entry(name, size)
        ]
        if not cand_entries:
            continue

        bgi_hits = 0
        checked = 0
        try:
            with arc_path.open("rb") as f:
                for name, rel_off, size in cand_entries:
                    if checked >= max_check_per_arc and bgi_hits == 0:
                        break
                    checked += 1
                    f.seek(data_base + rel_off)
                    head = f.read(min(size, 32))
                    is_maybe_headerless = (
                        len(head) >= 4
                        and struct.unpack_from("<I", head, 0)[0] in (0x10, 0x01, 0x03, 0x7F)
                    )
                    if not (head.startswith(BGI_MAGIC) or is_dsc(head) or is_maybe_headerless):
                        continue
                    f.seek(data_base + rel_off)
                    raw = f.read(size)
                    dec = _try_decompress_bgi_script(raw)
                    if dec is not None:
                        bgi_hits += 1
                        break
        except OSError:
            continue

        if bgi_hits > 0:
            found.append(
                {
                    "arc_name": arc_path.name,
                    "arc_format": arc_fmt,
                    "entry_count": len(dir_entries),
                    "candidate_count": len(cand_entries),
                }
            )
    return found


# ---------------------------------------------------------------------------
# Lossless tail-append pointer-rewrite patcher for BurikoCompiledScriptVer1.00
# ---------------------------------------------------------------------------


def patch_bgi_script_tail_append(
    raw_script: bytes,
    operand_edits: Sequence[Tuple[int, Union[str, bytes], str]],
    *,
    encoding: str = "gbk",
) -> bytes:
    """
    Losslessly patch a ``BurikoCompiledScriptVer1.00`` script buffer by appending
    GBK-encoded strings (or pre-assembled raw byte strings) to the tail and
    rewriting ONLY the 4-byte relative offsets immediately following
    ``OP_PUSH_STR`` (``0x00000003``).

    Args:
        raw_script: Original uncompressed BGI script bytes.
        operand_edits: Sequence of ``(push_str_operand_offset, new_text_or_bytes, source_text)``.
        encoding: Target byte encoding (default ``"gbk"``).
    """
    cs = get_bgi_code_start(raw_script)
    buf = bytearray(raw_script)
    appended_offsets: Dict[bytes, int] = {}

    for operand_off, new_text, source_text in operand_edits:
        if operand_off < cs + 4 or operand_off + 4 > len(raw_script):
            raise ValueError(
                f"OP_PUSH_STR 操作数偏移越界：operand_off=0x{operand_off:x}, cs=0x{cs:x}"
            )
        op = struct.unpack_from("<I", raw_script, operand_off - 4)[0]
        if op != OP_PUSH_STR:
            raise ValueError(
                f"偏移 0x{operand_off - 4:x} 处不是 OP_PUSH_STR(0x3)，实际为 0x{op:x}"
            )

        if isinstance(new_text, (bytes, bytearray)):
            encoded = bytes(new_text).rstrip(b"\x00") + b"\x00"
        else:
            encoded = _encode_gbk_bytes(new_text, encoding=encoding, source_text=source_text) + b"\x00"
        new_abs_off = appended_offsets.get(encoded)
        if new_abs_off is None:
            new_abs_off = len(buf)
            buf.extend(encoded)
            appended_offsets[encoded] = new_abs_off

        rel_off = new_abs_off - cs
        struct.pack_into("<I", buf, operand_off, rel_off)

    return bytes(buf)


# ---------------------------------------------------------------------------
# Win32 PE GBK no-Locale-Emulator patcher for BGI / Ethornell executables
# ---------------------------------------------------------------------------


def _recompute_pe_checksum(buf: bytearray) -> None:
    """Recompute standard Windows PE OptionalHeader CheckSum in-place."""
    if len(buf) < 0x40 or buf[:2] != b"MZ":
        return
    pe_off = struct.unpack_from("<I", buf, 0x3C)[0]
    if pe_off + 0x5C > len(buf) or buf[pe_off : pe_off + 4] != b"PE\x00\x00":
        return
    csum_off = pe_off + 24 + 64
    struct.pack_into("<I", buf, csum_off, 0)
    total = 0
    padded_len = len(buf) + (len(buf) % 2)
    view = memoryview(buf)
    limit = len(buf) - (len(buf) % 2)
    for pos in range(0, limit, 2):
        total += view[pos] | (view[pos + 1] << 8)
        total = (total & 0xFFFF) + (total >> 16)
    if len(buf) % 2:
        total += buf[-1]
        total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    checksum = (total + padded_len) & 0xFFFFFFFF
    struct.pack_into("<I", buf, csum_off, checksum)


def _parse_pe_layout(
    data: bytes,
) -> Optional[Tuple[bool, int, List[Tuple[str, int, int, int, int]], Dict[str, int]]]:
    """
    Parse a PE32 (32-bit, ``0x010B``) or PE32+ (64-bit, ``0x020B``) executable to extract:
      - ``is_pe64``: ``True`` for PE32+ (x64), ``False`` for PE32 (x86)
      - ``image_base``
      - ``sections``: list of ``(name, vaddr, vsize, raw_ptr, raw_size)``
      - ``iat_map``: ``{api_name: target}`` where ``target`` is IAT VA for PE32
        and IAT RVA for PE32+
    """
    if len(data) < 0x100 or data[:2] != b"MZ":
        return None
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return None

    _machine, num_sec = struct.unpack_from("<HH", data, pe_off + 4)
    opt_sz = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    if opt_off + opt_sz > len(data) or opt_sz < 112:
        return None
    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x010B:  # PE32 (x86)
        is_pe64 = False
        image_base = struct.unpack_from("<I", data, opt_off + 28)[0]
        imp_rva, _imp_sz = struct.unpack_from("<II", data, opt_off + 104)
        thunk_stride = 4
        thunk_fmt = "<I"
        ordinal_mask = 0x80000000
    elif magic == 0x020B:  # PE32+ (x64)
        if opt_sz < 128:
            return None
        is_pe64 = True
        image_base = struct.unpack_from("<Q", data, opt_off + 24)[0]
        imp_rva, _imp_sz = struct.unpack_from("<II", data, opt_off + 120)
        thunk_stride = 8
        thunk_fmt = "<Q"
        ordinal_mask = 1 << 63
    else:
        return None

    sec_off = opt_off + opt_sz
    sections: List[Tuple[str, int, int, int, int]] = []
    for i in range(num_sec):
        s = sec_off + i * 40
        if s + 40 > len(data):
            break
        name = data[s : s + 8].rstrip(b"\x00").decode("ascii", errors="replace")
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, s + 8)
        sections.append((name, vaddr, vsize, rptr, rsize))

    def _rva_to_off(rva: int) -> Optional[int]:
        for _n, va, vs, rp, rs in sections:
            span = max(vs, rs)
            if va <= rva < va + span:
                off = rp + (rva - va)
                if 0 <= off < len(data):
                    return off
        return None

    iat_map: Dict[str, int] = {}
    if imp_rva:
        imp_off = _rva_to_off(imp_rva)
        if imp_off is not None:
            idx = 0
            while imp_off + (idx + 1) * 20 <= len(data):
                ilt_rva, _ts, _fwd, name_rva, iat_rva = struct.unpack_from(
                    "<IIIII", data, imp_off + idx * 20
                )
                if ilt_rva == 0 and name_rva == 0 and iat_rva == 0:
                    break
                thunk_rva = ilt_rva if ilt_rva else iat_rva
                t_idx = 0
                while True:
                    t_off = _rva_to_off(thunk_rva + t_idx * thunk_stride)
                    if t_off is None or t_off + thunk_stride > len(data):
                        break
                    val = struct.unpack_from(thunk_fmt, data, t_off)[0]
                    if val == 0:
                        break
                    if not (val & ordinal_mask):
                        hn_off = _rva_to_off(int(val))
                        if hn_off is not None and hn_off + 2 < len(data):
                            nul = data.find(b"\x00", hn_off + 2)
                            if nul > hn_off + 2:
                                fn_name = data[hn_off + 2 : nul].decode("ascii", errors="replace")
                                entry_rva = iat_rva + t_idx * thunk_stride
                                iat_map[fn_name] = entry_rva if is_pe64 else (image_base + entry_rva)
                    t_idx += 1
                idx += 1

    return is_pe64, image_base, sections, iat_map


def _parse_pe32_layout(
    data: bytes,
) -> Optional[Tuple[int, List[Tuple[str, int, int, int, int]], Dict[str, int]]]:
    """Backward-compatible wrapper returning ``(image_base, sections, iat_map)`` for PE32 only."""
    res = _parse_pe_layout(data)
    if res is None or res[0]:
        return None
    return res[1], res[2], res[3]


def _find_section_info(
    sections: Sequence[Tuple[str, int, int, int, int]], names: Sequence[str]
) -> Optional[Tuple[int, int, int]]:
    """Return ``(vaddr, raw_start, raw_end)`` for the first matching section."""
    for target in names:
        for name, va, _vs, rp, rs in sections:
            if name.lower() == target.lower() and rs > 0:
                return va, rp, rp + rs
    return None


def _find_section_bounds(
    sections: Sequence[Tuple[str, int, int, int, int]], names: Sequence[str]
) -> Optional[Tuple[int, int]]:
    info = _find_section_info(sections, names)
    return (info[1], info[2]) if info is not None else None


def _find_sections_bounds(
    sections: Sequence[Tuple[str, int, int, int, int]], names: Sequence[str]
) -> List[Tuple[int, int]]:
    """Return ``[(raw_start, raw_end), ...]`` for all sections matching any name in ``names``."""
    allowed = {n.lower() for n in names}
    out: List[Tuple[int, int]] = []
    for name, _va, _vs, rp, rs in sections:
        if name.lower() in allowed and rs > 0:
            out.append((rp, rp + rs))
    return out


def _va_to_file_offset(
    image_base: int,
    sections: Sequence[Tuple[str, int, int, int, int]],
    va: int,
) -> Optional[Tuple[str, int]]:
    """Map an absolute PE32 virtual address to ``(section_name, file_offset)``."""
    rva = va - image_base
    if rva < 0:
        return None
    for name, sec_va, _vs, rp, rs in sections:
        if sec_va <= rva < sec_va + rs:
            return name, rp + (rva - sec_va)
    return None


def _find_iat_call_sites(
    buf: bytes | bytearray,
    text_bounds: Tuple[int, int],
    text_va: int,
    iat_target: int,
    is_pe64: bool,
) -> List[int]:
    """
    Locate file offsets of ``CALL [IAT]`` (``FF 15 ...``) instructions in ``.text``.
    - PE32: matches absolute VA ``FF 15 <va32>``.
    - PE32+: matches RIP-relative ``FF 15 <rel32>`` where ``text_va + (off - t_start) + 6 + rel32 == iat_rva``.
    """
    t_start, t_end = text_bounds
    sites: List[int] = []
    if not is_pe64:
        sig = b"\xff\x15" + struct.pack("<I", iat_target)
        pos = t_start
        while True:
            hit = buf.find(sig, pos, t_end)
            if hit < 0:
                break
            sites.append(hit)
            pos = hit + len(sig)
    else:
        pos = t_start
        limit = t_end - 6
        while pos <= limit:
            hit = buf.find(b"\xff\x15", pos, t_end)
            if hit < 0 or hit > limit:
                break
            rel32 = struct.unpack_from("<i", buf, hit + 2)[0]
            if text_va + (hit - t_start) + 6 + rel32 == iat_target:
                sites.append(hit)
            pos = hit + 2
    return sites


def _clipped_window_start(
    buf: bytes | bytearray,
    t_start: int,
    call_off: int,
    max_back: int,
    *,
    clip_int3: bool = False,
) -> int:
    """
    Compute backward search start before ``call_off``, clipped after any preceding
    ``FF 15`` indirect call (and optionally ``CC CC`` function padding).
    """
    win_start = max(t_start, call_off - max_back)
    prev_call = buf.rfind(b"\xff\x15", win_start, call_off)
    if prev_call >= 0:
        win_start = max(win_start, prev_call + 6)
    if clip_int3:
        prev_cc = buf.rfind(b"\xcc\xcc", win_start, call_off)
        if prev_cc >= 0:
            win_start = max(win_start, prev_cc + 2)
    return win_start


def _patch_x64_mov_imm32(
    buf: bytearray,
    win_start: int,
    win_end: int,
    old_val: int,
    new_val: int,
    patched_offsets: set[int],
) -> int:
    """
    Patch ``mov r32, old_val`` (opcodes ``0xB8..0xBF``, covering both base registers
    and REX.B ``0x41 0xB8..0xBF``) inside ``[win_start, win_end)`` to ``new_val``.
    """
    old_imm = struct.pack("<I", old_val)
    new_imm = struct.pack("<I", new_val)
    hits = 0
    pos = win_start
    while pos < win_end:
        idx = buf.find(old_imm, pos, win_end)
        if idx < 0:
            break
        op_idx = idx - 1
        if op_idx >= win_start and 0xB8 <= buf[op_idx] <= 0xBF and op_idx not in patched_offsets:
            buf[idx : idx + 4] = new_imm
            patched_offsets.add(op_idx)
            hits += 1
        pos = idx + 4
    return hits


def patch_bgi_exe_gbk(
    exe_bytes: bytes,
    *,
    font_name: str = DEFAULT_BGI_FONT_NAME,
) -> Tuple[bytes, Dict[str, Any]]:
    """
    Patch a BGI / Ethornell Win32 executable for native GBK Chinese rendering
    without Locale Emulator:
      1. ``CreateFontA`` charset (``0x80`` / ``0x01`` -> ``0x86`` ``GB2312_CHARSET``),
         handling both BGI's ``.rdata`` charset priority table ``[0x80, 0x88, 0x86, 0x00]``
         and direct ``push 0x80`` before ``CALL [CreateFontA]``.
      2. ``MultiByteToWideChar`` codepage ``932`` (``0x3A4``) -> ``936`` (``0x3A8``),
         strictly anchored to real ``CALL [MultiByteToWideChar]`` sites (including
         BGI's branchless UTF-8/SJIS selector ``and esi, 0xFA45; ...; add esi, 0x3A4``
         adjusted to ``0xFA41 + 0x3A8 = 65001`` so 3-byte UTF-8 CJK file paths keep
         working, while tightening BGI's UTF-8 auto-detectors from ``0xC2`` to ``0xE0``
         to reject 2-byte UTF-8 lead bytes that collide with GBK such as ``石头``
         ``CA AF CD B7``).
      3. ``WideCharToMultiByte`` codepage ``932`` -> ``936`` when paired with ``65001``
         right before ``CALL [WideCharToMultiByte]``.
      4. Shift-JIS lead-byte range checks (``0x81..0x9F`` / ``0xE0..0xFC`` -> ``0x81..0xFE``).
      5. In-place font face replacements (``MS Gothic`` / ``ＭＳ ゴシック`` / ``ＭＳ 明朝`` etc.
         -> ``font_name``, NUL-padded within the original byte budget).

    Returns ``(patched_bytes, report_dict)`` with hit counts and explicit reasons for any 0-hit item.
    """
    buf = bytearray(exe_bytes)
    report: Dict[str, Any] = {
        "create_font_charset": 0,
        "create_font_weight": 0,
        "create_font_width": 0,
        "mbtowc_cp932": 0,
        "utf8_2byte_disabled": 0,
        "wctomb_cp932": 0,
        "default_codepage": 0,
        "sjis_lead_byte": 0,
        "font_names": 0,
        "font_names_utf16": 0,
        "reasons": {},
    }

    layout = _parse_pe_layout(exe_bytes)
    if layout is None:
        report["reasons"]["pe_parse"] = "不是有效的 PE32/PE32+ 可执行文件，已跳过二进制补丁"
        return bytes(buf), report

    is_pe64, image_base, sections, iat_map = layout
    text_info = _find_section_info(sections, (".text", "CODE"))
    rdata_bounds = _find_section_bounds(sections, (".rdata", ".data"))
    if text_info is not None:
        text_va, t_start, t_end = text_info
    else:
        text_va, t_start, t_end = 0, 0, len(buf)
    r_start, r_end = rdata_bounds if rdata_bounds else (0, len(buf))

    # ------------------------------------------------------------------
    # 1. CreateFontA charset (0x80 / 0x01 -> 0x86 GB2312_CHARSET)
    # ------------------------------------------------------------------
    cf_iat = iat_map.get("CreateFontA")
    if cf_iat is None:
        report["reasons"]["create_font_charset"] = "PE 导入表中未找到 CreateFontA"
    else:
        if not is_pe64:
            # 1a. Direct `push 0x80` (68 80 00 00 00) within 64B before CALL [CreateFontA]
            for hit in _find_iat_call_sites(buf, (t_start, t_end), text_va, cf_iat, False):
                win_start = max(t_start, hit - 64)
                push80 = buf.find(b"\x68\x80\x00\x00\x00", win_start, hit)
                if push80 >= 0:
                    buf[push80 + 1] = 0x86
                    report["create_font_charset"] += 1

        # 1b. Modern BGI charset priority table [0x80, 0x88, 0x86, 0x00] in .rdata
        #     (queried by the helper called right before CreateFontA/W on both x86 & x64)
        pos = r_start
        while True:
            hit = buf.find(_BGI_CHARSET_TABLE_SIG, pos, r_end)
            if hit < 0:
                break
            buf[hit : hit + len(_BGI_CHARSET_TABLE_PATCH)] = _BGI_CHARSET_TABLE_PATCH
            report["create_font_charset"] += 1
            pos = hit + len(_BGI_CHARSET_TABLE_PATCH)

        if report["create_font_charset"] == 0:
            report["reasons"]["create_font_charset"] = (
                "已定位 CreateFontA 导入，但调用点未出现直接 push 0x80 或标准 BGI 字符集优先级表"
            )

    # ------------------------------------------------------------------
    # 1c. CreateFontW default FW_THIN (100) -> FW_NORMAL (400)
    #     Avoids Microsoft YaHei being mapped to Microsoft YaHei Light.
    # ------------------------------------------------------------------
    cfw_iat = iat_map.get("CreateFontW")
    if cfw_iat is None:
        report["reasons"]["create_font_weight"] = "PE 导入表中未找到 CreateFontW"
    else:
        cfw_sites = _find_iat_call_sites(buf, (t_start, t_end), text_va, cfw_iat, is_pe64)
        if not is_pe64:
            fw_sig = b"\xb8\x64\x00\x00\x00\x0f\x45"  # mov eax, 100; cmovne ...
            fw_patch = b"\xb8\x90\x01\x00\x00"  # mov eax, 400 (FW_NORMAL)
            for hit in cfw_sites:
                win_start = max(t_start, hit - 64)
                fw_idx = buf.find(fw_sig, win_start, hit)
                if fw_idx >= 0:
                    buf[fw_idx : fw_idx + len(fw_patch)] = fw_patch
                    report["create_font_weight"] += 1
                # 1d. Force CreateFontW cWidth = 0 (natural aspect ratio) so proportional /
                #     tall-leading Chinese fonts like Microsoft YaHei are not flattened by
                #     BGI's hardcoded `cWidth = cHeight / 2` (designed for MS Gothic).
                # Pattern A (12B right before CALL [CreateFontW]):
                #   6a 00 | ff 74 24 <d1> | 0f 44 44 24 <d2> | 50
                #   push 0 (cEsc); push [esp+d1] (cWidth); cmove eax,[esp+d2]; push eax (cHeight)
                #   Replace `ff 74 24 <d1>` -> `6a 00 90 90` (`push 0; nop; nop`, preserves EFLAGS!)
                if (
                    hit - 12 >= t_start
                    and buf[hit - 12 : hit - 10] == b"\x6a\x00"
                    and buf[hit - 10 : hit - 7] == b"\xff\x74\x24"
                    and buf[hit - 6 : hit - 2] == b"\x0f\x44\x44\x24"
                    and buf[hit - 1] == 0x50
                ):
                    buf[hit - 10 : hit - 6] = b"\x6a\x00\x90\x90"
                    report["create_font_width"] += 1
                # Pattern B (9B right before CALL [CreateFontW]):
                #   6a 00 | d1 e8 50 | ff 74 24 <d1>
                #   push 0 (cEsc); shr eax,1; push eax (cWidth=h/2); push [esp+d1] (cHeight)
                #   Replace `d1 e8 50` -> `6a 00 90` (`push 0; nop`)
                elif (
                    hit - 9 >= t_start
                    and buf[hit - 9 : hit - 7] == b"\x6a\x00"
                    and buf[hit - 7 : hit - 4] == b"\xd1\xe8\x50"
                    and buf[hit - 4 : hit - 1] == b"\xff\x74\x24"
                ):
                    buf[hit - 7 : hit - 4] = b"\x6a\x00\x90"
                    report["create_font_width"] += 1
        else:
            stack_fw_sig = b"\xc7\x44\x24\x20\x64\x00\x00\x00"  # mov dword ptr [rsp+20h], 100
            stack_fw_patch = b"\xc7\x44\x24\x20\x90\x01\x00\x00"  # mov dword ptr [rsp+20h], 400
            imm100 = struct.pack("<I", 100)
            imm400 = struct.pack("<I", 400)
            for hit in cfw_sites:
                win_start = _clipped_window_start(buf, t_start, hit, 112)
                st_idx = buf.rfind(stack_fw_sig, win_start, hit)
                if st_idx >= 0:
                    buf[st_idx : st_idx + len(stack_fw_patch)] = stack_fw_patch
                    report["create_font_weight"] += 1
                    continue
                # Fallback: mov r32, 100 (b8..bf / 41 b8..bf) paired with cmovne (0f 45)
                scan_pos = win_start
                while scan_pos < hit:
                    imm_idx = buf.find(imm100, scan_pos, hit)
                    if imm_idx < 0:
                        break
                    op_idx = imm_idx - 1
                    if (
                        op_idx >= win_start
                        and 0xB8 <= buf[op_idx] <= 0xBF
                        and buf.find(b"\x0f\x45", imm_idx + 4, min(hit, imm_idx + 28)) >= 0
                    ):
                        buf[imm_idx : imm_idx + 4] = imm400
                        report["create_font_weight"] += 1
                        break
                    scan_pos = imm_idx + 4

        if report["create_font_weight"] == 0:
            report["reasons"]["create_font_weight"] = (
                "已定位 CreateFontW 导入，但调用点前未匹配到 cWeight=100 (FW_THIN) 指令"
            )

    # ------------------------------------------------------------------
    # 2. MultiByteToWideChar codepage 932 (0x3A4) -> 936 (0x3A8)
    # ------------------------------------------------------------------
    mb_iat = iat_map.get("MultiByteToWideChar")
    if mb_iat is None:
        report["reasons"]["mbtowc_cp932"] = "PE 导入表中未找到 MultiByteToWideChar"
    else:
        mb_sites = _find_iat_call_sites(buf, (t_start, t_end), text_va, mb_iat, is_pe64)
        if not is_pe64:
            for hit in mb_sites:
                win_start = max(t_start, hit - 48)
                # 2a. Direct `push 932` (68 a4 03 00 00) before CALL [MultiByteToWideChar]
                p932 = buf.rfind(b"\x68\xa4\x03\x00\x00", win_start, hit)
                if p932 >= 0:
                    buf[p932 + 1 : p932 + 5] = struct.pack("<I", 936)
                    report["mbtowc_cp932"] += 1
                else:
                    # 2b. Branchless UTF-8/SJIS selector:
                    #     call detect_encoding; add esp, 4; neg eax; sbb esi, esi;
                    #     and esi, 0xFA45 (81 e6 45 fa 00 00) ... add esi, 0x3A4 (81 c6 a4 03 00 00)
                    #     Adjust to 0xFA41 + 0x3A8 = 0xFDE9 (65001) so 3-byte UTF-8 CJK Windows paths
                    #     (from GetModuleFileNameW -> UTF-8) still open cleanly, while tightening the
                    #     paired UTF-8 auto-detectors from 0xC2 -> 0xE0 so 2-byte UTF-8 GBK collisions
                    #     (e.g. "石头" CA AF CD B7, "同学", "全员", "猫") are always decoded as CP936!
                    add_idx = buf.rfind(b"\x81\xc6\xa4\x03\x00\x00", win_start, hit)
                    and_idx = (
                        buf.rfind(b"\x81\xe6\x45\xfa\x00\x00", win_start, add_idx)
                        if add_idx >= 0
                        else -1
                    )
                    if add_idx >= 0 and and_idx >= 0:
                        buf[and_idx + 2 : and_idx + 6] = struct.pack("<I", 0xFA41)
                        buf[add_idx + 2 : add_idx + 6] = struct.pack("<I", 936)
                        report["mbtowc_cp932"] += 1
                        # Tighten whole-string detect_encoding(s) lead-byte floor: cmp al, 0xC2 -> 0xE0
                        neg_sbb = buf.rfind(b"\xf7\xd8\x1b\xf6", win_start, and_idx)
                        if neg_sbb >= 8 and buf[neg_sbb - 8] == 0xE8:
                            rel32 = struct.unpack_from("<i", buf, neg_sbb - 7)[0]
                            det_off = (neg_sbb - 3) + rel32
                            if t_start <= det_off < t_end - 16:
                                det_end = min(t_end, det_off + 128)
                                cmp_sig = b"\x3c\x80\x72\x0b\x3c\xc2"
                                cmp_idx = buf.find(cmp_sig, det_off, det_end)
                                if cmp_idx >= 0:
                                    buf[cmp_idx + 5] = 0xE0
                                    report["utf8_2byte_disabled"] += 1

            # 2c. Tighten per-character UTF-8 auto-detector (cmp al, 0xC2 -> 0xE0)
            #     so 2-byte UTF-8 GBK collisions never enter MultiByteToWideChar(65001),
            #     while 3-byte UTF-8 CJK paths (>= 0xE0) remain intact.
            char_det_sig = b"\x3c\x80\x73\x08\x5f\xb8\x00\x00\x00\x80\x5e\xc3\x3c\xc2"
            scan_pos = t_start
            while scan_pos < t_end:
                c_idx = buf.find(char_det_sig, scan_pos, t_end)
                if c_idx < 0:
                    break
                buf[c_idx + len(char_det_sig) - 1] = 0xE0
                report["utf8_2byte_disabled"] += 1
                scan_pos = c_idx + len(char_det_sig)
        else:
            mb_patched: set[int] = set()
            for hit in mb_sites:
                win_start = _clipped_window_start(buf, t_start, hit, 64)
                report["mbtowc_cp932"] += _patch_x64_mov_imm32(
                    buf, win_start, hit, 932, 936, mb_patched
                )

        if report["mbtowc_cp932"] == 0:
            report["reasons"]["mbtowc_cp932"] = (
                "已定位 MultiByteToWideChar 导入，但调用上下文未发现硬编码 CP932(0x3A4) 立即数"
            )

    # ------------------------------------------------------------------
    # 3. WideCharToMultiByte codepage 932 -> 936 (paired with CP_UTF8 65001)
    # ------------------------------------------------------------------
    wc_iat = iat_map.get("WideCharToMultiByte")
    if wc_iat is None:
        report["reasons"]["wctomb_cp932"] = "PE 导入表中未找到 WideCharToMultiByte"
    else:
        wc_sites = _find_iat_call_sites(buf, (t_start, t_end), text_va, wc_iat, is_pe64)
        patched_offsets: set[int] = set()
        if not is_pe64:
            for hit in wc_sites:
                # Widen window to 96B (clipped at preceding FF 15 or CC CC) so functions like
                # BGI's encoding converter (which sets both target CP in edi and detected CP in
                # eax before CALL [WideCharToMultiByte]) patch ALL CP932 immediates consistently.
                win_start = _clipped_window_start(buf, t_start, hit, 96, clip_int3=True)
                # Only patch 932 constants in windows that also reference CP_UTF8 (0xFDE9 = 65001)
                # to guarantee we are inside the BGI codepage-selection routine.
                if buf.find(b"\xe9\xfd\x00\x00", win_start, hit) >= 0:
                    for opcode_byte in (0x68, 0xB8, 0xB9, 0xBA, 0xBB, 0xBE, 0xBF):
                        sig = bytes([opcode_byte]) + struct.pack("<I", 932)
                        scan_pos = win_start
                        while scan_pos < hit:
                            idx = buf.find(sig, scan_pos, hit)
                            if idx < 0:
                                break
                            if idx not in patched_offsets:
                                buf[idx + 1 : idx + 5] = struct.pack("<I", 936)
                                patched_offsets.add(idx)
                                report["wctomb_cp932"] += 1
                            scan_pos = idx + len(sig)
        else:
            for hit in wc_sites:
                win_start = _clipped_window_start(buf, t_start, hit, 64)
                if (
                    buf.find(b"\xe9\xfd\x00\x00", win_start, hit) >= 0
                    or buf.find(b"\xb9\xa4\x03\x00\x00", win_start, hit) >= 0
                ):
                    report["wctomb_cp932"] += _patch_x64_mov_imm32(
                        buf, win_start, hit, 932, 936, patched_offsets
                    )

        if report["wctomb_cp932"] == 0:
            report["reasons"]["wctomb_cp932"] = (
                "未在 WideCharToMultiByte 调用上下文发现 CP932/UTF-8 切换常量"
            )

    # ------------------------------------------------------------------
    # 3b. PE32 global default codepage (set_default_codepage + .data init)
    #     Matches adjacent `mov dword ptr [va], 65001` (c7 05 <va> e9 fd 00 00)
    #     and `mov dword ptr [va], 932` (c7 05 <va> a4 03 00 00) on the same VA.
    # ------------------------------------------------------------------
    if not is_pe64:
        patched_default_vas: set[int] = set()
        utf8_imm = struct.pack("<I", 65001)
        sjis_imm = struct.pack("<I", 932)
        gbk_imm = struct.pack("<I", 936)
        scan_pos = t_start
        while scan_pos < t_end - 10:
            mov_idx = buf.find(b"\xc7\x05", scan_pos, t_end - 8)
            if mov_idx < 0:
                break
            if buf[mov_idx + 6 : mov_idx + 10] == utf8_imm:
                va_bytes = bytes(buf[mov_idx + 2 : mov_idx + 6])
                pair_sig = b"\xc7\x05" + va_bytes + sjis_imm
                win_lo = max(t_start, mov_idx - 64)
                win_hi = min(t_end, mov_idx + 64)
                pair_idx = buf.find(pair_sig, win_lo, win_hi)
                if pair_idx >= 0:
                    buf[pair_idx + 6 : pair_idx + 10] = gbk_imm
                    report["default_codepage"] += 1
                    target_va = struct.unpack("<I", va_bytes)[0]
                    if target_va not in patched_default_vas:
                        patched_default_vas.add(target_va)
                        mapped = _va_to_file_offset(image_base, sections, target_va)
                        if mapped is not None:
                            sec_name, f_off = mapped
                            if (
                                sec_name.lower() in (".data", ".rdata")
                                and f_off + 4 <= len(buf)
                                and buf[f_off : f_off + 4] == sjis_imm
                            ):
                                buf[f_off : f_off + 4] = gbk_imm
                                report["default_codepage"] += 1
            scan_pos = mov_idx + 2

    # ------------------------------------------------------------------
    # 4. Shift-JIS lead-byte range checks (0x81..0x9F / 0xE0..0xFC -> 0x81..0xFE)
    # ------------------------------------------------------------------
    text_slice = bytes(buf[t_start:t_end])
    if not is_pe64:
        for m in _SJIS_LEAD_AL_RE.finditer(text_slice):
            buf[t_start + m.start(1)] = 0xFE
            report["sjis_lead_byte"] += 1
        for m in _SJIS_LEAD_R8_RE.finditer(text_slice):
            buf[t_start + m.start(2)] = 0xFE
            report["sjis_lead_byte"] += 1
    else:
        for m in _SJIS_LEAD_X64_MSVC_RE.finditer(text_slice):
            reg = m.group(1)[0] - 0x40
            if m.group(2)[0] == 0xF8 + reg and m.group(3)[0] == 0xC0 + reg:
                base = t_start + m.start()
                # NOP `jbe +0x13` (skip 0xA0..0xDF rejection)
                buf[base + 5 : base + 7] = b"\x90\x90"
                # Replace `add r8, 3; cmp r8, 1; jbe +6` with `nop*3; cmp r8, 0xFE; ja +6`
                buf[base + 12 : base + 20] = bytes(
                    [0x90, 0x90, 0x90, 0x80, 0xF8 + reg, 0xFE, 0x77, 0x06]
                )
                report["sjis_lead_byte"] += 1

    if report["sjis_lead_byte"] == 0:
        report["reasons"]["sjis_lead_byte"] = (
            ".text 段未匹配到 Shift-JIS 首字节区间判定 (0x81..0x9F / 0xE0..0xFC)"
        )

    # ------------------------------------------------------------------
    # 5. Font face strings in-place replacement (within .rdata / .data only;
    #    NEVER touch .rsrc where variable-length DLGTEMPLATE structs live)
    # ------------------------------------------------------------------
    data_ranges = _find_sections_bounds(sections, (".rdata", ".data", "_rdata"))
    for jp_font in _JP_FONT_NAMES:
        raw_jp = jp_font.encode("cp932")
        repl_font_bytes = _select_font_bytes_for_slot(font_name, len(raw_jp))
        if repl_font_bytes is None:
            continue
        needle = raw_jp + b"\x00"
        replacement = repl_font_bytes + b"\x00" * (len(needle) - len(repl_font_bytes))
        for sec_start, sec_end in data_ranges:
            pos = sec_start
            while True:
                idx = buf.find(needle, pos, sec_end)
                if idx < 0:
                    break
                if idx == sec_start or buf[idx - 1] == 0:
                    buf[idx : idx + len(needle)] = replacement
                    report["font_names"] += 1
                    pos = idx + len(needle)
                else:
                    pos = idx + 1

    if report["font_names"] == 0:
        report["reasons"]["font_names"] = "二进制中未找到可等长替换的日文字体名称字符串"

    # ------------------------------------------------------------------
    # 6. UTF-16LE font face strings in-place replacement (.rdata / .data only;
    #    skipping .rsrc prevents corrupting Win32 DLGTEMPLATE binary layouts)
    # ------------------------------------------------------------------
    for jp_font in _JP_FONT_NAMES:
        raw_jp_u16 = jp_font.encode("utf-16le")
        repl_u16 = _select_font_bytes_utf16_for_slot(font_name, len(raw_jp_u16))
        if repl_u16 is None:
            continue
        needle = raw_jp_u16 + b"\x00\x00"
        replacement = repl_u16 + b"\x00" * (len(needle) - len(repl_u16))
        for sec_start, sec_end in data_ranges:
            pos = sec_start
            while True:
                idx = buf.find(needle, pos, sec_end)
                if idx < 0:
                    break
                if idx == sec_start or (idx - sec_start) % 2 == 0:
                    buf[idx : idx + len(needle)] = replacement
                    report["font_names_utf16"] += 1
                    pos = idx + len(needle)
                else:
                    pos = idx + 1

    if report["font_names_utf16"] == 0:
        report["reasons"]["font_names_utf16"] = "二进制中未找到可等长替换的 UTF-16LE 日文字体名称字符串"

    _recompute_pe_checksum(buf)
    return bytes(buf), report


# ---------------------------------------------------------------------------
# BgiNativeAdapter
# ---------------------------------------------------------------------------


class BgiNativeAdapter(GameAdapter):
    """Native Japanese BGI / Ethornell adapter (BURIKO ARC20 + DSC 1.00 + bytecode, no ._bsi)."""

    name = "bgi_native"
    family = "adv"
    priority = 11

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        # Quick check for loose ._bsi (those belong to bgi_bsi)
        if any(game_dir.glob("*._bsi")) or any(game_dir.glob("*.bsi")):
            return None

        has_bgi_gdb = (game_dir / "BGI.gdb").is_file()
        script_arcs = _probe_native_script_arcs(game_dir)
        if not script_arcs:
            return None

        main_exe = _find_main_game_exe(game_dir)
        arc_formats = sorted({str(a.get("arc_format") or "arc20") for a in script_arcs})
        engine_label = (
            "BGI / Ethornell (Native PackFile)"
            if arc_formats == ["packfile"]
            else "BGI / Ethornell (Native ARC20)"
        )
        return DetectionResult(
            adapter_name=self.name,
            engine_family="adv",
            engine_label=engine_label,
            confidence=0.95 if has_bgi_gdb else 0.90,
            encoding="gbk",
            details={
                "has_bgi_gdb": has_bgi_gdb,
                "main_exe": main_exe.name if main_exe else None,
                "script_arcs": [a["arc_name"] for a in script_arcs],
                "script_arc_count": len(script_arcs),
                "arc_formats": arc_formats,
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

        arcs_backup_dir = workspace.unpacked_dir / "arcs"
        scripts_backup_dir = workspace.unpacked_dir / "scripts"
        arcs_backup_dir.mkdir(parents=True, exist_ok=True)
        scripts_backup_dir.mkdir(parents=True, exist_ok=True)

        # 1. Clean read-only backup of main game executable & system ._bp archives
        main_exe = _find_main_game_exe(game_dir)
        exe_name: Optional[str] = None
        if main_exe is not None and main_exe.is_file():
            exe_name = main_exe.name
            shutil.copy2(main_exe, workspace.unpacked_dir / exe_name)

        backed_up_system_arcs: List[str] = []
        for sys_arc_name in _SYSTEM_BP_ARCS:
            sys_arc_path = game_dir / sys_arc_name
            if sys_arc_path.is_file() and is_bgi_arc_file(sys_arc_path):
                shutil.copy2(sys_arc_path, arcs_backup_dir / sys_arc_name)
                backed_up_system_arcs.append(sys_arc_name)

        # 2. Scan candidate script .arc archives
        probed_arcs = _probe_native_script_arcs(game_dir)
        if not probed_arcs:
            raise FileNotFoundError(f"在 {game_dir} 中未找到原生 BGI 剧本 .arc 归档")

        speaker_registry: "OrderedDict[str, None]" = OrderedDict()
        script_docs: List[DocumentIR] = []
        used_doc_ids: set[str] = set()
        script_arcs_meta: List[Dict[str, Any]] = []
        total_dialogue_lines = 0
        total_choices = 0
        total_event_lines = 0

        for arc_info in probed_arcs:
            arc_name = str(arc_info["arc_name"])
            arc_path = game_dir / arc_name
            arc_fmt, entries = parse_bgi_arc(arc_path.read_bytes())

            arc_extracted_entries: List[str] = []
            arc_stem = Path(arc_name).stem

            for ent in entries:
                if not _is_candidate_script_entry(ent.name, len(ent.data)):
                    continue
                dec = _try_decompress_bgi_script(ent.data)
                if dec is None:
                    continue
                try:
                    events = parse_bgi_events(dec)
                except (ValueError, struct.error):
                    continue

                cs = get_bgi_code_start(dec)
                units: List[TextUnit] = []
                markers: List[MarkerEntry] = []
                pending_markers: List[str] = []
                seq = 0
                ev_line_cnt = 0

                for ev in events:
                    if ev.kind == "line" and ev.text_operand_offset is not None:
                        ev_line_cnt += 1
                        total_dialogue_lines += 1
                        seq += 1
                        uid = f"{seq:04d}"
                        for mt in pending_markers:
                            markers.append(MarkerEntry(before_uid=uid, text=mt))
                        pending_markers.clear()

                        raw_spk = ev.raw_speaker_jp
                        spk_display: Optional[str] = None
                        spk_disp_raw: Optional[str] = None
                        spk_internal_suffix: Optional[str] = None
                        if raw_spk:
                            spk_disp_raw, spk_internal_suffix = _split_speaker_name(raw_spk)
                            speaker_registry.setdefault(spk_disp_raw, None)
                            spk_display = (
                                clean_ruby_tags(spk_disp_raw).strip()
                                if opts.clean_ruby
                                else spk_disp_raw
                            )

                        src_text = clean_ruby_tags(ev.text_jp) if opts.clean_ruby else ev.text_jp
                        unit_meta: Dict[str, Any] = {
                            "kind": "line",
                            "arc_name": arc_name,
                            "entry_name": ent.name,
                            "code_start": cs,
                            "push_str_operand_offset": ev.text_operand_offset,
                            "speaker_operand_offset": ev.speaker_operand_offset,
                            "speaker_raw": raw_spk,
                        }
                        if spk_internal_suffix is not None:
                            unit_meta["speaker_display_raw"] = spk_disp_raw
                            unit_meta["speaker_internal_suffix"] = spk_internal_suffix
                        units.append(
                            TextUnit(
                                uid=uid,
                                source=src_text,
                                speaker=spk_display,
                                tokens=extract_critical_tokens(src_text, profile="adv"),
                                meta=unit_meta,
                            )
                        )
                    elif (
                        ev.kind == "choice"
                        and ev.choice_operand_offsets
                        and ev.raw_choices_jp
                    ):
                        ev_line_cnt += 1
                        if opts.include_markers:
                            pending_markers.append("### 【选项】")
                        for ch_idx, (ch_op_off, raw_ch) in enumerate(
                            zip(ev.choice_operand_offsets, ev.raw_choices_jp), 1
                        ):
                            total_choices += 1
                            seq += 1
                            uid = f"{seq:04d}"
                            for mt in pending_markers:
                                markers.append(MarkerEntry(before_uid=uid, text=mt))
                            pending_markers.clear()

                            ch_text = clean_ruby_tags(raw_ch) if opts.clean_ruby else raw_ch
                            units.append(
                                TextUnit(
                                    uid=uid,
                                    source=ch_text,
                                    field_name="choice",
                                    context=f"选项 {ch_idx}",
                                    tokens=extract_critical_tokens(ch_text, profile="adv"),
                                    meta={
                                        "kind": "choice",
                                        "arc_name": arc_name,
                                        "entry_name": ent.name,
                                        "code_start": cs,
                                        "push_str_operand_offset": ch_op_off,
                                    },
                                )
                            )
                    elif ev.kind == "ed" and opts.include_markers:
                        pending_markers.append("========== 【ED / 尾声】 ==========")

                if not units:
                    continue

                for mt in pending_markers:
                    markers.append(MarkerEntry(before_uid=None, text=mt))

                total_event_lines += ev_line_cnt
                arc_extracted_entries.append(ent.name)

                # Save clean decompressed script under 01_unpacked/scripts/<arc_stem>/<entry>.bgi
                script_dir = scripts_backup_dir / _safe_filename(arc_stem)
                script_dir.mkdir(parents=True, exist_ok=True)
                unpacked_rel = f"scripts/{_safe_filename(arc_stem)}/{_safe_filename(ent.name)}.bgi"
                (workspace.unpacked_dir / unpacked_rel).write_bytes(dec)

                safe_ent = _safe_filename(ent.name)
                doc_id = f"script_{safe_ent}"
                rel_txt = f"scripts/{safe_ent}.txt"
                if doc_id in used_doc_ids:
                    doc_id = f"script_{_safe_filename(arc_stem)}_{safe_ent}"
                    rel_txt = f"scripts/{_safe_filename(arc_stem)}_{safe_ent}.txt"
                used_doc_ids.add(doc_id)

                script_docs.append(
                    DocumentIR(
                        doc_id=doc_id,
                        doc_kind="script",
                        rel_txt_path=rel_txt,
                        source_file=f"{arc_name}::{ent.name}",
                        token_profile="adv",
                        encoding="gbk",
                        units=units,
                        markers=markers,
                        meta={
                            "arc_name": arc_name,
                            "entry_name": ent.name,
                            "unpacked_script_rel": unpacked_rel,
                        },
                    )
                )

            if arc_extracted_entries:
                # Copy only .arc files that yielded translatable scripts into 01_unpacked/arcs/
                shutil.copy2(arc_path, arcs_backup_dir / arc_name)
                script_arcs_meta.append(
                    {
                        "arc_name": arc_name,
                        "arc_format": arc_fmt,
                        "entries": arc_extracted_entries,
                    }
                )

        if not script_docs:
            raise RuntimeError(f"在 {game_dir} 中未提取到任何可翻译的 BGI 剧本行")

        docs: List[DocumentIR] = []

        # 3. Emit deduplicated speaker database (database/speakers.txt)
        if speaker_registry:
            spk_units: List[TextUnit] = []
            for idx, raw_spk in enumerate(speaker_registry.keys(), 1):
                uid = f"{idx:04d}"
                src_spk = clean_ruby_tags(raw_spk) if opts.clean_ruby else raw_spk
                spk_units.append(
                    TextUnit(
                        uid=uid,
                        source=src_spk,
                        field_name="speaker_name",
                        tokens=extract_critical_tokens(src_spk, profile="adv"),
                        meta={"speaker_raw": raw_spk},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_speakers",
                    doc_kind="database",
                    rel_txt_path="database/speakers.txt",
                    source_file="speakers",
                    token_profile="adv",
                    encoding="gbk",
                    units=spk_units,
                    meta={"kind": "speakers"},
                )
            )

        # 3b. Emit system strings database (database/system_strings.txt) from system.arc / sysprg.arc
        sys_items = _extract_system_bp_strings(game_dir)
        if sys_items:
            sys_units: List[TextUnit] = []
            for idx, item in enumerate(sys_items, 1):
                uid = f"{idx:04d}"
                src_text = str(item["text"])
                max_b = int(item["max_bytes"])
                purpose = str(item["purpose"])
                sys_units.append(
                    TextUnit(
                        uid=uid,
                        source=src_text,
                        field_name="system_string",
                        context=f"{purpose} (≤{max_b}B)",
                        tokens=extract_critical_tokens(src_text, profile="adv"),
                        meta={
                            "max_bytes": max_b,
                            "purpose": purpose,
                            "locations": item["locations"],
                        },
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_system_strings",
                    doc_kind="database",
                    rel_txt_path="database/system_strings.txt",
                    source_file="system.arc+sysprg.arc",
                    token_profile="adv",
                    encoding="gbk",
                    units=sys_units,
                    meta={"kind": "system_strings"},
                )
            )

        docs.extend(script_docs)

        # 4. Write maps, anchored .txt files, and manifest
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

        arc_formats = sorted({str(a.get("arc_format") or "arc20") for a in script_arcs_meta})
        engine_label = (
            "BGI / Ethornell (Native PackFile)"
            if arc_formats == ["packfile"]
            else "BGI / Ethornell (Native ARC20)"
        )
        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            engine_family="adv",
            adapter_name=self.name,
            engine_label=engine_label,
            encoding="gbk",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "exe_name": exe_name,
                "script_arcs": script_arcs_meta,
                "system_arcs": backed_up_system_arcs,
                "clean_ruby": opts.clean_ruby,
            },
            stats={
                "total_documents": len(docs),
                "database_documents": sum(1 for d in docs if d.doc_kind == "database"),
                "script_documents": sum(1 for d in docs if d.doc_kind == "script"),
                "total_units": total_units,
                "dialogue_lines": total_dialogue_lines,
                "choice_units": total_choices,
                "event_lines": total_event_lines,
                "unique_speakers": len(speaker_registry),
                "system_strings": len(sys_items),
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
        partial = bool(opts.extra.get("partial", False))
        font_name = resolve_bgi_font_name(
            font_name=opts.extra.get("font_name"),
            font_preset=opts.extra.get("rpg_font_preset") or opts.extra.get("rpg_ui_font_preset"),
            font_custom=opts.extra.get("rpg_font_custom") or opts.extra.get("rpg_ui_font_custom"),
        )
        skip_exe_patch = bool(opts.extra.get("skip_exe_patch", False))

        manifest = workspace.assert_adapter_locked(self.name)
        docs = workspace.load_all_document_maps()

        # 1. Build speaker translation map & system string translation map (if present)
        speaker_trans: Dict[str, str] = {}
        # {(arc_name, entry_name): {cp932_old_bytes: gbk_new_bytes}}
        sys_str_edits: Dict[Tuple[str, str], Dict[bytes, bytes]] = {}
        for doc in docs:
            if doc.doc_id == "db_speakers":
                uid_map = translated_docs.get(doc.doc_id)
                if uid_map is None:
                    if partial:
                        continue
                    raise RuntimeError("缺少已校验的译文数据：doc_id=db_speakers")
                for unit in doc.units:
                    if unit.uid in uid_map:
                        raw_spk = str(unit.meta.get("speaker_raw", unit.source))
                        speaker_trans[raw_spk] = uid_map[unit.uid]
                    elif not partial:
                        raise RuntimeError(f"缺少锚点译文：db_speakers [#{unit.uid}]")
            elif doc.doc_id == "db_system_strings":
                uid_map = translated_docs.get(doc.doc_id)
                if uid_map is None:
                    if partial:
                        continue
                    raise RuntimeError("缺少已校验的译文数据：doc_id=db_system_strings")
                for unit in doc.units:
                    if unit.uid not in uid_map:
                        if partial:
                            continue
                        raise RuntimeError(f"缺少锚点译文：db_system_strings [#{unit.uid}]")
                    trans_text = uid_map[unit.uid]
                    old_b = unit.source.encode("cp932")
                    max_b = int(unit.meta.get("max_bytes") or len(old_b))
                    new_b, truncated = _truncate_gbk_bytes(
                        trans_text, max_b, source_text=unit.source
                    )
                    if truncated:
                        logger.warning(
                            "db_system_strings [#%s] 译文超出 %d 字节上限，已按 GBK 字符边界安全截断：%r -> %r",
                            unit.uid,
                            max_b,
                            trans_text,
                            new_b.decode("gbk", errors="replace"),
                        )
                    for loc in unit.meta.get("locations") or []:
                        if isinstance(loc, (list, tuple)) and len(loc) == 2:
                            sys_str_edits.setdefault((str(loc[0]), str(loc[1])), {})[old_b] = new_b

        # 2. Collect operand edits grouped by (arc_name -> entry_name -> edits)
        edits_by_arc: Dict[str, Dict[str, Tuple[str, List[Tuple[int, Union[str, bytes], str]]]]] = {}
        updated_units = 0

        for doc in docs:
            if doc.doc_kind != "script":
                continue
            uid_map = translated_docs.get(doc.doc_id)
            if uid_map is None:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")

            arc_name = str(doc.meta["arc_name"])
            entry_name = str(doc.meta["entry_name"])
            unpacked_rel = str(doc.meta["unpacked_script_rel"])
            op_edits: List[Tuple[int, Union[str, bytes], str]] = []

            for unit in doc.units:
                op_off = unit.meta.get("push_str_operand_offset")
                if op_off is None:
                    continue
                if unit.uid in uid_map:
                    op_edits.append((int(op_off), uid_map[unit.uid], unit.source))
                    updated_units += 1
                elif not partial:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")

                spk_off = unit.meta.get("speaker_operand_offset")
                raw_spk = unit.meta.get("speaker_raw")
                if spk_off is not None and raw_spk:
                    raw_spk_str = str(raw_spk)
                    internal_suffix = unit.meta.get("speaker_internal_suffix")
                    if internal_suffix is not None:
                        disp_key = str(
                            unit.meta.get("speaker_display_raw")
                            or _split_speaker_name(raw_spk_str)[0]
                        )
                        if disp_key in speaker_trans:
                            trans_disp_b = _encode_gbk_bytes(
                                speaker_trans[disp_key],
                                encoding="gbk",
                                source_text=disp_key,
                            )
                            internal_b = str(internal_suffix).encode("cp932", errors="replace")
                            assembled = trans_disp_b + "／".encode("gbk") + internal_b
                            op_edits.append((int(spk_off), assembled, raw_spk_str))
                        elif raw_spk_str in speaker_trans:
                            op_edits.append((int(spk_off), speaker_trans[raw_spk_str], raw_spk_str))
                    elif raw_spk_str in speaker_trans:
                        op_edits.append((int(spk_off), speaker_trans[raw_spk_str], raw_spk_str))

            if op_edits:
                edits_by_arc.setdefault(arc_name, {})[entry_name] = (unpacked_rel, op_edits)

        workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
        outputs: List[Path] = []

        # 3. Repack ONLY modified .arc files with uncompressed patched scripts
        for arc_name, entry_edits in sorted(edits_by_arc.items()):
            arc_backup = workspace.unpacked_dir / "arcs" / arc_name
            if not arc_backup.is_file():
                raise FileNotFoundError(f"缺少原始 .arc 备份：{arc_backup}")

            orig_fmt, orig_entries = parse_bgi_arc(arc_backup.read_bytes())
            new_entries: List[Arc20Entry] = []
            replaced_names: set[str] = set()

            for ent in orig_entries:
                if ent.name in entry_edits:
                    unpacked_rel, op_edits = entry_edits[ent.name]
                    raw_script_path = workspace.unpacked_dir / unpacked_rel
                    if not raw_script_path.is_file():
                        raise FileNotFoundError(f"缺少原始解压脚本备份：{raw_script_path}")
                    patched_script = patch_bgi_script_tail_append(
                        raw_script_path.read_bytes(),
                        op_edits,
                        encoding="gbk",
                    )
                    new_entries.append(
                        Arc20Entry(name=ent.name, data=patched_script, reserved=ent.reserved)
                    )
                    replaced_names.add(ent.name)
                else:
                    new_entries.append(ent)

            missing = set(entry_edits.keys()) - replaced_names
            if missing:
                raise RuntimeError(f"回封 {arc_name} 失败：未找到条目 {sorted(missing)}")

            rebuilt_arc = serialize_bgi_arc(new_entries, orig_fmt)
            verify_fmt, verify_entries = parse_bgi_arc(rebuilt_arc)
            if verify_fmt != orig_fmt or len(verify_entries) != len(orig_entries):
                raise RuntimeError(f"回封 {arc_name} 自检失败：格式或条目数不一致")

            out_arc = workspace.patch_output_dir / arc_name
            out_arc.write_bytes(rebuilt_arc)
            outputs.append(out_arc)

        # 4. Patch system.arc & sysprg.arc ._bp entries (unified font injection + system strings)
        font_bp_repl = _build_font_bp_replacements(font_name)
        sys_arc_report: Dict[str, Dict[str, Any]] = {}
        for sys_arc_name in _SYSTEM_BP_ARCS:
            sys_arc_src = _resolve_system_arc_source(workspace, manifest, sys_arc_name)
            if sys_arc_src is None or not is_bgi_arc_file(sys_arc_src):
                continue
            try:
                sys_orig_fmt, orig_entries = parse_bgi_arc(sys_arc_src.read_bytes())
            except (OSError, ValueError):
                continue

            new_entries: List[Arc20Entry] = []
            arc_font_hits = 0
            arc_str_hits = 0
            arc_digit_hits = 0
            arc_punct_hits = 0
            arc_datetime_hits = 0
            arc_ui_hits = 0
            patched_entries: List[str] = []

            for ent in orig_entries:
                if not ent.name.lower().endswith("._bp"):
                    new_entries.append(ent)
                    continue
                try:
                    cur_bp = decompress_dsc(ent.data) if is_dsc(ent.data) else ent.data
                except (ValueError, IndexError, struct.error):
                    new_entries.append(ent)
                    continue

                f_hits = 0
                s_hits = 0
                d_hits = 0
                p_hits = 0
                dt_hits = 0
                ui_hits = 0
                if font_bp_repl:
                    cur_bp, f_hits = patch_bp_strings_inplace(cur_bp, font_bp_repl)
                entry_str_repl = sys_str_edits.get((sys_arc_name, ent.name))
                if entry_str_repl:
                    cur_bp, s_hits = patch_bp_strings_inplace(cur_bp, entry_str_repl)
                cur_bp, d_hits = patch_bp_fullwidth_digits(cur_bp)
                cur_bp, p_hits = patch_bp_sjis_punctuation(cur_bp)
                cur_bp, dt_hits = patch_bp_datetime_formats(cur_bp)
                cur_bp, ui_hits = patch_bp_ui_labels(cur_bp, ent.name)

                if f_hits > 0 or s_hits > 0 or d_hits > 0 or p_hits > 0 or dt_hits > 0 or ui_hits > 0:
                    new_entries.append(Arc20Entry(name=ent.name, data=cur_bp, reserved=ent.reserved))
                    arc_font_hits += f_hits
                    arc_str_hits += s_hits
                    arc_digit_hits += d_hits
                    arc_punct_hits += p_hits
                    arc_datetime_hits += dt_hits
                    arc_ui_hits += ui_hits
                    patched_entries.append(ent.name)
                else:
                    new_entries.append(ent)

            if patched_entries:
                rebuilt_sys_arc = serialize_bgi_arc(new_entries, sys_orig_fmt)
                out_sys_arc = workspace.patch_output_dir / sys_arc_name
                out_sys_arc.write_bytes(rebuilt_sys_arc)
                outputs.append(out_sys_arc)
                sys_arc_report[sys_arc_name] = {
                    "font_names": arc_font_hits,
                    "system_strings": arc_str_hits,
                    "fullwidth_digits": arc_digit_hits,
                    "sjis_punctuation": arc_punct_hits,
                    "datetime_formats": arc_datetime_hits,
                    "ui_labels": arc_ui_hits,
                    "patched_entries": patched_entries,
                }
                logger.info(
                    "BGI 系统封包补丁完成 (%s): font_names=%d, system_strings=%d, "
                    "fullwidth_digits=%d, sjis_punctuation=%d, datetime_formats=%d, ui_labels=%d, entries=%s",
                    sys_arc_name,
                    arc_font_hits,
                    arc_str_hits,
                    arc_digit_hits,
                    arc_punct_hits,
                    arc_datetime_hits,
                    arc_ui_hits,
                    patched_entries,
                )

        # 5. Patch main game executable for native GBK rendering (from 01_unpacked/ clean copy)
        exe_report: Optional[Dict[str, Any]] = None
        exe_name = manifest.adapter_meta.get("exe_name")
        if exe_name and not skip_exe_patch:
            exe_backup = workspace.unpacked_dir / str(exe_name)
            if exe_backup.is_file():
                patched_exe, exe_report = patch_bgi_exe_gbk(
                    exe_backup.read_bytes(),
                    font_name=font_name,
                )
                out_exe = workspace.patch_output_dir / str(exe_name)
                out_exe.write_bytes(patched_exe)
                outputs.append(out_exe)
                logger.info(
                    "BGI GBK EXE 补丁完成 (%s, font=%s): create_font_charset=%d, create_font_weight=%d, "
                    "mbtowc_cp932=%d, wctomb_cp932=%d, sjis_lead_byte=%d, font_names=%d, "
                    "font_names_utf16=%d, reasons=%s",
                    exe_name,
                    font_name,
                    exe_report["create_font_charset"],
                    exe_report["create_font_weight"],
                    exe_report["mbtowc_cp932"],
                    exe_report["wctomb_cp932"],
                    exe_report["sjis_lead_byte"],
                    exe_report["font_names"],
                    exe_report["font_names_utf16"],
                    exe_report["reasons"],
                )

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files"] = [str(p) for p in outputs]
        if exe_report is not None:
            manifest.stats["exe_patch_report"] = exe_report
        if sys_arc_report:
            manifest.stats["system_arc_patch_report"] = sys_arc_report
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
