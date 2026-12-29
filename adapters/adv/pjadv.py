"""Pure-Python adapter for PJADV (Pajamas Soft ADV Engine) visual novels.

Supports games using ``GAMEDAT PAC2`` (``archive.dat``) with ``PJADV_TF0001``
(``textdata.bin``, running-key XOR ``0xC5 + 0x5C*i``) and ``PJADV_SF0001``
(``scenario.dat``, 32-bit VM bytecode referencing ``textdata.bin`` by byte offset),
such as *Prism Ark* (retail DVD and FANZA SoftDenchi DL versions).

Safety guarantee for SoftDenchi-wrapped releases:
  - When SoftDenchi protection is detected (e.g. ``main.bin`` alongside the main
    executable, or SoftDenchi markers), ``inject()`` NEVER modifies the executable
    or ``main.bin``.
  - Patched ``scenario.dat`` and ``textdata.bin`` are emitted as loose override
    files in ``05_patch_output/`` (which PJADV loads natively ahead of
    ``archive.dat``), leaving ``archive.dat`` and all DRM-protected binaries
    completely untouched. Optionally ``options.extra["repack_archive"] = True``
    repacks ``archive.dat`` as well.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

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

# ---------------------------------------------------------------------------
# Constants & Encoding Helpers
# ---------------------------------------------------------------------------

PAC2_MAGIC = b"GAMEDAT PAC2"
TF_MAGIC = b"PJADV_TF0001"
SF_MAGIC = b"PJADV_SF0001"

# Standard PJADV_SF0001 opcodes that reference byte offsets inside textdata.bin:
#   - Dialogue with speaker: [op, param1, name_off, text_off, ...]
DIALOGUE_SPEAKER_OPCODES: Set[int] = {0x80000307, 0x80000406}
#   - Text / choice / narration at arg +1: [op, text_off, ...]
TEXT_ARG1_OPCODES: Set[int] = {0x01010203, 0x81010102, 0x01000D02, 0x01010804}
#   - Text / choice at arg +2: [op, param1, text_off, ...]
TEXT_ARG2_OPCODES: Set[int] = {0x03000303, 0x01003004, 0x0404130C}

# Group script units into ~1,800-unit documents so UI matrices stay responsive.
UNITS_PER_SCRIPT_DOC = 1800

_GBK_SAFE_MAP = str.maketrans(
    {
        "\u30fb": "·",  # ・
        "\u2212": "-",  # −
        "\uff5e": "～",  # ～
        "\u301c": "～",  # 〜
        "\u2014": "—",  # —
        "\u2015": "—",  # ―
        "\u2025": "…",  # ‥
        "\u2661": "♡",  # ♡
        "\u2665": "♥",  # ♥
        "\u266a": "♪",  # ♪
        "\u2606": "☆",  # ☆
        "\u2605": "★",  # ★
        "\u00a0": " ",
        "\u200b": "",
        "\ufeff": "",
    }
)

_FILENAME_LIKE_RE = re.compile(r"^[A-Za-z0-9_./\\-]+\.(?:epa|anm|ogg|wav|bmp|tga|png|dat|bin|ini|txt)$", re.I)


def encode_gbk_safe(text: str) -> bytes:
    """Encode Unicode text into GBK (cp936) with safe fallback for CP932-only symbols."""
    norm = text.translate(_GBK_SAFE_MAP)
    try:
        return norm.encode("gbk")
    except UnicodeEncodeError:
        out = bytearray()
        for ch in norm:
            try:
                out.extend(ch.encode("gbk"))
            except UnicodeEncodeError:
                out.extend(b"?")
        return bytes(out)


def encode_target_bytes(text: str, encoding: str) -> bytes:
    """Encode translated text using target encoding ('gbk' or 'cp932')."""
    enc = (encoding or "gbk").strip().lower()
    if enc in ("cp932", "shift_jis", "sjis"):
        try:
            return text.encode("cp932")
        except UnicodeEncodeError:
            return text.encode("cp932", errors="replace")
    return encode_gbk_safe(text)


# ---------------------------------------------------------------------------
# Shift-JIS Tunneling Codec + Pure-Python TTF Patcher (SoftDenchi-Safe CN)
# ---------------------------------------------------------------------------

_SJIS_DONOR_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x98, 0x9F),  # JIS Level 2 part 1 (0x989F..0x9FFC)
    (0xE0, 0xEA),  # JIS Level 2 part 2 (0xE040..0xEAA4)
    (0xED, 0xEE),  # NEC/IBM extension
    (0x88, 0x98),  # JIS Level 1 fallback (unused chars only)
)

_DEFAULT_CN_FONT_CANDIDATES: Tuple[str, ...] = (
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simkai.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
)


def _iter_cp932_donor_slots() -> List[Tuple[bytes, int]]:
    """Return verified round-trip 2-byte CP932 slots `(sjis_bytes, unicode_cp)`."""
    slots: List[Tuple[bytes, int]] = []
    seen_u: Set[int] = set()
    for lo, hi in _SJIS_DONOR_RANGES:
        for b1 in range(lo, hi + 1):
            for b2 in range(0x40, 0xFD):
                if b2 == 0x7F:
                    continue
                if lo == 0x98 and b1 == 0x98 and b2 < 0x9F:
                    continue
                if hi == 0x98 and b1 == 0x98 and b2 > 0x72:
                    continue
                if b1 == 0xEA and b2 > 0xA4:
                    continue
                raw = bytes((b1, b2))
                try:
                    ch = raw.decode("cp932")
                except UnicodeDecodeError:
                    continue
                if len(ch) == 1:
                    cp = ord(ch)
                    if cp <= 0xFFFF and cp not in seen_u and ch.encode("cp932") == raw:
                        seen_u.add(cp)
                        slots.append((raw, cp))
    return slots


class SjisTunnelCodec:
    """Maps Simplified Chinese characters absent from CP932 onto unused 2-byte CP932 slots.

    PJADV's native engine splits text using hardcoded Shift-JIS lead-byte ranges
    (0x81-0x9F, 0xE0-0xFC) and renders via SHIFTJIS_CHARSET. By keeping all text in
    100% legal CP932 2-byte sequences and generating a matching patched TTF font,
    SoftDenchi-protected executables display Simplified Chinese with zero EXE edits.
    """

    def __init__(self, char_to_slot: Dict[str, Tuple[bytes, int]]) -> None:
        self.char_to_slot: Dict[str, Tuple[bytes, int]] = char_to_slot
        # donor_unicode_cp -> target_cn_unicode_cp
        self.donor_to_cn_cp: Dict[int, int] = {
            donor_cp: ord(cn_ch) for cn_ch, (_raw, donor_cp) in char_to_slot.items()
        }

    @staticmethod
    def _is_native_cp932(ch: str) -> bool:
        if ord(ch) < 0x80:
            return True
        try:
            raw = ch.encode("cp932")
        except UnicodeEncodeError:
            return False
        # Reject single-byte half-width katakana (0xA1..0xDF) as native
        if len(raw) == 1 and 0xA1 <= raw[0] <= 0xDF:
            return False
        return True

    @classmethod
    def from_texts(cls, texts: Sequence[str]) -> "SjisTunnelCodec":
        used_cps: Set[int] = set()
        missing_chars: List[str] = []
        seen_missing: Set[str] = set()
        for txt in texts:
            norm = txt.translate(_GBK_SAFE_MAP)
            for ch in norm:
                cp = ord(ch)
                used_cps.add(cp)
                if not cls._is_native_cp932(ch) and ch not in seen_missing:
                    seen_missing.add(ch)
                    missing_chars.append(ch)

        char_to_slot: Dict[str, Tuple[bytes, int]] = {}
        if missing_chars:
            donor_pool = [slot for slot in _iter_cp932_donor_slots() if slot[1] not in used_cps]
            if len(missing_chars) > len(donor_pool):
                raise ValueError(
                    f"SJIS 映射池不足：需要 {len(missing_chars)} 个槽位，可用仅 {len(donor_pool)} 个。"
                )
            for ch, slot in zip(missing_chars, donor_pool):
                char_to_slot[ch] = slot
        return cls(char_to_slot)

    def encode(self, text: str) -> bytes:
        norm = text.translate(_GBK_SAFE_MAP)
        out = bytearray()
        for ch in norm:
            slot = self.char_to_slot.get(ch)
            if slot is not None:
                out.extend(slot[0])
                continue
            if self._is_native_cp932(ch):
                out.extend(ch.encode("cp932"))
            else:
                out.extend(b"?")
        return bytes(out)

    def to_audit_dict(self) -> Dict[str, Dict[str, str]]:
        return {
            cn_ch: {
                "sjis_hex": raw.hex(),
                "donor_char": chr(donor_cp),
                "donor_unicode": f"U+{donor_cp:04X}",
                "cn_unicode": f"U+{ord(cn_ch):04X}",
            }
            for cn_ch, (raw, donor_cp) in self.char_to_slot.items()
        }


def _calc_ttf_checksum(data: bytes) -> int:
    pad = (4 - (len(data) % 4)) % 4
    padded = data + b"\x00" * pad
    n_longs = len(padded) // 4
    return sum(struct.unpack(f">{n_longs}I", padded)) & 0xFFFFFFFF


def _read_sfnt_tables(raw: bytes) -> Tuple[bytes, Dict[bytes, bytes]]:
    font0_off = struct.unpack_from(">I", raw, 12)[0] if raw[:4] == b"ttcf" else 0
    sfnt_ver = raw[font0_off : font0_off + 4]
    num_tables = struct.unpack_from(">H", raw, font0_off + 4)[0]
    tables: Dict[bytes, bytes] = {}
    pos = font0_off + 12
    for _ in range(num_tables):
        tag = raw[pos : pos + 4]
        _chk, off, length = struct.unpack_from(">3I", raw, pos + 4)
        tables[tag] = raw[off : off + length]
        pos += 16
    return sfnt_ver, tables


def _parse_cmap_bmp(cmap_bytes: bytes) -> Dict[int, int]:
    num_subtables = struct.unpack_from(">H", cmap_bytes, 2)[0]
    chosen_off: Optional[int] = None
    for i in range(num_subtables):
        plat, enc, off = struct.unpack_from(">HHI", cmap_bytes, 4 + i * 8)
        if (plat, enc) == (3, 1):
            chosen_off = off
            break
        if plat == 0 and enc in (3, 4) and chosen_off is None:
            chosen_off = off
    if chosen_off is None:
        raise ValueError("No Unicode BMP cmap subtable found in base font")
    fmt = struct.unpack_from(">H", cmap_bytes, chosen_off)[0]
    if fmt != 4:
        raise ValueError(f"Unsupported cmap subtable format {fmt} (expected 4)")
    seg_count = struct.unpack_from(">H", cmap_bytes, chosen_off + 6)[0] // 2
    end_off = chosen_off + 14
    start_off = end_off + seg_count * 2 + 2
    delta_off = start_off + seg_count * 2
    range_off_base = delta_off + seg_count * 2
    mapping: Dict[int, int] = {}
    for i in range(seg_count):
        end_c = struct.unpack_from(">H", cmap_bytes, end_off + i * 2)[0]
        start_c = struct.unpack_from(">H", cmap_bytes, start_off + i * 2)[0]
        id_delta = struct.unpack_from(">h", cmap_bytes, delta_off + i * 2)[0]
        ro_pos = range_off_base + i * 2
        id_range_off = struct.unpack_from(">H", cmap_bytes, ro_pos)[0]
        if start_c == 0xFFFF and end_c == 0xFFFF:
            break
        for cp in range(start_c, end_c + 1):
            if id_range_off == 0:
                gid = (cp + id_delta) & 0xFFFF
            else:
                g_pos = ro_pos + id_range_off + (cp - start_c) * 2
                gid = struct.unpack_from(">H", cmap_bytes, g_pos)[0]
                if gid != 0:
                    gid = (gid + id_delta) & 0xFFFF
            if gid != 0:
                mapping[cp] = gid
    return mapping


def _all_cp932_bmp_codepoints() -> Set[int]:
    cps: Set[int] = set(range(0x0020, 0x007F))
    for b1 in range(0x81, 0xFD):
        if 0xA0 <= b1 <= 0xDF:
            continue
        for b2 in range(0x40, 0xFD):
            if b2 == 0x7F:
                continue
            try:
                ch = bytes((b1, b2)).decode("cp932")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1 and ord(ch) < 0xFFFF:
                cps.add(ord(ch))
    return cps


def _build_cmap_format4(mapping: Dict[int, int], *, required_cps: Optional[Set[int]] = None) -> bytes:
    def _encode_segments(cmap_dict: Dict[int, int]) -> Tuple[int, bytes]:
        items = sorted((cp, gid) for cp, gid in cmap_dict.items() if 0 <= cp < 0xFFFF and gid > 0)
        segments: List[Tuple[int, int, int]] = []
        for cp, gid in items:
            delta = (gid - cp) & 0xFFFF
            if segments and cp == segments[-1][1] + 1 and delta == segments[-1][2]:
                s, _e, d = segments[-1]
                segments[-1] = (s, cp, d)
            else:
                segments.append((cp, cp, delta))
        segments.append((0xFFFF, 0xFFFF, 1))
        seg_count = len(segments)
        seg_count_x2 = seg_count * 2
        subtable_len = 14 + 2 + seg_count_x2 * 4
        if subtable_len > 65535:
            return subtable_len, b""
        search_range = 2 * (1 << (seg_count.bit_length() - 1))
        entry_selector = seg_count.bit_length() - 1
        range_shift = seg_count_x2 - search_range
        end_codes = b"".join(struct.pack(">H", e) for _s, e, _d in segments)
        start_codes = b"".join(struct.pack(">H", s) for s, _e, _d in segments)
        id_deltas = b"".join(struct.pack(">H", d) for _s, _e, d in segments)
        id_range_offsets = b"\x00\x00" * seg_count
        subtable = (
            struct.pack(">7H", 4, subtable_len, 0, seg_count_x2, search_range, entry_selector, range_shift)
            + end_codes
            + b"\x00\x00"
            + start_codes
            + id_deltas
            + id_range_offsets
        )
        return subtable_len, subtable

    sub_len, subtable = _encode_segments(mapping)
    if sub_len > 65535:
        keep = _all_cp932_bmp_codepoints()
        if required_cps:
            keep |= required_cps
        pruned = {cp: gid for cp, gid in mapping.items() if cp in keep}
        sub_len, subtable = _encode_segments(pruned)
        if sub_len > 65535:
            raise ValueError(f"cmap Format 4 length overflow even after CP932 pruning ({sub_len} bytes)")

    sub_off = 4 + 2 * 8
    header = struct.pack(">HH", 0, 2) + struct.pack(">HHI", 0, 3, sub_off) + struct.pack(">HHI", 3, 1, sub_off)
    return header + subtable


def _build_name_table(family_name: str) -> bytes:
    ps_name = "".join(ch for ch in family_name if 0x21 <= ord(ch) <= 0x7E) or "PrismArkCN"
    records_spec = [
        (1, family_name),
        (2, "Regular"),
        (3, f"{ps_name}-Regular"),
        (4, family_name),
        (5, "Version 1.0"),
        (6, ps_name),
    ]
    entries: List[Tuple[int, int, int, int, int, int]] = []
    str_buf = bytearray()
    for nid, val in records_spec:
        b = val.encode("ascii", errors="replace")
        entries.append((1, 0, 0, nid, len(b), len(str_buf)))
        str_buf.extend(b)
    for lang_id in (0x0409, 0x0411, 0x0804):
        for nid, val in records_spec:
            b = val.encode("utf-16-be")
            entries.append((3, 1, lang_id, nid, len(b), len(str_buf)))
            str_buf.extend(b)
    entries.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    str_off = 6 + len(entries) * 12
    out = bytearray(struct.pack(">HHH", 0, len(entries), str_off))
    for plat, enc, lang, nid, length, offset in entries:
        out.extend(struct.pack(">6H", plat, enc, lang, nid, length, offset))
    out.extend(str_buf)
    return bytes(out)


def find_default_cn_font(explicit_path: Optional[str] = None) -> Optional[Path]:
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p
    for cand in _DEFAULT_CN_FONT_CANDIDATES:
        p = Path(cand)
        if p.is_file():
            return p
    return None


def build_sjis_tunnel_ttf(
    src_font_path: Path,
    dst_ttf_path: Path,
    donor_to_cn_cp: Dict[int, int],
    *,
    family_name: str = "PrismArkCN",
) -> Path:
    """Build a standalone TrueType font with remapped CP932 donor glyphs and SHIFTJIS_CHARSET enabled."""
    raw = src_font_path.read_bytes()
    sfnt_ver, tables = _read_sfnt_tables(raw)
    orig_cmap = _parse_cmap_bmp(tables[b"cmap"])
    new_cmap = dict(orig_cmap)
    for donor_cp, cn_cp in donor_to_cn_cp.items():
        gid = orig_cmap.get(cn_cp)
        if gid:
            new_cmap[donor_cp] = gid

    tables[b"cmap"] = _build_cmap_format4(new_cmap, required_cps=set(donor_to_cn_cp.keys()))
    tables[b"name"] = _build_name_table(family_name)

    # Enable CP932 (JIS/Japan, bit 17) in OS/2 ulCodePageRange1 so Windows GDI accepts SHIFTJIS_CHARSET
    if b"OS/2" in tables and len(tables[b"OS/2"]) >= 82:
        os2 = bytearray(tables[b"OS/2"])
        ver = struct.unpack_from(">H", os2, 0)[0]
        if ver >= 1:
            cpr1 = struct.unpack_from(">I", os2, 78)[0]
            cpr1 |= 1 << 17
            struct.pack_into(">I", os2, 78, cpr1)
            tables[b"OS/2"] = bytes(os2)

    head = bytearray(tables[b"head"])
    struct.pack_into(">I", head, 8, 0)
    tables[b"head"] = bytes(head)

    tags = sorted(tables.keys())
    num_tables = len(tags)
    search_range = 16 * (1 << (num_tables.bit_length() - 1))
    entry_selector = num_tables.bit_length() - 1
    range_shift = num_tables * 16 - search_range

    header = sfnt_ver + struct.pack(">4H", num_tables, search_range, entry_selector, range_shift)
    offset = 12 + num_tables * 16
    directory = bytearray()
    body = bytearray()
    head_file_off = 0
    for tag in tags:
        tdata = tables[tag]
        chk = _calc_ttf_checksum(tdata)
        directory.extend(tag + struct.pack(">3I", chk, offset, len(tdata)))
        if tag == b"head":
            head_file_off = offset
        body.extend(tdata)
        pad = (4 - (len(tdata) % 4)) % 4
        if pad:
            body.extend(b"\x00" * pad)
        offset += len(tdata) + pad

    full = bytearray(header + directory + body)
    total_chk = _calc_ttf_checksum(bytes(full))
    adj = (0xB1B0AFBA - total_chk) & 0xFFFFFFFF
    struct.pack_into(">I", full, head_file_off + 8, adj)
    dst_ttf_path.write_bytes(bytes(full))
    return dst_ttf_path


def write_font_substitute_regs(out_dir: Path, *, family_name: str = "PrismArkCN") -> Tuple[Path, Path]:
    """Write one-click enable & restore Windows FontSubstitutes .reg helpers for PJADV (Mincho + Gothic/Backlog)."""
    enable_reg = out_dir / "启用_PrismArk字体映射.reg"
    restore_reg = out_dir / "还原_PrismArk字体映射.reg"
    target_faces = (
        "ＭＳ 明朝",
        "MS Mincho",
        "ＭＳ ゴシック",
        "MS Gothic",
        "ＭＳ Ｐ明朝",
        "MS PMincho",
        "ＭＳ Ｐゴシック",
        "MS PGothic",
    )
    en_lines = [
        "Windows Registry Editor Version 5.00",
        "",
        "[HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\FontSubstitutes]",
    ]
    rs_lines = list(en_lines)
    for face in target_faces:
        en_lines.append(f'"{face},128"="{family_name},128"')
        en_lines.append(f'"{face}"="{family_name}"')
        rs_lines.append(f'"{face},128"=-')
        rs_lines.append(f'"{face}"=-')
    enable_reg.write_bytes(("\r\n".join(en_lines) + "\r\n").encode("utf-16"))
    restore_reg.write_bytes(("\r\n".join(rs_lines) + "\r\n").encode("utf-16"))
    return enable_reg, restore_reg


def write_uif_config(
    out_dir: Path,
    family_name: str = "PrismArkCN",
    ttf_filename: Optional[str] = None,
) -> Path:
    """Generate a UniversalInjectorFramework ``uif_config.json`` for per-game DLL font hijacking.

    Loads ``<family_name>.ttf`` privately inside the game directory (no Windows
    system font installation or registry edits) and redirects all GDI font
    creation calls (dialogue, backlog/LOG, choices, UI) to ``family_name`` with
    ``SHIFTJIS_CHARSET`` (128) so SJIS-tunneled CP932 bytes render cleanly.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    ttf_name = ttf_filename or f"{family_name}.ttf"
    cfg = {
        "allocate_console": False,
        "font_manager": {
            "enable": True,
            "resource_files": [ttf_name],
            "spoof_enumeration": {
                "enable": False,
                "filter_pitch_and_family": 0,
                "filter_charset": 1,
                "spoof_charset": 128,
            },
            "spoof_creation": {
                "enable": True,
                "override_face": family_name,
                "override_charset": 128,
            },
        },
    }
    cfg_path = out_dir / "uif_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def find_uif_proxy_dll(
    override_path: Optional[object] = None,
    preferred_name: str = "winmm.dll",
) -> Optional[Path]:
    """Locate a bundled 32-bit UniversalInjectorFramework proxy DLL (e.g. ``assets/uif/winmm.dll``)."""
    if override_path:
        p = Path(str(override_path))
        if p.is_file():
            return p
    assets_dir = Path(__file__).resolve().parents[2] / "assets" / "uif"
    candidates = [preferred_name, "winmm.dll", "version.dll", "dsound.dll"]
    seen: Set[str] = set()
    for name in candidates:
        low = name.lower()
        if low in seen:
            continue
        seen.add(low)
        cand = assets_dir / name
        if cand.is_file():
            return cand
    return None


