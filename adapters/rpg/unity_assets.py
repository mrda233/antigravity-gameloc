"""
Unity UnityFS / SerializedFile static bidirectional localization adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Reads & repacks unencrypted UnityFS archives (data.unity3d) with LZ4 block
  decompression and fast boundary-aligned block passthrough (unmodified LZ4
  blocks are copied verbatim; modified asset nodes are emitted cleanly).
- Parses & rebuilds Unity SerializedFile (v17~v22) preserving full metadata
  headers, type trees, externals, and 8-byte object alignment.
- Extracts & injects:
  1. TextAsset (ClassID 49) UTF-8 line scripts (#directive preserved,
     #speaker= deduplicated into db_speakers.txt, grouped into balanced docs).
  2. UnityEngine.UI.Text (MonoBehaviour ClassID 114) UI strings across scenes
     (level0, etc.), deduplicated by text into db_ui_text.txt.
  3. Mono Assembly-CSharp.dll .NET #US user-string heap (in-place safe UTF-16LE
     patching with automatic byte-slot budget guard).
"""

from __future__ import annotations

import json
import re
import shutil
import struct
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import GameAdapter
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

# ---------------------------------------------------------------------------
# Constants & regexes
# ---------------------------------------------------------------------------

JP_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")

# Debug/internal log prefixes in Assembly-CSharp.dll #US heap that should not
# be exposed to translators.
DLL_DEBUG_PREFIX_RE = re.compile(
    r"^(?:System|PlayData|Chara|Parm|Sound|UI|Scene|Scenario|Select|Debug|Error|Log)[：:]"
)

DLL_DEBUG_SUBSTRINGS = (
    "パラメータ変更をテストします",
    "シナリオテキストのリストを出力します",
    "プレイデータ削除開始",
    "プレイデータ削除完了",
    "データロード開始",
    "データロード完了",
    "データセーブ開始",
    "データセーブ完了",
    "UI更新完了",
    "ユーザ応答:",
    "シナリオ実行中にセーブデータ",
    "シナリオ実行中ではないデータ",
    "バックボイスLv=",
    "絶頂増加=",
    "攻撃増加=",
    "ヒロイン耳舐め：",
    "、累計：",
    " ：カテゴリ：",
    " 開始",
    " 完了",
)

UNCOMPRESSED_BLOCK_SIZE = 0x20000  # 128 KiB standard UnityFS block size


# ---------------------------------------------------------------------------
# Pure-Python LZ4 block decompressor
# ---------------------------------------------------------------------------

