"""Pure-Python bidirectional adapter for Lucifen engine (LPK1 archives + SOB0 scripts).

Supports Navel / Lucifen titles such as SHUFFLE! Essence+ (SCRIPT.LPK + SHFL_EP.EXE):
  - LPK1 archive reader & writer (filename-derived keys, rol4/ror index crypto,
    Lucifen LZSS decompression, nibble-XOR 0x5D + ror4/rol content crypto, compressed trie).
  - SOB0 compiled script parser & lossless rebuilder:
      * Reads all string references via Subtable 4 (internal pointer relocation table).
      * Extracts dialogue messages ([0x00, u16_id, text, 0x00]), deduplicates speaker names
        into database/names.txt, strips/restores #SPEAKER\\VOICE$& prefixes, <N>\\ control
        prefixes, and trailing $ terminators, and extracts plain JP titles/choices.
      * Appends GBK-encoded translations to the end of the SOB0 data section and patches
        Subtable 4 offsets + body_size without moving any bytecode or jump targets.
  - Win32 executable GBK patcher (patch_lucifen_exe_gbk):
      * Patches CreateFontA / LOGFONTA SHIFTJIS_CHARSET (0x80 -> 0x86 GB2312_CHARSET),
        replaces Japanese font faces with Chinese fonts (黑体 / 宋体), and widens all
        hardcoded Shift-JIS lead-byte checks (0x81..0x9F || 0xE0..0xFC -> 0x81..0xFE)
        so GBK Chinese characters render natively without Locale Emulator.
"""

from __future__ import annotations

import re
import shutil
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

LPK_MAGIC = b"LPK1"
SOB0_MAGIC = b"SOB0"
SOB_MAGICS = (b"SOB0", b"SOB2")

_SKIP_PLAIN_STRINGS = frozenset(
    {
        "ＭＳ ゴシック",
        "ＭＳ Ｐゴシック",
        "ＭＳ 明朝",
        "ＭＳ Ｐ明朝",
    }
)

_LPK_NAME_KEY1_INIT = 0xA5B9AC6B
_LPK_NAME_KEY2_INIT = 0x9A639DE5
_LPK_ROT_PATTERN = 0x31746285

_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")

# Dialogue message prefix: #SPEAKER\VOICE$& or #SPEAKER$& or #\VOICE$&
_SPK_VOICE_RE = re.compile(r"^(#([^$\\]*)(?:\\([^$]+))?\$&)(.*)$", re.S)
# Leading inline display tag right after $& (e.g., <8>\, <16>\, <4>)
_BODY_PREFIX_RE = re.compile(r"^(<\d+>\\?)(.*)$", re.S)

# Characters not in GBK mapped to clean visual equivalents before GBK encoding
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
    "\u3000": "\u3000",
}


# ---------------------------------------------------------------------------
# Bitwise & LPK1 cryptographic primitives
# ---------------------------------------------------------------------------

def _ror32(val: int, bits: int) -> int:
    bits &= 31
    val &= 0xFFFFFFFF
    return ((val >> bits) | ((val << (32 - bits)) & 0xFFFFFFFF)) & 0xFFFFFFFF


def _rol32(val: int, bits: int) -> int:
    bits &= 31
    val &= 0xFFFFFFFF
    return (((val << bits) & 0xFFFFFFFF) | (val >> (32 - bits))) & 0xFFFFFFFF


def derive_lpk_name_keys(base_name: str) -> Tuple[int, int]:
    """Derive (file_key1, file_key2) from uppercase archive base name (without .LPK)."""
    raw = base_name.upper().encode("ascii")
    k1 = _LPK_NAME_KEY1_INIT
    k2 = _LPK_NAME_KEY2_INIT
    n = len(raw)
    for i in range(n):
        k1 ^= raw[n - 1 - i]
        k2 ^= raw[i]
        k1 = _ror32(k1, 7)
        k2 = _rol32(k2, 7)
    return k1, k2


def _xor_lpk_index(buf: bytearray, key: int) -> bytearray:
    """In-place XOR cipher for LPK1 index buffer (rol4 rot, ror key). Own inverse."""
    rot = _LPK_ROT_PATTERN
    for off in range(0, len(buf) & ~3, 4):
        rot = _rol32(rot, 4)
        val = struct.unpack_from("<I", buf, off)[0] ^ key
        struct.pack_into("<I", buf, off, val)
        key = _ror32(key, rot & 0xFF)
    return buf


def _xor_lpk_content_head(buf: bytearray, content_key: int) -> bytearray:
    """In-place XOR cipher for first <=256 bytes of LPK1 entry (ror4 rot, rol key). Own inverse."""
    dwords = min(len(buf) >> 2, 0x40)
    rot = _LPK_ROT_PATTERN
    key = content_key
    for i in range(dwords):
        off = i * 4
        rot = _ror32(rot, 4)
        val = struct.unpack_from("<I", buf, off)[0] ^ key
        struct.pack_into("<I", buf, off, val)
        key = _rol32(key, rot & 0xFF)
    return buf


def decrypt_lpk_content(data: bytearray, is_enc: int, flag_enc2: int, content_key: int) -> bytearray:
    """Decrypt LPK1 file payload (after LZSS decompression)."""
    if is_enc:
        for i in range(len(data)):
            b = data[i]
            data[i] = ((((b ^ 0xFD) & 0x0F) << 4) | ((b ^ 0x50) >> 4)) & 0xFF
    if flag_enc2:
        _xor_lpk_content_head(data, content_key)
    return data


def encrypt_lpk_content(data: bytearray, is_enc: int, flag_enc2: int, content_key: int) -> bytearray:
    """Exact inverse of decrypt_lpk_content."""
    if flag_enc2:
        _xor_lpk_content_head(data, content_key)
    if is_enc:
        for i in range(len(data)):
            y = data[i]
            orig_lo = ((y >> 4) & 0x0F) ^ 0x0D
            orig_hi = (y & 0x0F) ^ 0x05
            data[i] = ((orig_hi << 4) | orig_lo) & 0xFF
    return data


def lzss_decompress(src: bytes, unpacked_size: int) -> bytes:
    """Standard Lucifen 4096-byte ring-buffer LZSS decompressor (init=0, pos=0xFEE)."""
    ring = bytearray(4096)
    rpos = 0xFEE
    out = bytearray()
    si = 0
    slen = len(src)
    while len(out) < unpacked_size and si < slen:
        flags = src[si]
        si += 1
        for bit in range(8):
            if len(out) >= unpacked_size or si >= slen:
                break
            if flags & (1 << bit):
                b = src[si]
                si += 1
                out.append(b)
                ring[rpos] = b
                rpos = (rpos + 1) & 0xFFF
            else:
                if si + 1 >= slen:
                    break
                b1 = src[si]
                b2 = src[si + 1]
                si += 2
                offset = b1 | ((b2 & 0xF0) << 4)
                length = (b2 & 0x0F) + 3
                for _ in range(length):
                    if len(out) >= unpacked_size:
                        break
                    b = ring[offset]
                    offset = (offset + 1) & 0xFFF
                    out.append(b)
                    ring[rpos] = b
                    rpos = (rpos + 1) & 0xFFF
    return bytes(out)