# ---------------------------------------------------------------------------
# GAMEDAT PAC2 Archive Codec
# ---------------------------------------------------------------------------


def parse_pac2_index(archive_path: Path) -> Tuple[int, List[Tuple[str, int, int]]]:
    """Read GAMEDAT PAC2 header and return ``(data_start, [(name, abs_off, size), ...])``."""
    with archive_path.open("rb") as f:
        magic = f.read(12)
        if magic != PAC2_MAGIC:
            raise ValueError(f"Not a GAMEDAT PAC2 archive: {archive_path} (magic={magic!r})")
        count = struct.unpack("<I", f.read(4))[0]
        names_raw = f.read(count * 32)
        meta_raw = f.read(count * 8)
    data_start = 16 + count * 40
    entries: List[Tuple[str, int, int]] = []
    for i in range(count):
        raw_name = names_raw[i * 32 : (i + 1) * 32]
        name = raw_name.split(b"\x00", 1)[0].decode("cp932", errors="replace")
        rel_off, size = struct.unpack_from("<II", meta_raw, i * 8)
        entries.append((name, data_start + rel_off, size))
    return data_start, entries


def read_pac2_member(archive_path: Path, target_name: str) -> Optional[bytes]:
    """Extract a single named member (case-insensitive) from a GAMEDAT PAC2 archive."""
    _, entries = parse_pac2_index(archive_path)
    want = target_name.lower()
    for name, abs_off, size in entries:
        if name.lower() == want:
            with archive_path.open("rb") as f:
                f.seek(abs_off)
                return f.read(size)
    return None