def lz4_decompress(src: bytes, uncomp_size: int) -> bytes:
    """Decompress a single LZ4 raw block into exactly uncomp_size bytes."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset <= 0:
            raise ValueError("Invalid LZ4 match offset 0")
        match_len = (token & 0x0F) + 4
        if match_len == 19:
            while True:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        if start < 0:
            raise ValueError(f"Invalid LZ4 back-reference: start={start}")
        if offset >= match_len:
            out.extend(out[start : start + match_len])
        else:
            for j in range(match_len):
                out.append(out[start + j])
    if len(out) != uncomp_size:
        raise ValueError(f"LZ4 decompressed size mismatch: {len(out)} != {uncomp_size}")
    return bytes(out)


# ---------------------------------------------------------------------------
# UnityFS archive reader & fast block-passthrough repacker
# ---------------------------------------------------------------------------

@dataclass
class _FSBlock:
    u_off: int
    u_sz: int
    c_off: int
    c_sz: int
    flags: int


@dataclass
class _FSNode:
    name: str
    offset: int
    size: int
    flags: int


class UnityFSArchive:
    """Reader and boundary-aligned block-passthrough repacker for UnityFS."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.signature: bytes = b""
        self.version: int = 0
        self.player_version: str = ""
        self.engine_version: str = ""
        self.file_size: int = 0
        self.flags: int = 0
        self.hash_bytes: bytes = b"\x00" * 16
        self.blocks: List[_FSBlock] = []
        self.nodes: List[_FSNode] = []
        self.nodes_by_name: Dict[str, _FSNode] = {}
        self.data_start: int = 0
        self._parse_header()

    def _read_cstr(self, f) -> str:
        buf = bytearray()
        while True:
            ch = f.read(1)
            if not ch or ch == b"\x00":
                break
            buf.extend(ch)
        return buf.decode("utf-8", errors="replace")

    def _parse_header(self) -> None:
        with open(self.path, "rb") as f:
            sig = f.read(8)
            if sig != b"UnityFS\x00":
                raise ValueError(f"Not a UnityFS archive: {sig!r}")
            self.signature = sig
            self.version = struct.unpack(">I", f.read(4))[0]
            self.player_version = self._read_cstr(f)
            self.engine_version = self._read_cstr(f)
            self.file_size, c_info, u_info, self.flags = struct.unpack(">QIII", f.read(20))

            if self.version >= 7:
                # Align to 16 bytes for UnityFS v7+
                pos = f.tell()
                if pos % 16:
                    f.seek(16 - (pos % 16), 1)

            blocks_at_end = bool(self.flags & 0x80)
            comp_type = self.flags & 0x3F
            if blocks_at_end:
                self.data_start = f.tell()
                f.seek(self.file_size - c_info)
                raw_info = f.read(c_info)
            else:
                raw_info = f.read(c_info)
                self.data_start = f.tell()

            if comp_type == 0:
                info = raw_info
            elif comp_type in (2, 3):
                info = lz4_decompress(raw_info, u_info)
            else:
                raise ValueError(f"Unsupported UnityFS header compression: {comp_type}")

        self.hash_bytes = info[:16]
        pos = 16
        block_cnt = struct.unpack_from(">I", info, pos)[0]
        pos += 4
        u_off = 0
        c_off = self.data_start
        for _ in range(block_cnt):
            u_sz, c_sz, b_flg = struct.unpack_from(">IIH", info, pos)
            pos += 10
            self.blocks.append(_FSBlock(u_off, u_sz, c_off, c_sz, b_flg))
            u_off += u_sz
            c_off += c_sz

        node_cnt = struct.unpack_from(">I", info, pos)[0]
        pos += 4
        for _ in range(node_cnt):
            off, sz, n_flg = struct.unpack_from(">QQI", info, pos)
            pos += 20
            end = info.index(b"\x00", pos)
            name = info[pos:end].decode("utf-8", errors="replace")
            pos = end + 1
            node = _FSNode(name=name, offset=off, size=sz, flags=n_flg)
            self.nodes.append(node)
            self.nodes_by_name[name] = node

    def _decompress_block(self, f, blk: _FSBlock) -> bytes:
        f.seek(blk.c_off)
        raw = f.read(blk.c_sz)
        ctype = blk.flags & 0x3F
        if ctype == 0:
            return raw
        if ctype in (2, 3):
            return lz4_decompress(raw, blk.u_sz)
        raise ValueError(f"Unsupported UnityFS block compression: {ctype}")

    def read_range(self, start: int, length: int) -> bytes:
        end = start + length
        out = bytearray()
        with open(self.path, "rb") as f:
            for blk in self.blocks:
                b_end = blk.u_off + blk.u_sz
                if b_end <= start:
                    continue
                if blk.u_off >= end:
                    break
                dec = self._decompress_block(f, blk)
                s = max(0, start - blk.u_off)
                e = min(blk.u_sz, end - blk.u_off)
                out.extend(dec[s:e])
        return bytes(out)

    def read_node(self, name: str) -> bytes:
        node = self.nodes_by_name[name]
        return self.read_range(node.offset, node.size)

    def repack(self, out_path: Path, modified_nodes: Dict[str, bytes]) -> None:
        """
        Repack the UnityFS archive to out_path with modified_nodes replaced.
        Unmodified regions keep their original compressed blocks verbatim;
        boundary blocks and modified nodes are written as uncompressed blocks
        (flags=0) for fast, lossless, pure-Python repacking.
        """
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Sort nodes by original virtual offset so we stream monotonically
        ordered_nodes = sorted(self.nodes, key=lambda nd: nd.offset)

        # Build list of output block descriptors:
        #   ("copy", src_blk)  -> copy raw compressed bytes from src file
        #   ("raw", bytes_obj) -> write uncompressed bytes directly
        out_blocks: List[Tuple[str, Any]] = []
        new_nodes: List[_FSNode] = []
        virtual_cursor = 0

        def emit_unmodified_span(src_f, span_start: int, span_end: int) -> None:
            if span_end <= span_start:
                return
            for blk in self.blocks:
                b_start = blk.u_off
                b_end = blk.u_off + blk.u_sz
                if b_end <= span_start:
                    continue
                if b_start >= span_end:
                    break
                if b_start >= span_start and b_end <= span_end:
                    # Entire block is untouched -> passthrough compressed bytes!
                    out_blocks.append(("copy", blk))
                else:
                    dec = self._decompress_block(src_f, blk)
                    s = max(0, span_start - b_start)
                    e = min(blk.u_sz, span_end - b_start)
                    if e > s:
                        out_blocks.append(("raw", dec[s:e]))

        with open(self.path, "rb") as src_f:
            # Track original cursor to preserve any inter-node padding/gaps
            orig_cursor = 0
            pending_start: Optional[int] = None
            pending_end: int = 0

            def flush_pending() -> None:
                nonlocal pending_start, pending_end
                if pending_start is not None:
                    emit_unmodified_span(src_f, pending_start, pending_end)
                    pending_start = None

            for nd in ordered_nodes:
                # Preserve any gap before this node
                if nd.offset > orig_cursor:
                    gap = nd.offset - orig_cursor
                    if pending_start is None:
                        pending_start = orig_cursor
                    pending_end = nd.offset
                    virtual_cursor += gap
                    orig_cursor = nd.offset

                if nd.name in modified_nodes:
                    flush_pending()
                    payload = modified_nodes[nd.name]
                    new_nodes.append(_FSNode(nd.name, virtual_cursor, len(payload), nd.flags))
                    for chunk_off in range(0, len(payload), UNCOMPRESSED_BLOCK_SIZE):
                        chunk = payload[chunk_off : chunk_off + UNCOMPRESSED_BLOCK_SIZE]
                        out_blocks.append(("raw", chunk))
                    virtual_cursor += len(payload)
                    orig_cursor = nd.offset + nd.size
                else:
                    new_nodes.append(_FSNode(nd.name, virtual_cursor, nd.size, nd.flags))
                    if pending_start is None:
                        pending_start = nd.offset
                    pending_end = nd.offset + nd.size
                    virtual_cursor += nd.size
                    orig_cursor = nd.offset + nd.size

            flush_pending()

            # Build uncompressed blocksInfo + directoryInfo
            info = bytearray()
            info.extend(self.hash_bytes)
            info.extend(struct.pack(">I", len(out_blocks)))
            total_data_bytes = 0
            for kind, obj in out_blocks:
                if kind == "copy":
                    blk: _FSBlock = obj
                    info.extend(struct.pack(">IIH", blk.u_sz, blk.c_sz, blk.flags))
                    total_data_bytes += blk.c_sz
                else:
                    raw_chunk: bytes = obj
                    info.extend(struct.pack(">IIH", len(raw_chunk), len(raw_chunk), 0))
                    total_data_bytes += len(raw_chunk)

            # Emit nodes in original directory order
            new_node_map = {n.name: n for n in new_nodes}
            info.extend(struct.pack(">I", len(self.nodes)))
            for orig_nd in self.nodes:
                nn = new_node_map[orig_nd.name]
                info.extend(struct.pack(">QQI", nn.offset, nn.size, nn.flags))
                info.extend(nn.name.encode("utf-8") + b"\x00")

            # Build UnityFS header (blocksInfo uncompressed at start: flags = 0x40)
            out_flags = 0x40
            header_prefix = (
                b"UnityFS\x00"
                + struct.pack(">I", self.version)
                + self.player_version.encode("utf-8")
                + b"\x00"
                + self.engine_version.encode("utf-8")
                + b"\x00"
            )
            header_pad = b""
            if self.version >= 7:
                rem = (len(header_prefix) + 20) % 16
                if rem:
                    header_pad = b"\x00" * (16 - rem)

            total_size = len(header_prefix) + 20 + len(header_pad) + len(info) + total_data_bytes
            header = (
                header_prefix
                + struct.pack(">QIII", total_size, len(info), len(info), out_flags)
                + header_pad
            )

            with open(out_path, "wb") as dst_f:
                dst_f.write(header)
                dst_f.write(info)
                for kind, obj in out_blocks:
                    if kind == "copy":
                        blk = obj
                        src_f.seek(blk.c_off)
                        remaining = blk.c_sz
                        while remaining > 0:
                            chunk = src_f.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                raise IOError("Unexpected EOF while copying UnityFS block")
                            dst_f.write(chunk)
                            remaining -= len(chunk)
                    else:
                        dst_f.write(obj)