# ---------------------------------------------------------------------------
# LPK1 archive reader & writer
# ---------------------------------------------------------------------------

@dataclass
class LpkEntry:
    name: str
    index: int
    is_enc: int
    offset: int
    packed_size: int
    unpacked_size: int  # 0 means uncompressed


@dataclass
class LpkArchive:
    base_name: str
    flags: int
    global_key1: int
    global_key2: int
    content_key: int
    header_key: int
    trie_raw: bytes  # bytes[0 : 10 + trie_size] of decrypted index (preserved on repack)
    entries: List[LpkEntry]
    raw_archive: bytes

    def read_entry(self, entry: LpkEntry) -> bytes:
        raw = self.raw_archive[entry.offset : entry.offset + entry.packed_size]
        if entry.unpacked_size != 0:
            buf = bytearray(lzss_decompress(raw, entry.unpacked_size))
        else:
            buf = bytearray(raw)
        decrypt_lpk_content(buf, entry.is_enc, (self.flags >> 2) & 1, self.content_key)
        return bytes(buf)

    def read_by_name(self, name: str) -> bytes:
        low = name.lower()
        for e in self.entries:
            if e.name.lower() == low:
                return self.read_entry(e)
        raise KeyError(f"LPK1 封包中未找到文件：{name}")


def parse_lpk_archive(
    raw_bytes: bytes,
    base_name: str,
    global_key1: int = 0,
    global_key2: int = 0,
) -> LpkArchive:
    """Parse a Lucifen LPK1 archive in memory."""
    if len(raw_bytes) < 12 or raw_bytes[:4] != LPK_MAGIC:
        raise ValueError("不是有效的 Lucifen LPK1 封包")

    fk1, fk2 = derive_lpk_name_keys(base_name)
    content_key = fk1 ^ global_key1
    header_key = fk2 ^ global_key2

    raw_hdr = struct.unpack_from("<I", raw_bytes, 4)[0]
    dec_hdr = raw_hdr ^ header_key
    flags = (dec_hdr >> 24) & 0xFF
    idx_val = dec_hdr & 0xFFFFFF
    idx_size = ((idx_val << 11) - 8) if (flags & 1) else idx_val
    if idx_size < 16 or 8 + idx_size > len(raw_bytes):
        raise ValueError(f"LPK1 索引尺寸异常：flags=0x{flags:02X}, idx_size={idx_size}")

    idx_buf = _xor_lpk_index(bytearray(raw_bytes[8 : 8 + idx_size]), header_key)
    file_count = struct.unpack_from("<I", idx_buf, 0)[0]
    trie_size = struct.unpack_from("<I", idx_buf, 6)[0]
    table_off = 10 + trie_size
    if table_off + file_count * 13 > len(idx_buf):
        raise ValueError(f"LPK1 索引表越界：file_count={file_count}, table_off={table_off}, len={len(idx_buf)}")

    name_by_idx: Dict[int, str] = {}

    def _walk(pos: int, prefix: str) -> None:
        cnt = idx_buf[pos]
        p = pos + 1
        for _ in range(cnt):
            ch = idx_buf[p]
            val = struct.unpack_from("<H", idx_buf, p + 1)[0]
            p += 3
            if ch == 0:
                name_by_idx[val] = prefix
            else:
                _walk(p + val, prefix + chr(ch))

    _walk(10, "")
    if len(name_by_idx) != file_count:
        raise ValueError(f"LPK1 文件名树解析数量不匹配：trie={len(name_by_idx)} != header={file_count}")

    entries: List[LpkEntry] = []
    for i in range(file_count):
        rec_off = table_off + i * 13
        is_enc = idx_buf[rec_off]
        foff, psize, usize = struct.unpack_from("<III", idx_buf, rec_off + 1)
        if flags & 1:
            foff <<= 11
        entries.append(
            LpkEntry(
                name=name_by_idx[i],
                index=i,
                is_enc=is_enc,
                offset=foff,
                packed_size=psize,
                unpacked_size=usize,
            )
        )

    return LpkArchive(
        base_name=base_name,
        flags=flags,
        global_key1=global_key1,
        global_key2=global_key2,
        content_key=content_key,
        header_key=header_key,
        trie_raw=bytes(idx_buf[:table_off]),
        entries=entries,
        raw_archive=raw_bytes,
    )


def build_lpk_trie(names: Sequence[str]) -> bytes:
    """Build Lucifen LPK1 compressed filename trie + 10-byte index prefix."""
    root: Dict[int, Any] = {}
    for idx, name in enumerate(names):
        node = root
        for b in name.lower().encode("ascii"):
            node = node.setdefault(b, {})
        node[0] = idx

    def _serialize(node: Dict[int, Any]) -> bytes:
        keys = sorted(node.keys())
        child_blobs: Dict[int, bytes] = {}
        for k in keys:
            if k != 0:
                child_blobs[k] = _serialize(node[k])

        header_len = 1 + 3 * len(keys)
        out = bytearray([len(keys)])
        sub_offset = header_len
        sub_buf = bytearray()

        for i, k in enumerate(keys):
            entry_end = 1 + 3 * (i + 1)
            if k == 0:
                val = int(node[0])
            else:
                val = sub_offset - entry_end
                if val > 0xFFFF:
                    raise ValueError(f"LPK1 Trie 相对偏移超过 16-bit 范围：{val}")
                blob = child_blobs[k]
                sub_buf.extend(blob)
                sub_offset += len(blob)
            out.append(k)
            out.extend(struct.pack("<H", val))

        out.extend(sub_buf)
        return bytes(out)

    trie_bytes = _serialize(root)
    return struct.pack("<IHI", len(names), 0, len(trie_bytes)) + trie_bytes


def build_lpk_archive(
    entries_data: Sequence[Tuple[str, bytes]],
    base_name: str,
    *,
    flags: int = 0x1E,
    is_enc: int = 1,
    global_key1: int = 0,
    global_key2: int = 0,
) -> bytes:
    """Build a fresh uncompressed LPK1 archive from (filename, plain_bytes) pairs."""
    # Ensure aligned flag (bit 0) is cleared for byte-exact offsets
    clean_flags = flags & ~1
    fk1, fk2 = derive_lpk_name_keys(base_name)
    content_key = fk1 ^ global_key1
    header_key = fk2 ^ global_key2
    flag_enc2 = (clean_flags >> 2) & 1

    names = [n for n, _ in entries_data]
    trie_prefix = build_lpk_trie(names)
    idx_size = len(trie_prefix) + len(entries_data) * 13
    data_start = 8 + idx_size

    table = bytearray()
    payload = bytearray()
    cur_off = data_start

    for _name, plain in entries_data:
        enc_buf = encrypt_lpk_content(bytearray(plain), is_enc, flag_enc2, content_key)
        table.append(is_enc & 0xFF)
        table.extend(struct.pack("<III", cur_off, len(enc_buf), 0))
        payload.extend(enc_buf)
        cur_off += len(enc_buf)

    idx_plain = bytearray(trie_prefix) + table
    idx_enc = _xor_lpk_index(idx_plain, header_key)
    dec_hdr = ((clean_flags & 0xFF) << 24) | (len(idx_enc) & 0xFFFFFF)
    enc_hdr = dec_hdr ^ header_key

    return LPK_MAGIC + struct.pack("<I", enc_hdr) + bytes(idx_enc) + bytes(payload)