def repack_pac2(
    src_archive: Path,
    dst_archive: Path,
    replacements: Dict[str, bytes],
) -> None:
    """Rebuild a GAMEDAT PAC2 archive replacing specified members (case-insensitive)."""
    _, entries = parse_pac2_index(src_archive)
    rep_lower = {k.lower(): v for k, v in replacements.items()}
    count = len(entries)

    names_buf = bytearray()
    meta_buf = bytearray()
    payloads: List[bytes] = []
    cur_rel_off = 0

    with src_archive.open("rb") as f:
        for name, abs_off, size in entries:
            key = name.lower()
            if key in rep_lower:
                blob = rep_lower[key]
            else:
                f.seek(abs_off)
                blob = f.read(size)
            name_b = name.encode("cp932", errors="replace")[:31]
            names_buf.extend(name_b + b"\x00" * (32 - len(name_b)))
            meta_buf.extend(struct.pack("<II", cur_rel_off, len(blob)))
            payloads.append(blob)
            cur_rel_off += len(blob)

    dst_archive.parent.mkdir(parents=True, exist_ok=True)
    with dst_archive.open("wb") as out:
        out.write(PAC2_MAGIC)
        out.write(struct.pack("<I", count))
        out.write(names_buf)
        out.write(meta_buf)
        for blob in payloads:
            out.write(blob)