# ---------------------------------------------------------------------------
# Unity SerializedFile (v17~v22) parser & lossless rebuilder
# ---------------------------------------------------------------------------

def read_unity_string(buf: bytes, off: int) -> Tuple[Optional[bytes], int]:
    if off + 4 > len(buf):
        return None, off
    ln = struct.unpack_from("<i", buf, off)[0]
    if ln < 0 or off + 4 + ln > len(buf):
        return None, off
    raw = buf[off + 4 : off + 4 + ln]
    nxt = off + 4 + ln
    if nxt % 4:
        nxt += 4 - (nxt % 4)
    return raw, nxt


def write_unity_string(data: bytes) -> bytes:
    pad = (-len(data)) % 4
    return struct.pack("<i", len(data)) + data + (b"\x00" * pad)


@dataclass
class SerializedObject:
    path_id: int
    meta_entry_offset: int  # offset of (byte_start, byte_size) in metadata
    byte_start: int         # relative to data_offset
    byte_size: int
    class_id: int
    type_index: int


class SerializedFile:
    """Lossless Unity SerializedFile parser (v17~v21) and object rebuilder."""

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.meta_size, self.file_size, self.version, self.data_offset = struct.unpack_from(
            ">IIII", buf, 0
        )
        if self.version < 17 or self.version > 21:
            raise ValueError(f"Unsupported SerializedFile version: {self.version}")
        self.big_endian = buf[16] != 0
        self.ep = ">" if self.big_endian else "<"
        pos = 20

        end = buf.index(b"\x00", pos)
        self.unity_version = buf[pos:end].decode("ascii", errors="replace")
        pos = end + 1
        self.target_platform = struct.unpack_from(self.ep + "i", buf, pos)[0]
        pos += 4
        self.enable_type_tree = buf[pos] != 0
        pos += 1

        type_count = struct.unpack_from(self.ep + "i", buf, pos)[0]
        pos += 4
        self.types: List[Tuple[int, int]] = []
        for _ in range(type_count):
            class_id = struct.unpack_from(self.ep + "i", buf, pos)[0]
            pos += 4
            _is_stripped = buf[pos]
            pos += 1
            script_type_index = struct.unpack_from(self.ep + "h", buf, pos)[0]
            pos += 2
            if class_id == 114:
                pos += 16  # script_id
            pos += 16  # old_type_hash
            if self.enable_type_tree:
                node_cnt, str_buf_sz = struct.unpack_from(self.ep + "ii", buf, pos)
                pos += 8
                node_stride = 32 if self.version >= 19 else 24
                pos += node_cnt * node_stride + str_buf_sz
            self.types.append((class_id, script_type_index))

        obj_count = struct.unpack_from(self.ep + "i", buf, pos)[0]
        pos += 4
        self.objects: List[SerializedObject] = []
        self.objects_by_id: Dict[int, SerializedObject] = {}
        for _ in range(obj_count):
            if pos % 4:
                pos += 4 - (pos % 4)
            path_id = struct.unpack_from(self.ep + "q", buf, pos)[0]
            pos += 8
            meta_entry_offset = pos
            byte_start, byte_size, type_idx = struct.unpack_from(self.ep + "IIi", buf, pos)
            pos += 12
            class_id = self.types[type_idx][0]
            obj = SerializedObject(
                path_id=path_id,
                meta_entry_offset=meta_entry_offset,
                byte_start=byte_start,
                byte_size=byte_size,
                class_id=class_id,
                type_index=type_idx,
            )
            self.objects.append(obj)
            self.objects_by_id[path_id] = obj

        # Parse script_types and externals (for resolving MonoScript class names)
        self.externals: List[str] = []
        try:
            sc = struct.unpack_from(self.ep + "i", buf, pos)[0]
            pos += 4
            for _ in range(sc):
                pos += 4
                if pos % 4:
                    pos += 4 - (pos % 4)
                pos += 8
            ext_cnt = struct.unpack_from(self.ep + "i", buf, pos)[0]
            pos += 4
            for _ in range(ext_cnt):
                e = buf.index(b"\x00", pos)
                pos = e + 1 + 16 + 4  # tempEmpty + guid(16) + type(4)
                e2 = buf.index(b"\x00", pos)
                self.externals.append(buf[pos:e2].decode("utf-8", errors="replace"))
                pos = e2 + 1
        except (struct.error, ValueError):
            self.externals = []

    def get_object_bytes(self, obj: SerializedObject) -> bytes:
        s = self.data_offset + obj.byte_start
        return self.buf[s : s + obj.byte_size]

    def get_monoscripts(self) -> Dict[int, Tuple[str, str, str]]:
        """Return {path_id: (class_name, namespace, assembly_name)} for ClassID 115."""
        out: Dict[int, Tuple[str, str, str]] = {}
        for obj in self.objects:
            if obj.class_id != 115:
                continue
            raw = self.get_object_bytes(obj)
            _, nxt = read_unity_string(raw, 0)
            if nxt + 20 > len(raw):
                continue
            cn, nxt2 = read_unity_string(raw, nxt + 20)
            ns, nxt3 = read_unity_string(raw, nxt2)
            asm, _ = read_unity_string(raw, nxt3)
            out[obj.path_id] = (
                cn.decode("utf-8", "replace") if cn else "",
                ns.decode("utf-8", "replace") if ns else "",
                asm.decode("utf-8", "replace") if asm else "",
            )
        return out

    def rebuild(self, replacements: Dict[int, bytes]) -> bytes:
        """Rebuild the SerializedFile with replaced object payloads (8-byte aligned)."""
        meta = bytearray(self.buf[: self.data_offset])
        data_out = bytearray()

        for idx, obj in enumerate(self.objects):
            # 8-byte align each object relative to data_offset
            rem = len(data_out) % 8
            if rem:
                data_out.extend(b"\x00" * (8 - rem))
            new_start = len(data_out)
            payload = replacements.get(obj.path_id)
            if payload is None:
                payload = self.get_object_bytes(obj)
            data_out.extend(payload)
            struct.pack_into(self.ep + "II", meta, obj.meta_entry_offset, new_start, len(payload))

        new_file_size = self.data_offset + len(data_out)
        struct.pack_into(">I", meta, 4, new_file_size)
        return bytes(meta) + bytes(data_out)