def repack_lpk_archive(
    orig: LpkArchive,
    modified_files: Dict[str, bytes],
) -> bytes:
    """
    Repack an existing LPK1 archive, copying untouched entries verbatim (preserving
    original LZSS compression) and storing modified entries uncompressed with exact
    LPK1 encryption. Preserves the original trie byte-for-byte.
    """
    clean_flags = orig.flags & ~1
    flag_enc2 = (clean_flags >> 2) & 1
    mod_lower = {k.lower(): v for k, v in modified_files.items()}

    idx_size = len(orig.trie_raw) + len(orig.entries) * 13
    cur_off = 8 + idx_size

    table = bytearray()
    payload = bytearray()

    for entry in orig.entries:
        low = entry.name.lower()
        if low in mod_lower:
            plain = mod_lower[low]
            enc_buf = encrypt_lpk_content(bytearray(plain), entry.is_enc, flag_enc2, orig.content_key)
            table.append(entry.is_enc & 0xFF)
            table.extend(struct.pack("<III", cur_off, len(enc_buf), 0))
            payload.extend(enc_buf)
            cur_off += len(enc_buf)
        else:
            raw_chunk = orig.raw_archive[entry.offset : entry.offset + entry.packed_size]
            table.append(entry.is_enc & 0xFF)
            table.extend(struct.pack("<III", cur_off, entry.packed_size, entry.unpacked_size))
            payload.extend(raw_chunk)
            cur_off += len(raw_chunk)

    idx_plain = bytearray(orig.trie_raw) + table
    idx_enc = _xor_lpk_index(idx_plain, orig.header_key)
    dec_hdr = ((clean_flags & 0xFF) << 24) | (len(idx_enc) & 0xFFFFFF)
    enc_hdr = dec_hdr ^ orig.header_key

    return LPK_MAGIC + struct.pack("<I", enc_hdr) + bytes(idx_enc) + bytes(payload)


# ---------------------------------------------------------------------------
# SOB0 compiled script parser & lossless rebuilder
# ---------------------------------------------------------------------------

@dataclass
class Sob0Script:
    subtables: List[List[Tuple[int, int]]]
    code_size: int
    body: bytes
    magic: bytes = SOB0_MAGIC


def parse_sob0(sob_bytes: bytes) -> Sob0Script:
    """Parse a Lucifen SOB0/SOB2 compiled script."""
    if len(sob_bytes) < 16 or sob_bytes[:4] not in SOB_MAGICS:
        raise ValueError("不是有效的 SOB0/SOB2 脚本")
    magic = sob_bytes[:4]
    header_tables_size = struct.unpack_from("<I", sob_bytes, 4)[0]
    code_hdr = 8 + header_tables_size
    if code_hdr + 8 > len(sob_bytes):
        raise ValueError(f"SOB0 头部尺寸越界：{header_tables_size}")

    subtables: List[List[Tuple[int, int]]] = []
    pos = 8
    while pos < code_hdr:
        cnt = struct.unpack_from("<I", sob_bytes, pos)[0]
        pos += 4
        entries = [struct.unpack_from("<II", sob_bytes, pos + i * 8) for i in range(cnt)]
        pos += cnt * 8
        subtables.append(entries)
    if pos != code_hdr:
        raise ValueError(f"SOB0 子表对齐异常：{pos} != {code_hdr}")

    code_size, body_size = struct.unpack_from("<II", sob_bytes, code_hdr)
    body = sob_bytes[code_hdr + 8 :]
    if len(body) != body_size:
        raise ValueError(f"SOB0 正文长度不匹配：{len(body)} != {body_size}")
    return Sob0Script(subtables=subtables, code_size=code_size, body=body, magic=magic)


def serialize_sob0(sob: Sob0Script) -> bytes:
    """Serialize a Sob0Script back into binary SOB0/SOB2 bytes."""
    tables_buf = bytearray()
    for tbl in sob.subtables:
        tables_buf.extend(struct.pack("<I", len(tbl)))
        for a, b in tbl:
            tables_buf.extend(struct.pack("<II", a, b))
    header = sob.magic + struct.pack("<I", len(tables_buf)) + bytes(tables_buf)
    body_hdr = struct.pack("<II", sob.code_size, len(sob.body))
    return header + body_hdr + sob.body


def _encode_gbk_safe(text: str) -> bytes:
    """Always encode text in GBK (never cp932 fallback) to match GB2312_CHARSET exe."""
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


def _extract_sob0_items(sob: Sob0Script) -> List[Dict[str, Any]]:
    """
    Extract translatable dialogue messages and plain JP strings from a Sob0Script
    in chronological execution order (sorted by code offset a in Subtable 4).
    """
    if len(sob.subtables) < 5:
        return []

    relocs = sorted(
        [(a, b) for a, b in sob.subtables[4] if sob.code_size <= b < len(sob.body)],
        key=lambda item: item[0],
    )
    items: List[Dict[str, Any]] = []
    seen_b: set = set()
    body = sob.body

    for _a, b in relocs:
        if b in seen_b:
            continue
        seen_b.add(b)

        if body[b] == 0 and b + 3 < len(body) and body[b + 3] != 0:
            # Dialogue message record: [0x00, msg_id_u16_le, cp932_text, 0x00]
            end = body.find(b"\x00", b + 3)
            if end <= b + 3:
                continue
            raw_str = body[b + 3 : end].decode("cp932", errors="replace")
            if not _JP_CHAR_RE.search(raw_str):
                continue
            msg_id = struct.unpack_from("<H", body, b + 1)[0]

            speaker: Optional[str] = None
            voice_id: Optional[str] = None
            has_hash_prefix = False
            rest = raw_str

            m_spk = _SPK_VOICE_RE.match(raw_str)
            if m_spk:
                has_hash_prefix = True
                spk_raw = m_spk.group(2)
                voice_id = m_spk.group(3)
                speaker = spk_raw if spk_raw else None
                rest = m_spk.group(4)

            body_suffix = ""
            if rest.endswith("$"):
                body_suffix = "$"
                rest = rest[:-1]

            body_prefix = ""
            m_pre = _BODY_PREFIX_RE.match(rest)
            if m_pre:
                body_prefix = m_pre.group(1)
                rest = m_pre.group(2)

            # Convert Lucifen inline '\' linebreaks into '\n' for clean multi-line IR
            clean_text = rest.replace("\\", "\n")
            if not clean_text.strip():
                continue

            items.append(
                {
                    "kind": "message",
                    "body_offset": b,
                    "msg_id": msg_id,
                    "speaker": speaker,
                    "voice_id": voice_id,
                    "has_hash_prefix": has_hash_prefix,
                    "body_prefix": body_prefix,
                    "body_suffix": body_suffix,
                    "text": clean_text,
                }
            )
        elif body[b] != 0:
            # Plain null-terminated string (chapter title / choice / UI popup)
            end = body.find(b"\x00", b)
            if end <= b:
                continue
            try:
                raw_str = body[b:end].decode("cp932", errors="strict")
            except UnicodeDecodeError:
                # Skip binary blobs misreferenced in Subtable 4 (e.g. logo animation data)
                continue
            if any(ord(ch) < 0x20 and ch not in ("\r", "\n", "\t") for ch in raw_str):
                continue
            if raw_str in _SKIP_PLAIN_STRINGS:
                continue
            if not _JP_CHAR_RE.search(raw_str):
                continue
            items.append(
                {
                    "kind": "plain",
                    "body_offset": b,
                    "speaker": None,
                    "text": raw_str,
                }
            )

    return items