# ---------------------------------------------------------------------------
# textdata.bin (PJADV_TF0001) Codec
# ---------------------------------------------------------------------------


def pjadv_xor_crypt(data: bytes) -> bytes:
    """Symmetric PJADV running-key XOR (key starts at 0xC5, increments by 0x5C mod 256)."""
    k = 0xC5
    out = bytearray(len(data))
    for i, b in enumerate(data):
        out[i] = b ^ k
        k = (k + 0x5C) & 0xFF
    return bytes(out)


def decode_textdata_bin(raw_bytes: bytes) -> Tuple[bytes, bool]:
    """Return ``(plaintext_bytes, was_encrypted)`` for a ``textdata.bin`` payload."""
    if raw_bytes.startswith(TF_MAGIC):
        return raw_bytes, False
    dec = pjadv_xor_crypt(raw_bytes)
    if dec.startswith(TF_MAGIC):
        return dec, True
    raise ValueError(f"Unrecognized textdata.bin header: {raw_bytes[:16]!r}")


def parse_textdata_entries(dec_bytes: bytes) -> Tuple[int, List[Tuple[int, bytes, str]]]:
    """Parse ``PJADV_TF0001`` plaintext into ``(declared_count, [(offset, raw_sjis, text), ...])``.

    Each string in ``PJADV_TF0001`` starts at ``offset >= 0x10`` and is terminated
    by a 2-byte ``\\x00\\x00`` sequence.
    """
    if not dec_bytes.startswith(TF_MAGIC) or len(dec_bytes) < 16:
        raise ValueError("Invalid PJADV_TF0001 buffer")
    declared_count = struct.unpack_from("<I", dec_bytes, 12)[0]
    entries: List[Tuple[int, bytes, str]] = []
    pos = 16
    n = len(dec_bytes)
    while pos < n:
        end = dec_bytes.find(b"\x00\x00", pos)
        if end < 0:
            tail = dec_bytes[pos:].rstrip(b"\x00")
            if tail:
                entries.append((pos, tail, tail.decode("cp932", errors="replace")))
            break
        raw_s = dec_bytes[pos:end]
        text = raw_s.decode("cp932", errors="replace")
        entries.append((pos, raw_s, text))
        pos = end + 2
    return declared_count, entries


