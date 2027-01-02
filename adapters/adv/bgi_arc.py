"""
Pure-Python BGI / Ethornell archive (BURIKO ARC20 & PackFile v1) and DSC FORMAT 1.00 codec.

Zero third-party dependencies (Python 3 stdlib only):
- parse_arc20 / serialize_arc20: lossless reader & writer for BURIKO ARC20 archives
- parse_packfile / serialize_packfile: lossless reader & writer for early BGI v1 PackFile archives
- Unified helpers (is_bgi_arc_file / detect_bgi_arc_format / read_bgi_arc_directory /
  parse_bgi_arc / serialize_bgi_arc) that auto-dispatch by archive magic
- decompress_dsc: exact decompressor for BGI DSC FORMAT 1.00 (Huffman + LZSS)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ARC20_MAGIC = b"BURIKO ARC20"
ARC20_HEADER_SIZE = 16
ARC20_ENTRY_SIZE = 128

PACKFILE_MAGIC = b"PackFile    "
PACKFILE_HEADER_SIZE = 16
PACKFILE_ENTRY_SIZE = 32

DSC_MAGIC = b"DSC FORMAT 1.00\x00"


@dataclass
class Arc20Entry:
    """Single file entry inside a BURIKO ARC20 archive."""

    name: str
    data: bytes
    reserved: bytes = b"\x00" * 24


def is_arc20_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(len(ARC20_MAGIC)) == ARC20_MAGIC
    except OSError:
        return False


def read_arc20_directory(
    path: Path,
) -> Tuple[int, List[Tuple[str, int, int, bytes]]]:
    """Read only the BURIKO ARC20 header and directory table without loading entry payloads.

    Returns ``(data_base, entries)`` where each entry is ``(name, rel_off, size, reserved)``.
    """
    with path.open("rb") as f:
        hdr = f.read(ARC20_HEADER_SIZE)
        if len(hdr) < ARC20_HEADER_SIZE or not hdr.startswith(ARC20_MAGIC):
            raise ValueError(f"不是有效的 BURIKO ARC20 文件：{path}")
        count = struct.unpack_from("<I", hdr, 12)[0]
        table = f.read(count * ARC20_ENTRY_SIZE)
        if len(table) < count * ARC20_ENTRY_SIZE:
            raise ValueError(f"BURIKO ARC20 索引表截断：{path}")

    data_base = ARC20_HEADER_SIZE + count * ARC20_ENTRY_SIZE
    entries: List[Tuple[str, int, int, bytes]] = []
    for i in range(count):
        base = i * ARC20_ENTRY_SIZE
        raw_name = table[base : base + 96].split(b"\x00", 1)[0]
        name = raw_name.decode("cp932", errors="replace")
        rel_off, size = struct.unpack_from("<II", table, base + 96)
        reserved = table[base + 104 : base + 128]
        entries.append((name, rel_off, size, reserved))
    return data_base, entries


def list_arc20_names(path: Path) -> List[str]:
    """Quickly read only the entry directory of a BURIKO ARC20 archive without reading payloads."""
    _, entries = read_arc20_directory(path)
    return [name for name, _, _, _ in entries]


def parse_arc20(data: bytes) -> List[Arc20Entry]:
    """Parse a full BURIKO ARC20 archive buffer into ordered entries."""
    if len(data) < ARC20_HEADER_SIZE or not data.startswith(ARC20_MAGIC):
        raise ValueError("不是有效的 BURIKO ARC20 归档数据")

    count = struct.unpack_from("<I", data, 12)[0]
    data_base = ARC20_HEADER_SIZE + count * ARC20_ENTRY_SIZE
    if data_base > len(data):
        raise ValueError(f"BURIKO ARC20 索引表越界：count={count}")

    entries: List[Arc20Entry] = []
    for i in range(count):
        base = ARC20_HEADER_SIZE + i * ARC20_ENTRY_SIZE
        raw_name = data[base : base + 96].split(b"\x00", 1)[0]
        name = raw_name.decode("cp932", errors="replace")
        rel_off, size = struct.unpack_from("<II", data, base + 96)
        reserved = data[base + 104 : base + 128]
        abs_start = data_base + rel_off
        abs_end = abs_start + size
        if abs_end > len(data):
            raise ValueError(f"BURIKO ARC20 条目 '{name}' 越界：{abs_end} > {len(data)}")
        entries.append(Arc20Entry(name=name, data=data[abs_start:abs_end], reserved=reserved))

    return entries


def serialize_arc20(entries: List[Arc20Entry]) -> bytes:
    """Serialize ordered Arc20Entry list back into a valid BURIKO ARC20 archive."""
    chunks: List[bytes] = [ARC20_MAGIC, struct.pack("<I", len(entries))]
    rel_off = 0
    for ent in entries:
        name_bytes = ent.name.encode("cp932")
        if len(name_bytes) > 95:
            raise ValueError(f"BURIKO ARC20 条目名过长（>95字节）：{ent.name}")
        padded_name = name_bytes + b"\x00" * (96 - len(name_bytes))
        reserved = ent.reserved if len(ent.reserved) == 24 else b"\x00" * 24
        chunks.append(padded_name)
        chunks.append(struct.pack("<II", rel_off, len(ent.data)))
        chunks.append(reserved)
        rel_off += len(ent.data)

    for ent in entries:
        chunks.append(ent.data)

    return b"".join(chunks)


def is_packfile_arc(path: Path) -> bool:
    """Return True iff ``path`` starts with the 12-byte BGI v1 ``PackFile    `` magic."""
    try:
        with path.open("rb") as f:
            return f.read(len(PACKFILE_MAGIC)) == PACKFILE_MAGIC
    except OSError:
        return False


def read_packfile_directory(
    path: Path,
) -> Tuple[int, List[Tuple[str, int, int, bytes]]]:
    """Read only the BGI v1 ``PackFile    `` header and 32B directory table without loading payloads.

    Returns ``(data_base, entries)`` where each entry is ``(name, rel_off, size, reserved_8b)``.
    """
    with path.open("rb") as f:
        hdr = f.read(PACKFILE_HEADER_SIZE)
        if len(hdr) < PACKFILE_HEADER_SIZE or not hdr.startswith(PACKFILE_MAGIC):
            raise ValueError(f"不是有效的 BGI PackFile 文件：{path}")
        count = struct.unpack_from("<I", hdr, 12)[0]
        table = f.read(count * PACKFILE_ENTRY_SIZE)
        if len(table) < count * PACKFILE_ENTRY_SIZE:
            raise ValueError(f"BGI PackFile 索引表截断：{path}")

    data_base = PACKFILE_HEADER_SIZE + count * PACKFILE_ENTRY_SIZE
    entries: List[Tuple[str, int, int, bytes]] = []
    for i in range(count):
        base = i * PACKFILE_ENTRY_SIZE
        raw_name = table[base : base + 16].split(b"\x00", 1)[0]
        name = raw_name.decode("cp932", errors="replace")
        rel_off, size = struct.unpack_from("<II", table, base + 16)
        reserved = table[base + 24 : base + 32]
        entries.append((name, rel_off, size, reserved))
    return data_base, entries


def parse_packfile(data: bytes) -> List[Arc20Entry]:
    """Parse a full BGI v1 ``PackFile    `` archive buffer into ordered entries."""
    if len(data) < PACKFILE_HEADER_SIZE or not data.startswith(PACKFILE_MAGIC):
        raise ValueError("不是有效的 BGI PackFile 归档数据")

    count = struct.unpack_from("<I", data, 12)[0]
    data_base = PACKFILE_HEADER_SIZE + count * PACKFILE_ENTRY_SIZE
    if data_base > len(data):
        raise ValueError(f"BGI PackFile 索引表越界：count={count}")

    entries: List[Arc20Entry] = []
    for i in range(count):
        base = PACKFILE_HEADER_SIZE + i * PACKFILE_ENTRY_SIZE
        raw_name = data[base : base + 16].split(b"\x00", 1)[0]
        name = raw_name.decode("cp932", errors="replace")
        rel_off, size = struct.unpack_from("<II", data, base + 16)
        reserved = data[base + 24 : base + 32]
        abs_start = data_base + rel_off
        abs_end = abs_start + size
        if abs_end > len(data):
            raise ValueError(f"BGI PackFile 条目 '{name}' 越界：{abs_end} > {len(data)}")
        entries.append(Arc20Entry(name=name, data=data[abs_start:abs_end], reserved=reserved))

    return entries


def serialize_packfile(entries: List[Arc20Entry]) -> bytes:
    """Serialize ordered entries back into a valid BGI v1 ``PackFile    `` archive."""
    chunks: List[bytes] = [PACKFILE_MAGIC, struct.pack("<I", len(entries))]
    rel_off = 0
    for ent in entries:
        name_bytes = ent.name.encode("cp932")
        if len(name_bytes) > 15:
            raise ValueError(f"BGI PackFile 条目名过长（>15字节）：{ent.name}")
        padded_name = name_bytes + b"\x00" * (16 - len(name_bytes))
        reserved = ent.reserved[:8] if len(ent.reserved) >= 8 else ent.reserved + b"\x00" * (8 - len(ent.reserved))
        chunks.append(padded_name)
        chunks.append(struct.pack("<II", rel_off, len(ent.data)))
        chunks.append(reserved)
        rel_off += len(ent.data)

    for ent in entries:
        chunks.append(ent.data)

    return b"".join(chunks)


def detect_bgi_arc_format(data_or_path: bytes | bytearray | Path) -> Optional[str]:
    """Detect BGI archive format: ``'arc20'``, ``'packfile'``, or ``None``."""
    if isinstance(data_or_path, Path):
        try:
            with data_or_path.open("rb") as f:
                head = f.read(16)
        except OSError:
            return None
    else:
        head = bytes(data_or_path[:16])
    if head.startswith(ARC20_MAGIC):
        return "arc20"
    if head.startswith(PACKFILE_MAGIC):
        return "packfile"
    return None


def is_bgi_arc_file(path: Path) -> bool:
    """Return True iff ``path`` is either a BURIKO ARC20 or BGI v1 PackFile archive."""
    return detect_bgi_arc_format(path) is not None


def read_bgi_arc_directory(
    path: Path,
) -> Tuple[str, int, List[Tuple[str, int, int, bytes]]]:
    """Read header and directory table of either ARC20 or PackFile, returning ``(fmt, data_base, entries)``."""
    fmt = detect_bgi_arc_format(path)
    if fmt == "arc20":
        data_base, entries = read_arc20_directory(path)
        return fmt, data_base, entries
    if fmt == "packfile":
        data_base, entries = read_packfile_directory(path)
        return fmt, data_base, entries
    raise ValueError(f"不是有效的 BGI 归档文件（ARC20 / PackFile）：{path}")


def parse_bgi_arc(data: bytes) -> Tuple[str, List[Arc20Entry]]:
    """Auto-dispatch BGI archive parsing by magic, returning ``(fmt, entries)``."""
    fmt = detect_bgi_arc_format(data)
    if fmt == "arc20":
        return fmt, parse_arc20(data)
    if fmt == "packfile":
        return fmt, parse_packfile(data)
    raise ValueError("不是有效的 BGI 归档数据（BURIKO ARC20 / PackFile）")


def serialize_bgi_arc(entries: List[Arc20Entry], fmt: str = "arc20") -> bytes:
    """Serialize entries back into the specified BGI archive format (``'arc20'`` or ``'packfile'``)."""
    if fmt == "arc20":
        return serialize_arc20(entries)
    if fmt == "packfile":
        return serialize_packfile(entries)
    raise ValueError(f"未知的 BGI 归档格式：{fmt!r}")


def is_dsc(data: bytes) -> bool:
    return len(data) >= 32 and data.startswith(DSC_MAGIC)


def _bgi_prng_step(key: int) -> Tuple[int, int]:
    """BGI 32-bit LCG used to decrypt DSC 1.00 Huffman code-length table.

    Matches the original BGI implementation: the 15-bit output is derived from
    ``v1 & 0x7FFF`` BEFORE adding 1 to ``new_key``, preventing carry corruption
    when ``(v0 & 0xFFFF) == 0xFFFF``.
    """
    v0 = 20021 * (key & 0xFFFF)
    v1 = (20021 * (key >> 16) + 346 * (key & 0xFFFF) + (v0 >> 16)) & 0xFFFF
    new_key = (((v1 << 16) | (v0 & 0xFFFF)) + 1) & 0xFFFFFFFF
    return new_key, v1 & 0x7FFF


def decompress_dsc(data: bytes) -> bytes:
    """Decompress a BGI DSC FORMAT 1.00 buffer into raw uncompressed bytes."""
    if not is_dsc(data):
        raise ValueError("不是有效的 DSC FORMAT 1.00 数据")
    if len(data) < 544:
        raise ValueError(f"DSC 1.00 数据截断：len={len(data)}")

    key, uncomp_size, dec_count = struct.unpack_from("<III", data, 16)

    # 1. Decrypt 512-byte Huffman code length table
    symbols: List[Tuple[int, int]] = []  # (bit_len, symbol_id)
    for sym in range(512):
        key, rnd = _bgi_prng_step(key)
        bit_len = (data[32 + sym] - (rnd & 0xFF)) & 0xFF
        if bit_len > 0:
            symbols.append((bit_len, sym))

    symbols.sort(key=lambda item: (item[0], item[1]))

    # 2. Build canonical Huffman decode tree (flat array of [left, right] pairs; <0 means leaf ~sym)
    # Using a simple nested node table: node[i] = [child0, child1], leaf encoded as -(sym + 1)
    if not symbols:
        raise ValueError("DSC 1.00 Huffman 码长表为空")
    nodes: List[List[Optional[int]]] = [[None, None]]
    code = 0
    prev_len = 0
    for bit_len, sym in symbols:
        if prev_len:
            code = (code + 1) << (bit_len - prev_len)
        prev_len = bit_len
        cur = 0
        for shift in range(bit_len - 1, 0, -1):
            bit = (code >> shift) & 1
            nxt = nodes[cur][bit]
            if nxt is None:
                nxt = len(nodes)
                nodes.append([None, None])
                nodes[cur][bit] = nxt
            elif nxt < 0:
                raise ValueError("DSC 1.00 Huffman 码树前缀冲突")
            cur = nxt
        last_bit = code & 1
        if cur >= len(nodes):
            raise ValueError("DSC 1.00 Huffman 码树索引越界")
        nodes[cur][last_bit] = -(sym + 1)

    # 3. Decode bitstream (MSB-first)
    src = memoryview(data)
    pos = 544
    end_pos = len(data)
    bit_buf = 0
    bit_cnt = 0

    out = bytearray(uncomp_size)
    out_pos = 0

    for _ in range(dec_count):
        # Decode one Huffman symbol
        cur = 0
        while True:
            if bit_cnt == 0:
                if pos >= end_pos:
                    raise ValueError("DSC 1.00 比特流提前结束")
                bit_buf = src[pos]
                pos += 1
                bit_cnt = 8
            bit_cnt -= 1
            bit = (bit_buf >> bit_cnt) & 1
            nxt = nodes[cur][bit]
            if nxt is None:
                raise ValueError(f"DSC 1.00 遇到无效 Huffman 编码（out_pos={out_pos}）")
            if nxt < 0:
                sym = -nxt - 1
                break
            cur = nxt

        if sym < 256:
            if out_pos >= uncomp_size:
                raise ValueError("DSC 1.00 解压输出超出声明长度")
            out[out_pos] = sym
            out_pos += 1
        else:
            # Read 12-bit lookback offset (MSB-first)
            while bit_cnt < 12:
                if pos >= end_pos:
                    raise ValueError("DSC 1.00 LZSS 偏移读取越界")
                bit_buf = (bit_buf << 8) | src[pos]
                pos += 1
                bit_cnt += 8
            bit_cnt -= 12
            offset_val = (bit_buf >> bit_cnt) & 0xFFF
            bit_buf &= (1 << bit_cnt) - 1

            dist = offset_val + 2
            length = (sym - 256) + 2
            src_idx = out_pos - dist
            if src_idx < 0 or out_pos + length > uncomp_size:
                raise ValueError(
                    f"DSC 1.00 LZSS 拷贝越界：out_pos={out_pos}, dist={dist}, length={length}"
                )
            for _ in range(length):
                out[out_pos] = out[src_idx]
                out_pos += 1
                src_idx += 1

    if out_pos != uncomp_size:
        raise ValueError(f"DSC 1.00 解压长度不匹配：{out_pos} != {uncomp_size}")

    return bytes(out)
