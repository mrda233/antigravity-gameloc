"""
Pure-Python RGSS3A (RPG Maker VX Ace) archive reader & unpacker.

Zero third-party dependencies (Python 3 stdlib only).
Supports RGSSAD v3 (b"RGSSAD\\x00\\x03") archives such as Game.rgss3a.
"""

from __future__ import annotations

import array
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

RGSS3A_MAGIC = b"RGSSAD\x00\x03"


@dataclass
class Rgss3aEntry:
    """Single file entry metadata inside a Game.rgss3a archive."""

    name: str  # Normalized with forward slashes, e.g. "Data/Items.rvdata2"
    raw_name: str
    offset: int
    size: int
    file_key: int


def is_rgss3a_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(len(RGSS3A_MAGIC)) == RGSS3A_MAGIC
    except OSError:
        return False


def list_rgss3a_entries(path: Path) -> List[Rgss3aEntry]:
    """Read only the header and directory table of an RGSS3A archive (very fast)."""
    entries: List[Rgss3aEntry] = []
    with path.open("rb") as f:
        magic = f.read(8)
        if magic != RGSS3A_MAGIC:
            raise ValueError(f"不是有效的 RGSS3A (v3) 归档：{path}")
        seed = struct.unpack("<I", f.read(4))[0]
        key = (seed * 9 + 3) & 0xFFFFFFFF

        while True:
            hdr = f.read(16)
            if len(hdr) < 16:
                break
            off, sz, ekey, nlen = struct.unpack("<IIII", hdr)
            off ^= key
            sz ^= key
            ekey ^= key
            nlen ^= key
            if off == 0:
                break
            enc_name = f.read(nlen)
            dec_name = bytes(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(enc_name))
            raw_name = dec_name.decode("utf-8", errors="replace")
            norm_name = raw_name.replace("\\", "/")
            entries.append(
                Rgss3aEntry(
                    name=norm_name,
                    raw_name=raw_name,
                    offset=off,
                    size=sz,
                    file_key=ekey,
                )
            )
    return entries


def _decrypt_payload(data: bytes, file_key: int) -> bytes:
    """Decrypt an RGSS3A entry payload using the standard 32-bit LCG XOR stream."""
    n = len(data)
    if n == 0:
        return b""
    key = file_key & 0xFFFFFFFF
    full_chunks = n // 4
    rem_start = full_chunks * 4

    if sys.byteorder == "little" and full_chunks > 0:
        arr = array.array("I")
        arr.frombytes(data[:rem_start])
        for i in range(full_chunks):
            arr[i] ^= key
            key = (key * 7 + 3) & 0xFFFFFFFF
        if rem_start == n:
            return arr.tobytes()
        tail = bytearray(data[rem_start:])
        for j in range(len(tail)):
            tail[j] ^= (key >> (8 * j)) & 0xFF
        return arr.tobytes() + bytes(tail)

    out = bytearray(data)
    mv = memoryview(out)
    for i in range(full_chunks):
        pos = i * 4
        val = struct.unpack_from("<I", mv, pos)[0] ^ key
        struct.pack_into("<I", mv, pos, val)
        key = (key * 7 + 3) & 0xFFFFFFFF

    for j in range(rem_start, n):
        out[j] ^= (key >> (8 * (j - rem_start))) & 0xFF
    return bytes(out)


def read_rgss3a_entry(path: Path, entry: Rgss3aEntry) -> bytes:
    """Read and decrypt a single entry from an RGSS3A archive."""
    with path.open("rb") as f:
        f.seek(entry.offset)
        enc = f.read(entry.size)
    if len(enc) != entry.size:
        raise ValueError(f"RGSS3A 条目 '{entry.name}' 读取截断：{len(enc)} != {entry.size}")
    return _decrypt_payload(enc, entry.file_key)


def unpack_rgss3a(
    arc_path: Path,
    dest_dir: Path,
    predicate: Optional[Callable[[Rgss3aEntry], bool]] = None,
) -> List[Path]:
    """Unpack matching entries from an RGSS3A archive into dest_dir."""
    entries = list_rgss3a_entries(arc_path)
    written: List[Path] = []
    with arc_path.open("rb") as f:
        for ent in entries:
            if predicate is not None and not predicate(ent):
                continue
            f.seek(ent.offset)
            enc = f.read(ent.size)
            dec = _decrypt_payload(enc, ent.file_key)
            out_path = dest_dir / Path(ent.name)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(dec)
            written.append(out_path)
    return written