def rebuild_textdata_bin(
    dec_bytes: bytes,
    replacements_by_offset: Dict[int, bytes],
    *,
    encrypt: bool = True,
) -> Tuple[bytes, Dict[int, int]]:
    """Rebuild ``textdata.bin`` with translated byte payloads and return ``(out_bytes, offset_map)``.

    ``offset_map`` maps every original string byte offset in ``textdata.bin`` to its
    new byte offset so ``scenario.dat`` pointers can be updated cleanly.
    """
    declared_count, entries = parse_textdata_entries(dec_bytes)
    out = bytearray(TF_MAGIC)
    out.extend(struct.pack("<I", declared_count))

    offset_map: Dict[int, int] = {}
    for orig_off, orig_raw, _ in entries:
        new_off = len(out)
        offset_map[orig_off] = new_off
        payload = replacements_by_offset.get(orig_off, orig_raw)
        if b"\x00\x00" in payload:
            payload = payload.replace(b"\x00\x00", b" ")
        out.extend(payload)
        out.extend(b"\x00\x00")

    result = bytes(out)
    if encrypt:
        result = pjadv_xor_crypt(result)
    return result, offset_map


# ---------------------------------------------------------------------------
# scenario.dat (PJADV_SF0001) Parser & Pointer Remapper
# ---------------------------------------------------------------------------