# ---------------------------------------------------------------------------
# TextAsset & UnityEngine.UI.Text helpers
# ---------------------------------------------------------------------------

def parse_text_asset(raw: bytes) -> Optional[Tuple[str, bytes]]:
    nb, nxt = read_unity_string(raw, 0)
    if nb is None:
        return None
    bb, _ = read_unity_string(raw, nxt)
    if bb is None:
        return None
    return nb.decode("utf-8", errors="replace"), bb


def build_text_asset(name: str, body: bytes) -> bytes:
    return write_unity_string(name.encode("utf-8")) + write_unity_string(body)


def parse_ugui_text(raw: bytes) -> Optional[Tuple[int, str]]:
    """
    Parse UnityEngine.UI.Text MonoBehaviour (Unity 2019.x layout).
    Returns (text_field_offset, text_string) if exact layout matches, else None.
    """
    if len(raw) < 128:
        return None
    nb, p = read_unity_string(raw, 28)
    if nb is None:
        return None
    # m_Material(12) + m_Color(16) + m_RaycastTarget(4) + m_Maskable(4) = 36
    p += 36
    if p + 60 > len(raw):
        return None
    calls_cnt = struct.unpack_from("<i", raw, p)[0]
    if calls_cnt != 0:
        return None
    # m_OnCullStateChanged.m_Calls(4) + m_FontData(56) = 60
    p += 60
    tb, end_p = read_unity_string(raw, p)
    if tb is None or end_p != len(raw):
        return None
    try:
        text_str = tb.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return p, text_str


def patch_ugui_text(raw: bytes, text_offset: int, new_text: str) -> bytes:
    return raw[:text_offset] + write_unity_string(new_text.encode("utf-8"))


# ---------------------------------------------------------------------------
# .NET Assembly-CSharp.dll #US heap extractor & in-place safe patcher
# ---------------------------------------------------------------------------

def _decode_compressed_uint(buf: bytes, pos: int) -> Tuple[int, int]:
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80:
        return ((b0 & 0x3F) << 8) | buf[pos + 1], pos + 2
    val = (
        ((b0 & 0x1F) << 24)
        | (buf[pos + 1] << 16)
        | (buf[pos + 2] << 8)
        | buf[pos + 3]
    )
    return val, pos + 4


def _encode_compressed_uint(val: int) -> bytes:
    if val < 0x80:
        return bytes([val])
    if val < 0x4000:
        return bytes([(val >> 8) | 0x80, val & 0xFF])
    return bytes(
        [
            ((val >> 24) & 0x1F) | 0xC0,
            (val >> 16) & 0xFF,
            (val >> 8) & 0xFF,
            val & 0xFF,
        ]
    )


def _find_dotnet_us_stream(dll_bytes: bytes) -> Optional[Tuple[int, int]]:
    idx = dll_bytes.find(b"BSJB")
    if idx == -1:
        return None
    ver_len = struct.unpack_from("<I", dll_bytes, idx + 12)[0]
    pos = idx + 16 + ver_len + 2
    num_streams = struct.unpack_from("<H", dll_bytes, pos)[0]
    pos += 2
    for _ in range(num_streams):
        off, size = struct.unpack_from("<II", dll_bytes, pos)
        pos += 8
        end = dll_bytes.index(b"\x00", pos)
        name = dll_bytes[pos:end].decode("ascii", errors="replace")
        pos = (end + 4) & ~3
        if name == "#US":
            return idx + off, size
    return None


def _is_translatable_dll_string(text: str) -> bool:
    if not JP_RE.search(text):
        return False
    stripped = text.strip()
    if DLL_DEBUG_PREFIX_RE.match(stripped):
        return False
    for sub in DLL_DEBUG_SUBSTRINGS:
        if sub in stripped:
            return False
    return True


def extract_dotnet_us_strings(dll_bytes: bytes) -> List[Dict[str, Any]]:
    """Extract translatable Japanese strings from a .NET assembly's #US heap."""
    stream = _find_dotnet_us_stream(dll_bytes)
    if stream is None:
        return []
    us_off, us_size = stream
    p = us_off + 1
    end_p = us_off + us_size
    results: List[Dict[str, Any]] = []
    while p < end_p:
        entry_start = p
        ln, p_data = _decode_compressed_uint(dll_bytes, p)
        p_next = p_data + ln
        if p_next > end_p:
            break
        if ln > 1:
            raw = dll_bytes[p_data : p_data + ln]
            try:
                text = raw[:-1].decode("utf-16le")
            except UnicodeDecodeError:
                text = ""
            if text and _is_translatable_dll_string(text):
                slot_len = p_next - entry_start
                results.append(
                    {
                        "us_abs_offset": entry_start,
                        "slot_len": slot_len,
                        "text": text,
                    }
                )
        p = p_next
    return results