def rebuild_sob0_with_translations(
    sob: Sob0Script,
    offset_updates: Dict[int, Dict[str, Any]],
    speaker_map: Dict[str, str],
) -> Sob0Script:
    """
    Losslessly rebuild a Sob0Script by appending translated strings to the end of
    sob.body and updating Subtable 4 pointer offsets. Zero bytecode or jump offsets change.
    """
    if not offset_updates:
        return sob

    new_body = bytearray(sob.body)
    old_to_new_off: Dict[int, int] = {}

    for old_b, upd in offset_updates.items():
        new_off = len(new_body)
        kind = upd["kind"]
        tr_text = str(upd["translated"])

        if kind == "message":
            msg_id = int(upd["msg_id"])
            has_hash = bool(upd.get("has_hash_prefix"))
            orig_spk = upd.get("speaker")
            voice_id = upd.get("voice_id")
            body_prefix = str(upd.get("body_prefix") or "")
            body_suffix = str(upd.get("body_suffix") or "$")

            prefix_str = ""
            if has_hash:
                tr_spk = speaker_map.get(orig_spk, orig_spk) if orig_spk else ""
                if voice_id:
                    prefix_str = f"#{tr_spk}\\{voice_id}$&"
                else:
                    prefix_str = f"#{tr_spk}$&"

            rebuilt_str = prefix_str + body_prefix + tr_text.replace("\n", "\\") + body_suffix
            encoded = _encode_gbk_safe(rebuilt_str)
            new_body.append(0)
            new_body.extend(struct.pack("<H", msg_id))
            new_body.extend(encoded)
            new_body.append(0)
        else:
            encoded = _encode_gbk_safe(tr_text)
            new_body.extend(encoded)
            new_body.append(0)

        old_to_new_off[old_b] = new_off

    # Update Subtable 4 offsets pointing to replaced strings
    new_subtables: List[List[Tuple[int, int]]] = []
    for ti, tbl in enumerate(sob.subtables):
        if ti == 4:
            new_tbl = [(a, old_to_new_off.get(b, b)) for a, b in tbl]
            new_subtables.append(new_tbl)
        else:
            new_subtables.append(list(tbl))

    return Sob0Script(
        subtables=new_subtables,
        code_size=sob.code_size,
        body=bytes(new_body),
        magic=sob.magic,
    )


_HALFWIDTH_KANA_RE = re.compile(r"[\uFF61-\uFF9F]")

_VOICEINF_DEFAULT_NAME_MAP: Dict[str, str] = {
    "リシアンサス": "莉西安萨斯",
    "ネリネ": "奈莉奈",
    "芙蓉 楓": "芙蓉 枫",
    "時雨 亜沙": "时雨 亚沙",
    "プリムラ": "普莉姆拉",
    "麻弓＝タイム": "麻弓＝百里香",
    "カレハ": "枯叶",
    "八重 桜": "八重 樱",
    "デイジー": "黛西",
    "キキョウ": "桔梗",
    "ツボミ": "蕾",
    "紅薔薇 撫子": "红蔷薇 抚子",
    "瑠璃": "琉璃",
    "マツリ": "祭",
    "エリカ": "艾丽卡",
    "時雨 亜麻": "时雨 亚麻",
    "セージ": "塞奇",
    "サイネリア": "瓜叶菊",
    "緑葉 樹": "绿叶 树",
    "神王": "神王",
    "魔王": "魔王",
    "その他・女": "其他·女",
    "その他・男": "其他·男",
    "？？？": "？？？",
}


def _is_likely_already_gbk(raw_bytes: bytes, cp932_text: str) -> bool:
    """
    Detect bytes that are already valid GBK (e.g. full-width punctuation 0xA3 0xA1
    or GBK CJK 0xB0..0xF7) which CP932 would mis-decode into half-width katakana.
    """
    if not _HALFWIDTH_KANA_RE.search(cp932_text):
        return False
    try:
        gbk_text = raw_bytes.decode("gbk", errors="strict")
    except UnicodeDecodeError:
        return False
    return not _HALFWIDTH_KANA_RE.search(gbk_text)