def parse_scenario_text_refs(
    sc_bytes: bytes,
    valid_text_offsets: Set[int],
) -> Tuple[List[Dict[str, object]], List[Tuple[int, int]]]:
    """Scan ``PJADV_SF0001`` bytecode and return:

    1. ``events``: ordered list of dialogue/text/choice references:
       ``{"sc_word_idx", "op", "kind", "name_word_idx", "name_off", "text_word_idx", "text_off"}``
    2. ``all_pointer_slots``: list of ``(word_idx, orig_text_offset)`` for EVERY
       verified pointer slot in ``scenario.dat`` that must be remapped when
       ``textdata.bin`` offsets shift.
    """
    if not sc_bytes.startswith(SF_MAGIC) or len(sc_bytes) < 32:
        raise ValueError(f"Invalid PJADV_SF0001 scenario.dat (header={sc_bytes[:16]!r})")

    n_words = (len(sc_bytes) - 32) // 4
    words = struct.unpack_from(f"<{n_words}I", sc_bytes, 32)

    events: List[Dict[str, object]] = []
    pointer_slots: Dict[int, int] = {}

    def _record_known(i: int, op: int) -> None:
        if op in DIALOGUE_SPEAKER_OPCODES and i + 3 < n_words:
            name_off = words[i + 2]
            text_off = words[i + 3]
            if (name_off == 0 or name_off in valid_text_offsets) and text_off in valid_text_offsets:
                if name_off in valid_text_offsets:
                    pointer_slots[i + 2] = name_off
                pointer_slots[i + 3] = text_off
                events.append(
                    {
                        "sc_word_idx": i,
                        "op": op,
                        "kind": "dialogue",
                        "name_word_idx": i + 2 if name_off in valid_text_offsets else -1,
                        "name_off": name_off if name_off in valid_text_offsets else 0,
                        "text_word_idx": i + 3,
                        "text_off": text_off,
                    }
                )
        elif op in TEXT_ARG1_OPCODES and i + 1 < n_words:
            text_off = words[i + 1]
            if text_off in valid_text_offsets:
                pointer_slots[i + 1] = text_off
                events.append(
                    {
                        "sc_word_idx": i,
                        "op": op,
                        "kind": "choice" if op in (0x01010203, 0x01010804) else "text",
                        "name_word_idx": -1,
                        "name_off": 0,
                        "text_word_idx": i + 1,
                        "text_off": text_off,
                    }
                )
        elif op in TEXT_ARG2_OPCODES and i + 2 < n_words:
            text_off = words[i + 2]
            if text_off in valid_text_offsets:
                pointer_slots[i + 2] = text_off
                events.append(
                    {
                        "sc_word_idx": i,
                        "op": op,
                        "kind": "text",
                        "name_word_idx": -1,
                        "name_off": 0,
                        "text_word_idx": i + 2,
                        "text_off": text_off,
                    }
                )

    # First attempt structured instruction walk using byte 1 ((op >> 8) & 0xFF) as dword length.
    idx = 0
    walk_ok = True
    while idx < n_words:
        op = words[idx]
        step = (op >> 8) & 0xFF
        if step == 0 or idx + step > n_words:
            walk_ok = False
            break
        _record_known(idx, op)
        idx += step

    if not walk_ok:
        # Fallback: linear 4-byte scan matching FuckGalEngine/PJADV/text_out.py
        events.clear()
        pointer_slots.clear()
        for i, op in enumerate(words):
            if op in DIALOGUE_SPEAKER_OPCODES or op in TEXT_ARG1_OPCODES or op in TEXT_ARG2_OPCODES:
                _record_known(i, op)

    return events, sorted(pointer_slots.items())


def patch_scenario_offsets(
    sc_bytes: bytes,
    pointer_slots: Sequence[Tuple[int, int]],
    offset_map: Dict[int, int],
) -> bytes:
    """Update recorded uint32 textdata.bin offset pointers inside ``scenario.dat``."""
    buf = bytearray(sc_bytes)
    for word_idx, orig_off in pointer_slots:
        new_off = offset_map.get(orig_off)
        if new_off is None or new_off == orig_off:
            continue
        byte_pos = 32 + word_idx * 4
        if byte_pos + 4 <= len(buf):
            struct.pack_into("<I", buf, byte_pos, new_off)
    return bytes(buf)


# ---------------------------------------------------------------------------
# SoftDenchi Detection Helper
# ---------------------------------------------------------------------------


def detect_softdenchi(game_dir: Path) -> bool:
    """Return True if the game directory appears to use SoftDenchi DRM protection."""
    if (game_dir / "main.bin").is_file():
        return True
    for exe in sorted(game_dir.glob("*.exe")):
        if exe.name.lower() in ("psetup.exe", "reg.exe", "userid.exe", "uninst.exe"):
            continue
        try:
            head = exe.read_bytes()[:65536]
        except OSError:
            continue
        if b"SoftDenchi" in head or b"sdsys" in head or b"UCMan" in head:
            return True
    return False


# ---------------------------------------------------------------------------
# Adapter Implementation
# ---------------------------------------------------------------------------