def patch_dotnet_us_strings(
    dll_bytes: bytes,
    patches: List[Tuple[int, int, str]],
) -> Tuple[bytes, int, int]:
    """
    Safely patch .NET #US heap entries in-place.
    Each patch is (us_abs_offset, old_slot_len, new_text).
    Only patches entries whose encoded length fits within old_slot_len so all
    #US token offsets remain 100% invariant.
    Returns (new_dll_bytes, patched_count, skipped_overflow_count).
    """
    out = bytearray(dll_bytes)
    patched = 0
    skipped = 0
    for abs_off, slot_len, new_text in patches:
        utf16 = new_text.encode("utf-16le")
        has_high = any(ord(c) > 0x7F for c in new_text)
        body = utf16 + (b"\x01" if has_high else b"\x00")
        prefix = _encode_compressed_uint(len(body))
        encoded = prefix + body
        if len(encoded) > slot_len:
            skipped += 1
            continue
        out[abs_off : abs_off + len(encoded)] = encoded
        if len(encoded) < slot_len:
            out[abs_off + len(encoded) : abs_off + slot_len] = b"\x00" * (slot_len - len(encoded))
        patched += 1
    return bytes(out), patched, skipped


# ---------------------------------------------------------------------------
# TextAsset line-script extraction & reconstruction
# ---------------------------------------------------------------------------