def patch_voiceinf_dat_gbk(
    raw_bytes: bytes,
    custom_map: Optional[Dict[str, str]] = None,
) -> Tuple[bytes, int]:
    """
    Parse Lucifen `voiceinf.dat` binary table and convert character voice list
    display names from CP932 to GBK (applying built-in + custom name mappings).

    Binary layout (verified against SHUFFLE! Essence+):
      - uint8 ext_len + bytes[ext_len]          (e.g. 0x04 + b"OGG\\x00")
      - uint32 total_tag_count
      - uint32 group_count
      - For each group:
          - uint8 name_len + bytes[name_len]    (null-terminated CP932 display name)
          - uint8 sub_len  + bytes[sub_len]     (optional alias/flag string, 0 or 1+ bytes)
          - uint32 tag_count
          - tag_count * (uint8 tag_len + bytes[tag_len])  (ASCII voice prefix tags)

    Idempotent: calling on an already-patched `voiceinf.dat` returns (raw_bytes, 0).
    """
    if len(raw_bytes) < 10:
        return raw_bytes, 0

    mapping: Dict[str, str] = dict(_VOICEINF_DEFAULT_NAME_MAP)
    if custom_map:
        for k, v in custom_map.items():
            if k and v:
                mapping[str(k)] = str(v)
    target_gbk_set = {_encode_gbk_safe(v) for v in mapping.values()}

    pos = 0
    ext_len = raw_bytes[pos]
    pos += 1
    if pos + ext_len + 8 > len(raw_bytes):
        return raw_bytes, 0
    ext_raw = raw_bytes[pos : pos + ext_len]
    pos += ext_len
    total_tags, grp_cnt = struct.unpack_from("<II", raw_bytes, pos)
    pos += 8

    out = bytearray()
    out.append(ext_len)
    out.extend(ext_raw)
    out.extend(struct.pack("<II", total_tags, grp_cnt))

    patched = 0
    for _ in range(grp_cnt):
        if pos >= len(raw_bytes):
            return raw_bytes, 0
        nlen = raw_bytes[pos]
        pos += 1
        if nlen == 0 or pos + nlen > len(raw_bytes):
            return raw_bytes, 0
        name_seg = raw_bytes[pos : pos + nlen]
        pos += nlen

        if pos >= len(raw_bytes):
            return raw_bytes, 0
        slen = raw_bytes[pos]
        pos += 1
        if pos + slen + 4 > len(raw_bytes):
            return raw_bytes, 0
        sub_seg = raw_bytes[pos : pos + slen]
        pos += slen

        tcnt = struct.unpack_from("<I", raw_bytes, pos)[0]
        pos += 4
        tags_start = pos
        for _ in range(tcnt):
            if pos >= len(raw_bytes):
                return raw_bytes, 0
            tlen = raw_bytes[pos]
            pos += 1
            if pos + tlen > len(raw_bytes):
                return raw_bytes, 0
            pos += tlen
        tags_raw = raw_bytes[tags_start:pos]

        # Convert null-terminated display name safely
        new_name_seg = name_seg
        if name_seg.endswith(b"\x00"):
            name_raw = name_seg[:-1]
            if name_raw and not all(b < 0x80 for b in name_raw) and name_raw not in target_gbk_set:
                try:
                    cp_text = name_raw.decode("cp932", errors="strict")
                except UnicodeDecodeError:
                    cp_text = ""
                if cp_text and not _is_likely_already_gbk(name_raw, cp_text):
                    dst_text = mapping.get(cp_text, cp_text)
                    gbk_bytes = _encode_gbk_safe(dst_text)
                    if gbk_bytes != name_raw and len(gbk_bytes) + 1 <= 255:
                        new_name_seg = gbk_bytes + b"\x00"
                        patched += 1

        out.append(len(new_name_seg))
        out.extend(new_name_seg)
        out.append(slen)
        out.extend(sub_seg)
        out.extend(struct.pack("<I", tcnt))
        out.extend(tags_raw)

    # Preserve any trailing bytes verbatim if present
    if pos < len(raw_bytes):
        out.extend(raw_bytes[pos:])

    if patched == 0:
        return raw_bytes, 0
    return bytes(out), patched


def patch_ll_app_inf_gbk(inf_bytes: bytes) -> Tuple[bytes, int]:
    """
    Convert Shift-JIS length-prefixed title strings inside Lucifen ll_app.inf
    to equal-length GBK bytes so full-width punctuation (e.g. ！/＋) renders
    cleanly in the Win32 window title bar under GBK.

    Idempotent: already-GBK strings (e.g. containing 0xA3 0xA1 / 0xA3 0xAB) are
    detected and left untouched, returning (inf_bytes, 0) on repeated calls.
    """
    if len(inf_bytes) < 6:
        return inf_bytes, 0
    buf = bytearray(inf_bytes)
    pos = 3
    patched = 0
    while pos < len(buf):
        slen = buf[pos]
        if slen == 0:
            break
        end = pos + 1 + slen
        if end > len(buf):
            break
        raw_seg = bytes(buf[pos + 1 : end])
        if raw_seg.endswith(b"\x00"):
            text_bytes = raw_seg[:-1]
            if text_bytes and not all(b < 0x80 for b in text_bytes):
                try:
                    text = text_bytes.decode("cp932", errors="strict")
                except UnicodeDecodeError:
                    text = ""
                if text and not _is_likely_already_gbk(text_bytes, text):
                    gbk_bytes = _encode_gbk_safe(text)
                    if (
                        len(gbk_bytes) == len(text_bytes)
                        and gbk_bytes != text_bytes
                        and gbk_bytes.count(b"?") <= text.count("?")
                    ):
                        buf[pos + 1 : end - 1] = gbk_bytes
                        patched += 1
        pos = end
    if patched == 0:
        return inf_bytes, 0
    return bytes(buf), patched


# ---------------------------------------------------------------------------
# Win32 Executable GBK Patch (SHFL_EP.EXE)
# ---------------------------------------------------------------------------

# CreateFontA(..., fdwCharSet=0x80 SHIFTJIS_CHARSET, ...) -> 0x86 GB2312_CHARSET
_LUCIFEN_CREATEFONT_PAT = re.compile(
    rb"\x6A\x00\x6A\x00\x6A\x00\x6A\x00\x68\x80\x00\x00\x00(?=\x6A.\x6A.\x6A.\x6A)"
)
# LOGFONTA initializer: mov dword [edx+0x1C], 0x190; mov byte [edx+0x23], 0x80
_LUCIFEN_LOGFONT_SIG = b"\xC7\x42\x1C\x90\x01\x00\x00\xC6\x42\x23\x80"
_LUCIFEN_LOGFONT_REPL = b"\xC7\x42\x1C\x90\x01\x00\x00\xC6\x42\x23\x86"

# Exact 4-compare Shift-JIS lead-byte check patterns in .text:
#   cmp al, 0x81 .. cmp al, 0x9F .. cmp al, 0xE0 .. cmp al, 0xFC
# Widened to GBK lead-byte range: 0x81..0xFE (0x9F -> 0xFE, 0xFC -> 0xFE)
_SJIS_AL_RE = re.compile(
    rb"(\x3C\x81.{1,10}\x3C)(\x9F)(.{1,16}\x3C\xE0.{1,10}\x3C)([\xFA-\xFD])",
    re.S,
)
_SJIS_R8_RE = re.compile(
    rb"(\x80(.)\x81.{1,10}\x80\2)(\x9F)(.{1,16}\x80\2\xE0.{1,10}\x80\2)([\xFA-\xFD])",
    re.S,
)

_LUCIFEN_FONT_REPLACEMENTS: List[Tuple[bytes, bytes]] = [
    ("ＭＳ ゴシック".encode("cp932") + b"\x00", "黑体".encode("gbk") + b"\x00"),
    ("ＭＳ Ｐゴシック".encode("cp932") + b"\x00", "黑体".encode("gbk") + b"\x00"),
    ("ＭＳ Ｐ明朝".encode("cp932") + b"\x00", "宋体".encode("gbk") + b"\x00"),
]

# Contiguous 7-entry weekday table in .rdata ("日\0月\0火\0水\0木\0金\0土\0", 21 bytes)
_LUCIFEN_WEEKDAY_TABLE_SJIS = b"".join(
    ch.encode("cp932") + b"\x00" for ch in ("日", "月", "火", "水", "木", "金", "土")
)
_LUCIFEN_WEEKDAY_TABLE_GBK = b"".join(
    ch.encode("gbk") + b"\x00" for ch in ("日", "一", "二", "三", "四", "五", "六")
)