class PjadvAdapter(GameAdapter):
    """Pure-Python native adapter for PJADV (Pajamas Soft ADV Engine)."""

    name = "pjadv"
    family = "adv"
    priority = 23

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        archive_dat = game_dir / "archive.dat"
        loose_td = game_dir / "textdata.bin"
        loose_sc = game_dir / "scenario.dat"

        has_pac2_texts = False
        pac2_count = 0
        if archive_dat.is_file():
            try:
                _, entries = parse_pac2_index(archive_dat)
                pac2_count = len(entries)
                names_lower = {name.lower() for name, _, _ in entries}
                if "textdata.bin" in names_lower and "scenario.dat" in names_lower:
                    has_pac2_texts = True
            except Exception:
                has_pac2_texts = False

        has_loose = loose_td.is_file() and loose_sc.is_file()
        if not (has_pac2_texts or has_loose):
            return None

        is_sd = detect_softdenchi(game_dir)
        details: Dict[str, object] = {
            "has_archive_dat": has_pac2_texts,
            "archive_entries": pac2_count,
            "has_loose_scripts": has_loose,
            "softdenchi": is_sd,
        }
        sd_tag = " [SoftDenchi]" if is_sd else ""
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=f"PJADV (Pajamas Soft{sd_tag})",
            confidence=0.96 if has_pac2_texts else 0.90,
            details=details,
        )

    def _load_source_binaries(self, game_dir: Path) -> Tuple[bytes, bytes, str]:
        """Load original ``(textdata.bin, scenario.dat, source_origin)`` preferring ``archive.dat``."""
        archive_dat = game_dir / "archive.dat"
        if archive_dat.is_file():
            td = read_pac2_member(archive_dat, "textdata.bin")
            sc = read_pac2_member(archive_dat, "scenario.dat")
            if td is not None and sc is not None:
                return td, sc, "archive.dat"
        loose_td = game_dir / "textdata.bin"
        loose_sc = game_dir / "scenario.dat"
        if loose_td.is_file() and loose_sc.is_file():
            return loose_td.read_bytes(), loose_sc.read_bytes(), "loose"
        raise FileNotFoundError(f"在 {game_dir} 中未找到 PJADV 的 textdata.bin 和 scenario.dat")

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        raw_td, raw_sc, origin = self._load_source_binaries(game_dir)

        unpacked_td = workspace.unpacked_dir / "textdata.bin"
        unpacked_sc = workspace.unpacked_dir / "scenario.dat"
        unpacked_td.write_bytes(raw_td)
        unpacked_sc.write_bytes(raw_sc)

        dec_td, was_encrypted = decode_textdata_bin(raw_td)
        _, td_entries = parse_textdata_entries(dec_td)
        offset_to_text: Dict[int, str] = {off: txt for off, _, txt in td_entries}
        valid_offsets: Set[int] = set(offset_to_text.keys())

        events, pointer_slots = parse_scenario_text_refs(raw_sc, valid_offsets)

        meta_path = workspace.unpacked_dir / "pjadv_meta.json"
        meta_path.write_text(
            json.dumps(
                {
                    "origin": origin,
                    "was_encrypted": was_encrypted,
                    "softdenchi": detect_softdenchi(game_dir),
                    "pointer_slots": pointer_slots,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 1) Build deduplicated speaker database (db_names)
        speaker_counts: Dict[int, int] = {}
        for ev in events:
            n_off = int(ev["name_off"])
            if n_off:
                txt = offset_to_text.get(n_off, "")
                if txt.strip():
                    speaker_counts[n_off] = speaker_counts.get(n_off, 0) + 1

        docs: List[DocumentIR] = []
        if speaker_counts:
            sorted_spk = sorted(speaker_counts.items(), key=lambda x: (-x[1], x[0]))
            name_units: List[TextUnit] = []
            name_markers: List[MarkerEntry] = []
            for idx, (n_off, cnt) in enumerate(sorted_spk, start=1):
                uid = f"{idx:04d}"
                src_name = offset_to_text[n_off]
                name_markers.append(MarkerEntry(before_uid=uid, text=f"### occurs={cnt}"))
                name_units.append(
                    TextUnit(
                        uid=uid,
                        source=src_name,
                        field_name="speaker_name",
                        tokens=extract_critical_tokens(src_name, profile="adv"),
                        meta={"text_off": n_off, "occurs": cnt},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_names",
                    doc_kind="database",
                    rel_txt_path="database/names.txt",
                    source_file="textdata.bin",
                    token_profile="adv",
                    encoding="gbk",
                    units=name_units,
                    markers=name_markers,
                )
            )

        # 2) Build ordered script documents from scenario.dat references (deduped by text_off)
        seen_text_offs: Set[int] = set(speaker_counts.keys())
        script_items: List[Tuple[int, str, str, str]] = []
        for ev in events:
            t_off = int(ev["text_off"])
            if t_off in seen_text_offs:
                continue
            txt = offset_to_text.get(t_off, "")
            if not txt.strip() or _FILENAME_LIKE_RE.match(txt.strip()):
                continue
            seen_text_offs.add(t_off)
            n_off = int(ev["name_off"])
            spk = offset_to_text.get(n_off, "").strip() if n_off else ""
            kind = str(ev["kind"])
            script_items.append((t_off, txt, spk, kind))

        total_script = len(script_items)
        part_idx = 0
        for start in range(0, total_script, UNITS_PER_SCRIPT_DOC):
            part_idx += 1
            slice_items = script_items[start : start + UNITS_PER_SCRIPT_DOC]
            doc_id = f"script_part_{part_idx:03d}"
            units: List[TextUnit] = []
            for u_i, (t_off, txt, spk, kind) in enumerate(slice_items, start=1):
                uid = f"{u_i:04d}"
                units.append(
                    TextUnit(
                        uid=uid,
                        source=txt,
                        speaker=spk,
                        field_name="" if spk else kind,
                        tokens=extract_critical_tokens(txt, profile="adv"),
                        meta={"text_off": t_off, "kind": kind},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id=doc_id,
                    doc_kind="script",
                    rel_txt_path=f"scripts/{doc_id}.txt",
                    source_file="textdata.bin",
                    token_profile="adv",
                    encoding="gbk",
                    units=units,
                )
            )

        for doc in docs:
            workspace.save_document_map(doc)
            workspace.to_translate_path(doc).write_text(format_anchored_text(doc), encoding="utf-8")

        is_sd = detect_softdenchi(game_dir)
        manifest = ProjectManifest(
            project_name=game_dir.name,
            game_dir=str(game_dir),
            engine_family=self.family,
            adapter_name=self.name,
            engine_label=f"PJADV (Pajamas Soft{' [SoftDenchi]' if is_sd else ''})",
            encoding="gbk",
            state="extracted",
            documents=[
                {
                    "doc_id": d.doc_id,
                    "doc_kind": d.doc_kind,
                    "rel_txt_path": d.rel_txt_path,
                    "unit_count": len(d.units),
                }
                for d in docs
            ],
            adapter_meta={
                "pjadv_origin": origin,
                "pjadv_was_encrypted": was_encrypted,
                "pjadv_softdenchi": is_sd,
                "pjadv_total_strings": len(td_entries),
                "pjadv_pointer_slots": len(pointer_slots),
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
        manifest = workspace.load_manifest()
        extra_opts = (options.extra if options and options.extra else {}) or {}
        target_encoding = str(extra_opts.get("encoding") or manifest.encoding or "gbk")
        repack_archive = bool(extra_opts.get("repack_archive", False))
        enc_lower = target_encoding.strip().lower()
        use_sjis_tunnel = bool(extra_opts.get("sjis_tunnel", enc_lower not in ("cp932", "shift_jis", "sjis")))
        font_family = str(extra_opts.get("font_family") or "PrismArkCN").strip() or "PrismArkCN"

        unpacked_td = workspace.unpacked_dir / "textdata.bin"
        unpacked_sc = workspace.unpacked_dir / "scenario.dat"
        meta_path = workspace.unpacked_dir / "pjadv_meta.json"
        if not unpacked_td.is_file() or not unpacked_sc.is_file():
            raise FileNotFoundError("01_unpacked 中缺少原始 textdata.bin 或 scenario.dat，请先执行提取。")

        raw_td = unpacked_td.read_bytes()
        raw_sc = unpacked_sc.read_bytes()
        dec_td, was_encrypted = decode_textdata_bin(raw_td)
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            pointer_slots = [tuple(x) for x in meta.get("pointer_slots", [])]
            was_encrypted = bool(meta.get("was_encrypted", was_encrypted))
        else:
            _, td_entries = parse_textdata_entries(dec_td)
            _, pointer_slots = parse_scenario_text_refs(raw_sc, {off for off, _, _ in td_entries})

        text_by_offset: Dict[int, str] = {}
        for doc_info in manifest.documents:
            doc_id = str(doc_info["doc_id"])
            tr_map = translated_docs.get(doc_id)
            if not tr_map:
                continue
            doc_ir = workspace.load_document_map(doc_id)
            for unit in doc_ir.units:
                if unit.uid not in tr_map:
                    continue
                t_off = int(unit.meta.get("text_off", 0))
                if t_off >= 16:
                    text_by_offset[t_off] = tr_map[unit.uid]

        tunnel_codec: Optional[SjisTunnelCodec] = None
        if use_sjis_tunnel:
            tunnel_codec = SjisTunnelCodec.from_texts(list(text_by_offset.values()))
            replacements_by_offset = {
                t_off: tunnel_codec.encode(tr_text) for t_off, tr_text in text_by_offset.items()
            }
        else:
            replacements_by_offset = {
                t_off: encode_target_bytes(tr_text, target_encoding) for t_off, tr_text in text_by_offset.items()
            }

        new_td_bytes, offset_map = rebuild_textdata_bin(
            dec_td,
            replacements_by_offset,
            encrypt=was_encrypted,
        )
        new_sc_bytes = patch_scenario_offsets(raw_sc, pointer_slots, offset_map)

        workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
        out_td = workspace.patch_output_dir / "textdata.bin"
        out_sc = workspace.patch_output_dir / "scenario.dat"
        out_td.write_bytes(new_td_bytes)
        out_sc.write_bytes(new_sc_bytes)
        outputs: List[Path] = [out_td, out_sc]

        if tunnel_codec is not None:
            map_path = workspace.patch_output_dir / "pjadv_sjis_tunnel_map.json"
            map_path.write_text(
                json.dumps(tunnel_codec.to_audit_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            outputs.append(map_path)
            base_font = find_default_cn_font(extra_opts.get("base_font_path"))
            if base_font is not None:
                out_ttf = workspace.patch_output_dir / f"{font_family}.ttf"
                build_sjis_tunnel_ttf(
                    base_font,
                    out_ttf,
                    tunnel_codec.donor_to_cn_cp,
                    family_name=font_family,
                )
                outputs.append(out_ttf)
                uif_cfg = write_uif_config(
                    workspace.patch_output_dir,
                    family_name=font_family,
                    ttf_filename=out_ttf.name,
                )
                outputs.append(uif_cfg)
                proxy_dll = find_uif_proxy_dll(extra_opts.get("uif_dll_path"))
                if proxy_dll is not None:
                    out_dll = workspace.patch_output_dir / proxy_dll.name
                    shutil.copy2(proxy_dll, out_dll)
                    outputs.append(out_dll)
                en_reg, rs_reg = write_font_substitute_regs(
                    workspace.patch_output_dir, family_name=font_family
                )
                outputs.extend([en_reg, rs_reg])

        if repack_archive:
            src_arc = Path(manifest.game_dir) / "archive.dat"
            if src_arc.is_file():
                out_arc = workspace.patch_output_dir / "archive.dat"
                repack_pac2(
                    src_arc,
                    out_arc,
                    {"textdata.bin": new_td_bytes, "scenario.dat": new_sc_bytes},
                )
                outputs.append(out_arc)

        # IMPORTANT: Never modify SoftDenchi-protected executables (p_ark200.exe / main.bin).
        return outputs