def _detect_eol(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    return "\n"


def _group_text_assets(
    assets: List[Tuple[str, int, str, str]],
    max_units_per_doc: int = 1800,
) -> List[Tuple[str, List[Tuple[str, int, str, str]]]]:
    """
    Group (node_name, path_id, asset_name, text_body) into balanced logical
    documents by filename prefix so thousands of tiny scenario files become
    ~15-35 cache-friendly documents.
    """
    by_prefix: Dict[str, List[Tuple[str, int, str, str]]] = defaultdict(list)
    for item in assets:
        pfx = item[2].split("_")[0] or "misc"
        by_prefix[pfx].append(item)

    large_groups: List[Tuple[str, List[Tuple[str, int, str, str]]]] = []
    small_bucket: List[Tuple[str, int, str, str]] = []

    for pfx in sorted(by_prefix.keys()):
        items = sorted(by_prefix[pfx], key=lambda x: x[2])
        approx_lines = sum(
            sum(1 for l in it[3].splitlines() if l.strip() and not l.strip().startswith("#") and JP_RE.search(l))
            for it in items
        )
        if approx_lines >= 250 or pfx in ("Opening", "Ending", "DayEnd", "NextDay", "NextScene"):
            large_groups.append((pfx, items))
        else:
            small_bucket.extend(items)

    # Split oversized groups & pack small_bucket into ~max_units_per_doc chunks
    result: List[Tuple[str, List[Tuple[str, int, str, str]]]] = []

    def emit_chunked(base_name: str, items: List[Tuple[str, int, str, str]]) -> None:
        chunks: List[List[Tuple[str, int, str, str]]] = []
        cur: List[Tuple[str, int, str, str]] = []
        cur_lines = 0
        for it in items:
            lc = sum(
                1 for l in it[3].splitlines()
                if l.strip() and not l.strip().startswith("#") and JP_RE.search(l)
            )
            if cur and cur_lines + lc > max_units_per_doc:
                chunks.append(cur)
                cur = []
                cur_lines = 0
            cur.append(it)
            cur_lines += lc
        if cur:
            chunks.append(cur)
        if len(chunks) == 1:
            result.append((base_name, chunks[0]))
        else:
            for idx, ch in enumerate(chunks, 1):
                result.append((f"{base_name}_{idx:02d}", ch))

    for pfx, items in large_groups:
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", pfx)
        emit_chunked(safe, items)
    if small_bucket:
        emit_chunked("Misc", sorted(small_bucket, key=lambda x: x[2]))

    return result


# ---------------------------------------------------------------------------
# GameAdapter implementation
# ---------------------------------------------------------------------------

def _find_unity_data_dir(game_dir: Path) -> Optional[Path]:
    if not game_dir.is_dir():
        return None
    for p in sorted(game_dir.iterdir()):
        if p.is_dir() and p.name.endswith("_Data"):
            if (p / "data.unity3d").is_file() or (p / "resources.assets").is_file():
                return p
    return None


def _has_xunity_tables(game_dir: Path) -> bool:
    for root in (
        game_dir / "BepInEx" / "Translation",
        game_dir / "AutoTranslator" / "Translation",
        game_dir / "Translation",
    ):
        if root.is_dir() and any(root.rglob("*.txt")):
            return True
    return (game_dir / "_AutoGeneratedTranslations.txt").is_file()


class UnityAssetsAdapter(GameAdapter):
    """Pure-Python Unity UnityFS / SerializedFile static bidirectional adapter."""

    name = "unity_assets"
    family = "rpg"
    priority = 28  # Checked before unity_xunity (30)

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        data_dir = _find_unity_data_dir(game_dir)
        if data_dir is None:
            return None

        bundle = data_dir / "data.unity3d"
        has_bundle = bundle.is_file()
        if has_bundle:
            try:
                with open(bundle, "rb") as f:
                    if f.read(8) != b"UnityFS\x00":
                        return None
            except OSError:
                return None

        is_il2cpp = (game_dir / "GameAssembly.dll").is_file() or (data_dir / "il2cpp_data").is_dir()
        runtime = "IL2CPP" if is_il2cpp else "Mono"
        pkg = "UnityFS (data.unity3d)" if has_bundle else "SerializedFile (*.assets)"

        # If user already set up XUnity tables, yield to unity_xunity (0.94)
        conf = 0.88 if _has_xunity_tables(game_dir) else 0.93
        return DetectionResult(
            adapter_name=self.name,
            engine_family="rpg",
            engine_label=f"Unity ({runtime}) 静态资产 [{pkg}]",
            confidence=conf,
            encoding="utf-8",
            details={
                "runtime": runtime,
                "data_dir": data_dir.name,
                "has_data_unity3d": has_bundle,
                "has_assembly_csharp": (data_dir / "Managed" / "Assembly-CSharp.dll").is_file(),
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        data_dir = _find_unity_data_dir(game_dir)
        if data_dir is None:
            raise FileNotFoundError(f"未在 {game_dir} 中找到 Unity *_Data 目录。")

        bundle_path = data_dir / "data.unity3d"
        use_bundle = bundle_path.is_file()

        # Load asset nodes (either from data.unity3d or loose *.assets files)
        node_buffers: Dict[str, bytes] = {}
        if use_bundle:
            fs = UnityFSArchive(bundle_path)
            for nd in fs.nodes:
                if nd.name.endswith(".resS") or nd.name.endswith(".resource"):
                    continue
                if nd.name in ("globalgamemanagers.assets", "resources.assets") or nd.name.startswith("level"):
                    node_buffers[nd.name] = fs.read_node(nd.name)
        else:
            for fp in sorted(data_dir.iterdir()):
                if fp.is_file() and (
                    fp.name in ("globalgamemanagers.assets", "resources.assets")
                    or fp.name.startswith("level")
                ) and not fp.name.endswith(".resS"):
                    node_buffers[fp.name] = fp.read_bytes()

        # Save unpacked asset snapshots for deterministic inject
        unpacked_assets_dir = workspace.unpacked_dir / "unity_assets"
        unpacked_assets_dir.mkdir(parents=True, exist_ok=True)

        # 1. Resolve UnityEngine.UI.Text MonoScript path_ids from globalgamemanagers.assets
        ugui_text_scripts: Dict[str, set[int]] = defaultdict(set)
        for nm, buf in node_buffers.items():
            try:
                sf = SerializedFile(buf)
            except Exception:
                continue
            for pid, (cn, ns, _asm) in sf.get_monoscripts().items():
                if cn == "Text" and ns == "UnityEngine.UI":
                    ugui_text_scripts[nm].add(pid)

        # 2. Extract TextAssets + UGUI Text across nodes
        text_assets: List[Tuple[str, int, str, str]] = []  # (node, pid, name, text)
        speakers_seen: Dict[str, int] = {}
        ui_text_targets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        touched_nodes: set[str] = set()

        for nm, buf in sorted(node_buffers.items()):
            if nm == "globalgamemanagers.assets":
                continue
            try:
                sf = SerializedFile(buf)
            except Exception:
                continue

            # Map (fileID, script_pathID) -> True if it's UnityEngine.UI.Text
            def is_ugui_text_ref(fid: int, spid: int) -> bool:
                if fid == 0:
                    return spid in ugui_text_scripts.get(nm, set())
                if 1 <= fid <= len(sf.externals):
                    ext_nm = sf.externals[fid - 1]
                    return spid in ugui_text_scripts.get(ext_nm, set())
                return False

            node_has_content = False
            for obj in sf.objects:
                if obj.class_id == 49:  # TextAsset
                    raw = sf.get_object_bytes(obj)
                    parsed = parse_text_asset(raw)
                    if parsed is None:
                        continue
                    asset_name, body_bytes = parsed
                    try:
                        txt = body_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        continue
                    if not JP_RE.search(txt):
                        continue
                    text_assets.append((nm, obj.path_id, asset_name, txt))
                    node_has_content = True
                    for line in txt.splitlines():
                        if line.startswith("#speaker="):
                            spk = line[9:].strip()
                            if spk and JP_RE.search(spk):
                                speakers_seen[spk] = speakers_seen.get(spk, 0) + 1

                elif obj.class_id == 114 and obj.byte_size >= 128:  # MonoBehaviour
                    raw = sf.get_object_bytes(obj)
                    s_fid, s_pid = struct.unpack_from("<iq", raw, 16)
                    if not is_ugui_text_ref(s_fid, s_pid):
                        continue
                    parsed_ui = parse_ugui_text(raw)
                    if parsed_ui is None:
                        continue
                    text_off, ui_str = parsed_ui
                    if not JP_RE.search(ui_str):
                        continue
                    ui_text_targets[ui_str].append(
                        {"node": nm, "path_id": obj.path_id, "text_offset": text_off}
                    )
                    node_has_content = True

            if node_has_content:
                touched_nodes.add(nm)
                (unpacked_assets_dir / nm).write_bytes(buf)

        docs: List[DocumentIR] = []

        # Doc 1: Speaker names (database)
        if speakers_seen:
            spk_units: List[TextUnit] = []
            for idx, (spk, cnt) in enumerate(
                sorted(speakers_seen.items(), key=lambda kv: (-kv[1], kv[0])), 1
            ):
                spk_units.append(
                    TextUnit(
                        uid=f"{idx:04d}",
                        source=spk,
                        context=f"speaker_count={cnt}",
                        tokens=extract_critical_tokens(spk, profile="unity"),
                        meta={"kind": "speaker", "orig_speaker": spk},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_speakers",
                    doc_kind="database",
                    rel_txt_path="database/db_speakers.txt",
                    source_file="resources.assets#speakers",
                    token_profile="unity",
                    encoding="utf-8",
                    units=spk_units,
                    meta={"unity_kind": "speakers"},
                )
            )

        # Doc 2: UGUI UI Text (database, deduplicated)
        if ui_text_targets:
            ui_units: List[TextUnit] = []
            for idx, (ui_str, targets) in enumerate(ui_text_targets.items(), 1):
                # Escape literal newlines for single-line anchored IR
                escaped = ui_str.replace("\r\n", "\\n").replace("\n", "\\n")
                has_crlf = "\r\n" in ui_str
                ui_units.append(
                    TextUnit(
                        uid=f"{idx:04d}",
                        source=escaped,
                        context=f"ui_refs={len(targets)}",
                        tokens=extract_critical_tokens(escaped, profile="unity"),
                        meta={
                            "kind": "ugui_text",
                            "has_crlf": has_crlf,
                            "targets": targets,
                        },
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_ui_text",
                    doc_kind="database",
                    rel_txt_path="database/db_ui_text.txt",
                    source_file="level0#UnityEngine.UI.Text",
                    token_profile="unity",
                    encoding="utf-8",
                    units=ui_units,
                    meta={"unity_kind": "ugui_text"},
                )
            )

        # Doc 3: Assembly-CSharp.dll #US strings (database)
        dll_src = data_dir / "Managed" / "Assembly-CSharp.dll"
        has_dll = False
        if dll_src.is_file():
            dll_bytes = dll_src.read_bytes()
            dll_entries = extract_dotnet_us_strings(dll_bytes)
            if dll_entries:
                has_dll = True
                shutil.copy2(dll_src, unpacked_assets_dir / "Assembly-CSharp.dll")
                dll_units: List[TextUnit] = []
                for idx, ent in enumerate(dll_entries, 1):
                    orig = ent["text"]
                    escaped = orig.replace("\r\n", "\\n").replace("\n", "\\n")
                    dll_units.append(
                        TextUnit(
                            uid=f"{idx:04d}",
                            source=escaped,
                            context=f"dll_max_chars={(ent['slot_len'] - 2) // 2}",
                            tokens=extract_critical_tokens(escaped, profile="unity"),
                            meta={
                                "kind": "dll_us",
                                "us_abs_offset": ent["us_abs_offset"],
                                "slot_len": ent["slot_len"],
                                "has_crlf": "\r\n" in orig,
                            },
                        )
                    )
                docs.append(
                    DocumentIR(
                        doc_id="db_assembly_strings",
                        doc_kind="database",
                        rel_txt_path="database/db_assembly_strings.txt",
                        source_file=f"{data_dir.name}/Managed/Assembly-CSharp.dll",
                        token_profile="unity",
                        encoding="utf-8",
                        units=dll_units,
                        meta={"unity_kind": "dll_us"},
                    )
                )

        # Docs 4+: Grouped TextAsset scenario scripts
        grouped = _group_text_assets(text_assets)
        for grp_name, items in grouped:
            units: List[TextUnit] = []
            seq = 0
            for nm, pid, asset_name, txt in items:
                cur_speaker: Optional[str] = None
                for line_idx, line in enumerate(txt.splitlines()):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    if stripped.startswith("#"):
                        if stripped.startswith("#speaker="):
                            cur_speaker = stripped[9:].strip() or None
                        continue
                    if not JP_RE.search(stripped):
                        continue
                    seq += 1
                    units.append(
                        TextUnit(
                            uid=f"{seq:04d}",
                            source=line,
                            speaker=cur_speaker,
                            context=asset_name,
                            tokens=extract_critical_tokens(line, profile="unity"),
                            meta={
                                "kind": "text_asset_line",
                                "node": nm,
                                "path_id": pid,
                                "asset_name": asset_name,
                                "line_index": line_idx,
                            },
                        )
                    )
            if units:
                doc_id = f"sc_{grp_name.lower()}"
                docs.append(
                    DocumentIR(
                        doc_id=doc_id,
                        doc_kind="script",
                        rel_txt_path=f"scripts/{doc_id}.txt",
                        source_file=f"resources.assets#{grp_name} ({len(items)} files)",
                        token_profile="unity",
                        encoding="utf-8",
                        units=units,
                        meta={"unity_kind": "text_assets", "asset_count": len(items)},
                    )
                )

        if not docs:
            raise RuntimeError(f"未在 {data_dir} 中提取到任何可翻译的 Unity 文本资产。")

        manifest_docs: List[Dict[str, Any]] = []
        db_docs = 0
        sc_docs = 0
        total_units = 0
        for doc in docs:
            workspace.save_document_map(doc)
            out_txt = workspace.to_translate_path(doc)
            out_txt.parent.mkdir(parents=True, exist_ok=True)
            out_txt.write_text(format_anchored_text(doc), encoding="utf-8")
            total_units += len(doc.units)
            if doc.doc_kind == "database":
                db_docs += 1
            else:
                sc_docs += 1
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
            engine_family="rpg",
            adapter_name=self.name,
            engine_label=f"Unity 静态资产 ({'data.unity3d' if use_bundle else '*.assets'})",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "data_dir_name": data_dir.name,
                "use_bundle": use_bundle,
                "touched_nodes": sorted(touched_nodes),
                "has_dll": has_dll,
                "text_asset_count": len(text_assets),
            },
            stats={
                "total_documents": len(docs),
                "database_documents": db_docs,
                "script_documents": sc_docs,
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
        docs = workspace.load_all_document_maps()
        meta = manifest.adapter_meta
        data_dir_name = str(meta["data_dir_name"])
        use_bundle = bool(meta["use_bundle"])
        touched_nodes = list(meta.get("touched_nodes", []))
        unpacked_assets_dir = workspace.unpacked_dir / "unity_assets"

        # 1. Collect speaker map, UGUI edits, TextAsset line edits, and DLL patches
        speaker_map: Dict[str, str] = {}
        ui_edits_by_node: Dict[str, Dict[int, Tuple[int, str]]] = defaultdict(dict)
        ta_edits_by_node: Dict[str, Dict[int, Dict[int, str]]] = defaultdict(lambda: defaultdict(dict))
        dll_patches: List[Tuple[int, int, str]] = []
        updated_units = 0

        for doc in docs:
            uid_map = translated_docs.get(doc.doc_id)
            if not uid_map:
                continue
            ukind = doc.meta.get("unity_kind")
            if ukind == "speakers":
                for u in doc.units:
                    if u.uid in uid_map and uid_map[u.uid] != u.source:
                        speaker_map[str(u.meta["orig_speaker"])] = uid_map[u.uid]
                        updated_units += 1
            elif ukind == "ugui_text":
                for u in doc.units:
                    if u.uid not in uid_map:
                        continue
                    tr = uid_map[u.uid]
                    if tr == u.source:
                        continue
                    eol = "\r\n" if u.meta.get("has_crlf") else "\n"
                    real_text = tr.replace("\\n", eol)
                    for tgt in u.meta["targets"]:
                        ui_edits_by_node[str(tgt["node"])][int(tgt["path_id"])] = (
                            int(tgt["text_offset"]),
                            real_text,
                        )
                    updated_units += 1
            elif ukind == "dll_us":
                for u in doc.units:
                    if u.uid not in uid_map:
                        continue
                    tr = uid_map[u.uid]
                    if tr == u.source:
                        continue
                    eol = "\r\n" if u.meta.get("has_crlf") else "\n"
                    real_text = tr.replace("\\n", eol)
                    dll_patches.append(
                        (int(u.meta["us_abs_offset"]), int(u.meta["slot_len"]), real_text)
                    )
                    updated_units += 1
            elif ukind == "text_assets":
                for u in doc.units:
                    if u.uid not in uid_map:
                        continue
                    tr = uid_map[u.uid]
                    if tr == u.source:
                        continue
                    nm = str(u.meta["node"])
                    pid = int(u.meta["path_id"])
                    lidx = int(u.meta["line_index"])
                    ta_edits_by_node[nm][pid][lidx] = tr
                    updated_units += 1

        # 2. Rebuild modified SerializedFile nodes
        modified_nodes: Dict[str, bytes] = {}
        for nm in touched_nodes:
            src_node_path = unpacked_assets_dir / nm
            if not src_node_path.is_file():
                continue
            buf = src_node_path.read_bytes()
            sf = SerializedFile(buf)
            replacements: Dict[int, bytes] = {}

            # Apply UGUI Text edits
            for pid, (text_off, new_text) in ui_edits_by_node.get(nm, {}).items():
                obj = sf.objects_by_id.get(pid)
                if obj is None:
                    continue
                raw = sf.get_object_bytes(obj)
                replacements[pid] = patch_ugui_text(raw, text_off, new_text)

            # Apply TextAsset line edits & speaker replacements
            node_ta_edits = ta_edits_by_node.get(nm, {})
            if node_ta_edits or speaker_map:
                for obj in sf.objects:
                    if obj.class_id != 49:
                        continue
                    line_edits = node_ta_edits.get(obj.path_id)
                    if not line_edits and not speaker_map:
                        continue
                    raw = sf.get_object_bytes(obj)
                    parsed = parse_text_asset(raw)
                    if parsed is None:
                        continue
                    asset_name, body_bytes = parsed
                    has_bom = body_bytes.startswith(b"\xef\xbb\xbf")
                    try:
                        txt = body_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        continue
                    eol = _detect_eol(txt)
                    ends_with_nl = txt.endswith("\n")
                    lines = txt.splitlines()
                    changed = False
                    if line_edits:
                        for lidx, new_line in line_edits.items():
                            if 0 <= lidx < len(lines) and lines[lidx] != new_line:
                                lines[lidx] = new_line
                                changed = True
                    if speaker_map:
                        for i, ln in enumerate(lines):
                            if ln.startswith("#speaker="):
                                spk = ln[9:].strip()
                                if spk in speaker_map:
                                    lines[i] = f"#speaker={speaker_map[spk]}"
                                    changed = True
                    if changed:
                        rebuilt_txt = eol.join(lines) + (eol if ends_with_nl else "")
                        out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + rebuilt_txt.encode("utf-8")
                        replacements[obj.path_id] = build_text_asset(asset_name, out_bytes)

            if replacements:
                modified_nodes[nm] = sf.rebuild(replacements)

        outputs: List[Path] = []
        out_data_dir = workspace.patch_output_dir / data_dir_name
        out_data_dir.mkdir(parents=True, exist_ok=True)

        # 3. Repack data.unity3d (or write loose modified .assets)
        if modified_nodes:
            if use_bundle:
                orig_bundle = Path(manifest.game_dir) / data_dir_name / "data.unity3d"
                if not orig_bundle.is_file():
                    raise FileNotFoundError(f"找不到原始封包：{orig_bundle}")
                fs = UnityFSArchive(orig_bundle)
                out_bundle = out_data_dir / "data.unity3d"
                fs.repack(out_bundle, modified_nodes)
                outputs.append(out_bundle)
            else:
                for nm, new_buf in modified_nodes.items():
                    out_fp = out_data_dir / nm
                    out_fp.write_bytes(new_buf)
                    outputs.append(out_fp)

        # 4. Patch Assembly-CSharp.dll if needed
        dll_patched = 0
        dll_skipped = 0
        if dll_patches:
            src_dll = unpacked_assets_dir / "Assembly-CSharp.dll"
            if src_dll.is_file():
                new_dll, dll_patched, dll_skipped = patch_dotnet_us_strings(
                    src_dll.read_bytes(), dll_patches
                )
                if dll_patched > 0:
                    out_dll = out_data_dir / "Managed" / "Assembly-CSharp.dll"
                    out_dll.parent.mkdir(parents=True, exist_ok=True)
                    out_dll.write_bytes(new_dll)
                    outputs.append(out_dll)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["dll_us_patched"] = dll_patched
        manifest.stats["dll_us_skipped_overflow"] = dll_skipped
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