# In-place Shift-JIS -> GBK UI string replacements in Lucifen executables.
# Hard invariant: len(gbk_bytes) <= len(sjis_bytes) for every entry; padded with \x00.
_LUCIFEN_UI_TEXT_PAIRS: List[Tuple[str, str]] = [
    # Save / Load date & timestamp
    ("%s【記録日時 %s】", "%s【记录时间 %s】"),
    ("%d月%d日(%s):", "%d月%d日(%s):"),
    ("%s月%s日(%s)", "%s月%s日(%s)"),
    ("？？？", "？？？"),
    # Standalone fullwidth brackets / quotes (used in save/load confirm dialogs)
    ("『", "『"),
    ("』", "』"),
    ("【", "【"),
    ("】", "】"),
    # Config preview title string (SHUFFLE!)
    ("ＳＨＵＦＦＬＥ！", "ＳＨＵＦＦＬＥ！"),
    # Exit confirmation dialog
    ("『%s』\nを終了しますか？", "『%s』\n确定要退出吗？"),
    # Detailed system settings & mouse/button dropdowns
    ("入力・その他設定", "输入与其他设置"),
    ("デフォルト設定に戻す", "恢复默认设置"),
    ("ボタン%d", "按键%d"),
    ("ロード", "读取"),
    ("セーブ", "保存"),
    ("次の選択肢までスキップ", "跳至下一选项"),
    ("オートプレイ", "自动播放"),
    ("ウィンドウを消去", "隐藏对话框"),
    ("システムメニュー", "系统菜单"),
    ("割り当て無し", "未分配"),
    ("-画面設定- %s", "-画面设置- %s"),
    ("ログを保存", "保存日志"),
    ("エラー", "错误"),
    ("使用する", "使用"),
    ("使用しない", "不使用"),
    ("有効", "启用"),
    ("無効", "禁用"),
    ("不明", "未知"),
    ("ウィンドウモード", "窗口模式"),
    ("「Navel」のWebページを表示します。\nよろしいですか？", "即将打开「Navel」官网页面。\n确定吗？"),
    (
        "現在の状態で画面モード変更は行えません。\r\n行える状態になってから再度、実行して下さい。",
        "当前状态无法切换画面模式。\r\n请稍后再试。",
    ),
    ("クリップボードにシステム情報をコピーしました。", "已将系统信息复制到剪贴板。"),
    ("システム情報をファイルに保存しました。", "系统信息已保存到文件。"),
]

_LUCIFEN_UI_REPLACEMENTS: List[Tuple[bytes, bytes]] = [
    (_LUCIFEN_WEEKDAY_TABLE_SJIS, _LUCIFEN_WEEKDAY_TABLE_GBK),
] + [
    (src.encode("cp932") + b"\x00", dst.encode("gbk") + b"\x00")
    for src, dst in _LUCIFEN_UI_TEXT_PAIRS
]


def patch_lucifen_exe_gbk(exe_bytes: bytes) -> Tuple[bytes, Dict[str, int]]:
    """
    Patch Lucifen Win32 executable (e.g. SHFL_EP.EXE) for native GBK Chinese rendering:
      - CreateFontA & LOGFONTA lfCharSet: SHIFTJIS_CHARSET (0x80) -> GB2312_CHARSET (0x86)
      - Shift-JIS lead-byte range checks (0x81..0x9F || 0xE0..0xFC) -> GBK (0x81..0xFE)
      - Hardcoded Japanese font faces -> Chinese font faces (黑体 / 宋体)
      - Hardcoded Shift-JIS UI strings (save/load dates, weekdays, exit prompt, settings)
        -> equal-or-shorter GBK Chinese strings (zero-padded in-place, idempotent)
    """
    buf = bytearray(exe_bytes)
    stats = {
        "createfont_patched": 0,
        "logfont_patched": 0,
        "sjis_checks_patched": 0,
        "fonts_patched": 0,
        "ui_strings_patched": 0,
    }

    # Restrict code patches to .text section when PE header is valid
    code_end = len(buf)
    try:
        if buf[:2] == b"MZ" and len(buf) > 0x40:
            pe_off = struct.unpack_from("<I", buf, 0x3C)[0]
            if buf[pe_off : pe_off + 4] == b"PE\x00\x00":
                opt_sz = struct.unpack_from("<H", buf, pe_off + 20)[0]
                sec_off = pe_off + 24 + opt_sz
                rsize, rptr = struct.unpack_from("<II", buf, sec_off + 16)
                if rptr + rsize <= len(buf):
                    code_end = rptr + rsize
    except Exception:
        pass

    code_slice = bytes(buf[:code_end])

    # 1. CreateFontA 0x80 -> 0x86
    for m in _LUCIFEN_CREATEFONT_PAT.finditer(code_slice):
        # 0x80 is at offset +9 inside the match
        buf[m.start() + 9] = 0x86
        stats["createfont_patched"] += 1

    # 2. LOGFONTA lfCharSet 0x80 -> 0x86
    pos = 0
    while True:
        idx = buf.find(_LUCIFEN_LOGFONT_SIG, pos, code_end)
        if idx < 0:
            break
        buf[idx : idx + len(_LUCIFEN_LOGFONT_SIG)] = _LUCIFEN_LOGFONT_REPL
        stats["logfont_patched"] += 1
        pos = idx + len(_LUCIFEN_LOGFONT_REPL)

    # 3. Shift-JIS lead-byte checks -> GBK (0x9F -> 0xFE, 0xFA..0xFD -> 0xFE)
    for rx, g_9f, g_fc in [(_SJIS_AL_RE, 2, 4), (_SJIS_R8_RE, 3, 5)]:
        for m in rx.finditer(code_slice):
            buf[m.start(g_9f)] = 0xFE
            buf[m.start(g_fc)] = 0xFE
            stats["sjis_checks_patched"] += 1

    # 4. Japanese font names -> Chinese font names
    for sjis_b, gbk_b in _LUCIFEN_FONT_REPLACEMENTS:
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

    # 5. Hardcoded Shift-JIS UI strings -> equal-or-shorter GBK Chinese strings
    #    Search only outside .text when PE header is valid to avoid touching machine code.
    data_start = code_end if code_end < len(buf) else 0
    for sjis_b, gbk_b in _LUCIFEN_UI_REPLACEMENTS:
        if len(gbk_b) > len(sjis_b) or sjis_b == gbk_b:
            continue
        repl = gbk_b.ljust(len(sjis_b), b"\x00")
        pos = data_start
        while True:
            idx = buf.find(sjis_b, pos)
            if idx < 0:
                break
            buf[idx : idx + len(sjis_b)] = repl
            stats["ui_strings_patched"] += 1
            pos = idx + len(sjis_b)

    return bytes(buf), stats


# ---------------------------------------------------------------------------
# Route/chapter grouping & detection helpers
# ---------------------------------------------------------------------------

def _sob_group_key(sob_name: str) -> str:
    """Group hundreds of scenario .sob files into clean route/month documents."""
    stem = Path(sob_name).stem.lower()
    if re.match(r"^\d{4}_", stem):
        return f"common_{stem[:2]}"
    m_chap = re.match(r"^(s\d{2}[a-z]?)_", stem)
    if m_chap:
        return f"chapter_{m_chap.group(1)}"
    if stem.startswith("h_"):
        return "bonus_h"
    if stem.startswith("end_"):
        return "endings"
    m = re.match(r"^([a-z]+)", stem)
    prefix = m.group(1) if m else "misc"
    if prefix in ("cs", "day", "sak", "tub", "nad", "kar", "may", "rur", "asa", "kae", "lis", "ner", "pri"):
        return f"route_{prefix}"
    return "misc"


def _probe_lucifen_script_lpk(game_dir: Path) -> Optional[Dict[str, Any]]:
    """Detect SCRIPT.LPK (LPK1) with SOB0 scripts in game_dir."""
    lpk_fp: Optional[Path] = None
    for cand in sorted(game_dir.iterdir()):
        if cand.is_file() and cand.name.upper() == "SCRIPT.LPK":
            lpk_fp = cand
            break
    if lpk_fp is None:
        return None
    try:
        raw = lpk_fp.read_bytes()
        if raw[:4] != LPK_MAGIC:
            return None
        arc = parse_lpk_archive(raw, base_name=lpk_fp.stem)
    except Exception:
        return None

    sob_entries = [e for e in arc.entries if e.name.lower().endswith(".sob")]
    if not sob_entries:
        return None
    # Verify at least one SOB0 script decodes cleanly
    sob0_verified = False
    for e in sob_entries[:25]:
        try:
            d = arc.read_entry(e)
            if d[:4] == SOB0_MAGIC:
                parse_sob0(d)
                sob0_verified = True
                break
        except Exception:
            continue
    if not sob0_verified:
        return None

    return {
        "lpk_file": lpk_fp.name,
        "base_name": lpk_fp.stem.upper(),
        "total_entries": len(arc.entries),
        "sob_count": len(sob_entries),
    }


# ---------------------------------------------------------------------------
# GameAdapter implementation
# ---------------------------------------------------------------------------

class LucifenLpkAdapter(GameAdapter):
    """Pure-Python bidirectional adapter for Lucifen LPK1/SOB0 ADV engine."""

    name = "lucifen_lpk"
    family = "adv"
    priority = 19

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        info = _probe_lucifen_script_lpk(game_dir)
        if not info:
            return None
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=f"Lucifen LPK1/SOB0 ({info['lpk_file']}, {info['sob_count']} .sob)",
            confidence=0.97,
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
        info = _probe_lucifen_script_lpk(game_dir)
        if not info:
            raise FileNotFoundError(f"未在 {game_dir} 检测到有效的 Lucifen SCRIPT.LPK/SOB0 封包")

        lpk_file = str(info["lpk_file"])
        base_name = str(info["base_name"])
        src_lpk = game_dir / lpk_file
        unpacked_dir = workspace.unpacked_dir
        unpacked_dir.mkdir(parents=True, exist_ok=True)
        dst_lpk = unpacked_dir / lpk_file
        shutil.copy2(src_lpk, dst_lpk)

        # Also backup original Lucifen main executable(s) to 01_unpacked/ so later
        # re-injects still have clean unpatched binaries even after deployment.
        for exe_fp in sorted(p for p in game_dir.iterdir() if p.is_file() and p.suffix.lower() == ".exe"):
            try:
                _, pstats = patch_lucifen_exe_gbk(exe_fp.read_bytes())
                if pstats["sjis_checks_patched"] > 0 and (
                    pstats["createfont_patched"] > 0 or pstats["logfont_patched"] > 0
                ):
                    shutil.copy2(exe_fp, unpacked_dir / exe_fp.name)
            except Exception:
                continue

        arc = parse_lpk_archive(dst_lpk.read_bytes(), base_name=base_name)

        unique_speakers: "OrderedDict[str, int]" = OrderedDict()
        grouped_units: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

        sob_entries = sorted(
            [e for e in arc.entries if e.name.lower().endswith(".sob")],
            key=lambda e: e.name.lower(),
        )

        for entry in sob_entries:
            raw_sob = arc.read_entry(entry)
            if raw_sob[:4] not in SOB_MAGICS:
                continue
            try:
                sob = parse_sob0(raw_sob)
            except Exception:
                continue
            items = _extract_sob0_items(sob)
            if not items:
                continue

            gkey = _sob_group_key(entry.name)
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
                        MarkerEntry(before_uid=uid, text=f"---------- 【{lpk_file} :: {entry.name}】 ----------")
                    )
                    file_first = False

                text = str(item["text"])
                kind = str(item["kind"])
                field_name = "dialogue" if kind == "message" else "title_or_choice"
                ctx = (
                    f"{entry.name}#M{item['msg_id']}"
                    if kind == "message"
                    else f"{entry.name}@0x{item['body_offset']:X}"
                )
                unit_meta: Dict[str, Any] = {
                    "lpk_file": lpk_file,
                    "sob_name": entry.name,
                    "kind": kind,
                    "body_offset": int(item["body_offset"]),
                }
                if kind == "message":
                    unit_meta.update(
                        {
                            "msg_id": int(item["msg_id"]),
                            "speaker": spk,
                            "voice_id": item.get("voice_id"),
                            "has_hash_prefix": bool(item.get("has_hash_prefix")),
                            "body_prefix": str(item.get("body_prefix") or ""),
                            "body_suffix": str(item.get("body_suffix") or "$"),
                        }
                    )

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
                    source_file=lpk_file,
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
                    source_file=lpk_file,
                    token_profile="adv",
                    encoding="utf-8",
                    units=bucket["units"],
                    markers=bucket["markers"],
                    meta={"lpk_file": lpk_file, "group": gkey},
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
            engine_label="Lucifen LPK1/SOB0 (ADV)",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={"lpk_file": lpk_file, "base_name": base_name},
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
        lpk_file = str(manifest.adapter_meta.get("lpk_file") or "SCRIPT.LPK")
        base_name = str(manifest.adapter_meta.get("base_name") or Path(lpk_file).stem.upper())

        src_lpk = workspace.unpacked_dir / lpk_file
        if not src_lpk.is_file():
            raise FileNotFoundError(f"缺少原始封包备份：{src_lpk}")

        partial = bool((options.extra if options and options.extra else {}).get("partial", False))
        docs = workspace.load_all_document_maps()
        speaker_map: Dict[str, str] = {}
        # Pass 1: collect speaker name translations first so Pass 2 can detect speaker-only changes
        for doc in docs:
            if doc.doc_id not in translated_docs:
                if partial:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                if unit.meta.get("op") == "speaker_name":
                    speaker_map[str(unit.meta["orig_speaker"])] = uid_map[unit.uid]

        # Pass 2: collect ONLY actually modified entries (unchanged .sob files stay untouched in LPK1)
        # sob_name -> body_offset -> update payload
        updates_by_sob: Dict[str, Dict[int, Dict[str, Any]]] = {}
        for doc in docs:
            uid_map = translated_docs.get(doc.doc_id)
            if uid_map is None and not partial:
                continue
            for unit in doc.units:
                if unit.meta.get("op") == "speaker_name":
                    continue
                tr = uid_map[unit.uid] if uid_map is not None else unit.source
                orig_spk = unit.meta.get("speaker")
                spk_changed = bool(orig_spk and speaker_map.get(orig_spk, orig_spk) != orig_spk)
                if tr == unit.source and not spk_changed:
                    continue
                sob_name = str(unit.meta["sob_name"])
                body_off = int(unit.meta["body_offset"])
                payload = dict(unit.meta)
                payload["translated"] = tr
                updates_by_sob.setdefault(sob_name, {})[body_off] = payload

        orig_arc = parse_lpk_archive(src_lpk.read_bytes(), base_name=base_name)
        prog_cb = options.progress_cb if (options is not None and callable(options.progress_cb)) else None

        modified_sobs: Dict[str, bytes] = {}
        target_sobs = sorted(updates_by_sob.keys())
        total_sobs = len(target_sobs)

        for idx, sob_name in enumerate(target_sobs, start=1):
            raw_sob = orig_arc.read_by_name(sob_name)
            sob = parse_sob0(raw_sob)
            rebuilt = rebuild_sob0_with_translations(sob, updates_by_sob[sob_name], speaker_map)
            rebuilt_bytes = serialize_sob0(rebuilt)
            # Immediate self-verification
            parse_sob0(rebuilt_bytes)
            modified_sobs[sob_name] = rebuilt_bytes
            if prog_cb is not None and (idx % 20 == 0 or idx == total_sobs):
                try:
                    prog_cb(idx, total_sobs, sob_name)
                except Exception:
                    pass

        # Patch ll_app.inf window title punctuation (CP932 -> equal-length GBK) if present
        try:
            orig_inf = orig_arc.read_by_name("ll_app.inf")
            patched_inf, inf_patched = patch_ll_app_inf_gbk(orig_inf)
            if inf_patched > 0:
                modified_sobs["ll_app.inf"] = patched_inf
        except KeyError:
            pass

        # Patch voiceinf.dat character voice list (CP932 -> GBK) if present
        try:
            orig_voiceinf = orig_arc.read_by_name("voiceinf.dat")
            translated_speakers = {k: v for k, v in speaker_map.items() if v and v != k}
            patched_voiceinf, vi_patched = patch_voiceinf_dat_gbk(
                orig_voiceinf,
                custom_map=translated_speakers or None,
            )
            if vi_patched > 0:
                modified_sobs["voiceinf.dat"] = patched_voiceinf
        except KeyError:
            pass

        # Patch hardcoded CP932 UI strings in system SOB scripts (equal-length GBK, idempotent)
        _fw_map = str.maketrans("0123456789", "０１２３４５６７８９")
        _saveload_pairs: List[Tuple[str, str]] = [
            ("%s月%s日(%s)", "%s月%s日(%s)"),
        ]
        # Full-width day/month numbers 31..1 (longer strings first so 10..31 match cleanly)
        for _n in range(31, 0, -1):
            _fw = str(_n).translate(_fw_map)
            _saveload_pairs.append((_fw, _fw))
        # Weekdays (土/金/木/水/火/月/日)
        for _wd in ("土", "金", "木", "水", "火", "月", "日"):
            _saveload_pairs.append((_wd, _wd))

        _sob_ui_patches: Dict[str, List[Tuple[str, str]]] = {
            "saveload.sob": _saveload_pairs,
            "config2.sob": [
                ("ＳＨＵＦＦＬＥ！", "ＳＨＵＦＦＬＥ！"),
            ],
        }
        for _sob_key, _pairs in _sob_ui_patches.items():
            try:
                _src_sob = modified_sobs.get(_sob_key)
                if _src_sob is None:
                    _src_sob = orig_arc.read_by_name(_sob_key)
                _buf = bytearray(_src_sob)
                _hit_cnt = 0
                for _src_txt, _dst_txt in _pairs:
                    _sj = _src_txt.encode("cp932") + b"\x00"
                    _gb = _dst_txt.encode("gbk") + b"\x00"
                    if _sj == _gb or len(_gb) > len(_sj):
                        continue
                    _padded = _gb + b"\x00" * (len(_sj) - len(_gb))
                    _require_leading_nul = len(_sj) <= 3
                    _pos = 0
                    while True:
                        _idx = _buf.find(_sj, _pos)
                        if _idx == -1:
                            break
                        if _require_leading_nul and _idx > 0 and _buf[_idx - 1] != 0:
                            _pos = _idx + 1
                            continue
                        _buf[_idx : _idx + len(_sj)] = _padded
                        _hit_cnt += 1
                        _pos = _idx + len(_sj)
                if _hit_cnt > 0:
                    _patched_sob = bytes(_buf)
                    parse_sob0(_patched_sob)
                    modified_sobs[_sob_key] = _patched_sob
            except KeyError:
                pass

        out_dir = workspace.patch_output_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        out_lpk_bytes = repack_lpk_archive(orig_arc, modified_sobs)
        # Immediate LPK1 self-verification
        parse_lpk_archive(out_lpk_bytes, base_name=base_name)

        out_lpk_fp = out_dir / lpk_file
        out_lpk_fp.write_bytes(out_lpk_bytes)
        outputs: List[Path] = [out_lpk_fp]

        # Patch Lucifen main executable(s) to GBK in 05_patch_output/
        # Prefer clean backups in 01_unpacked/ or 06_game_backup/ before falling back to game_dir
        exe_candidates: Dict[str, Path] = {}
        game_dir = Path(manifest.game_dir) if manifest.game_dir else None
        for src_dir in (game_dir, workspace.root / "06_game_backup", workspace.unpacked_dir):
            if src_dir and src_dir.is_dir():
                for exe_fp in sorted(p for p in src_dir.iterdir() if p.is_file() and p.suffix.lower() == ".exe"):
                    exe_candidates[exe_fp.name.lower()] = exe_fp
        for exe_fp in sorted(exe_candidates.values(), key=lambda p: p.name.lower()):
            try:
                orig_exe = exe_fp.read_bytes()
                patched_exe, pstats = patch_lucifen_exe_gbk(orig_exe)
                if pstats["sjis_checks_patched"] > 0 and (
                    pstats["createfont_patched"] > 0 or pstats["logfont_patched"] > 0
                ):
                    out_exe_fp = out_dir / exe_fp.name
                    out_exe_fp.write_bytes(patched_exe)
                    outputs.append(out_exe_fp)
            except Exception:
                continue

        manifest.stats["last_injected_sobs"] = len(modified_sobs)
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
