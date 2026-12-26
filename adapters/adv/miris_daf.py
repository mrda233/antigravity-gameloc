"""
Pure-Python bidirectional adapter for Studio Mebius (すたじおみりす) DAF/SNR ADV engine
(e.g. 月陽炎 / 月陽炎 FD 千秋恋歌 DVD Edition: scenario.arc / scenari2.arc).

Archive container:
  - Header: 4B magic `DAF\\x1a` + uint32 entry_count
  - Directory: entry_count * 32B entries (`uint32 offset`, `uint32 size`, `24B NUL-padded ASCII name`)
  - Data: concatenated `.snr` entries

Script entry (`SNR\\x1a`):
  - Header: 4B magic `SNR\\x1a` + uint32 comp_size + uint32 uncomp_size
  - Payload (`comp_size` bytes):
      Layer 1: byte-wise sub/add key stream (profile-specific: main vs FD)
      Layer 2: dword-wise XOR with rol32(key, 3), seed = 0x3977141B
      Inner:   4B MSB-first CRC-32 (poly 0x04C11DB7, init/xorout 0xFFFFFFFF) + zlib stream

Bytecode stream (decompressed):
  - Variable-length records: `uint16 opcode`, `uint16 record_len`, 14B header/params, optional NUL-terminated strings
  - End sentinel: `00 00 ff ff ...`
  - Text opcodes:
      0x0001: Scene / chapter title (at +18)
      0x0008: Choice menu (`uint16 count` at +10, followed by `count` NUL-terminated strings at +18)
      0x0013: Main dialogue / narration (at +18)
      0x0014: Sub-dialogue / monologue (at +18)
      0x0015: Speaker name (at +18; empty string clears speaker)
  - Jump-offset opcodes (relocated automatically on inject):
      0x0006: Unconditional jump (`uint32 target_offset` at +6)
      0x0007: Conditional jump (`uint32 target_offset` at +6)
"""

from __future__ import annotations

import shutil
import struct
import zlib
from collections import OrderedDict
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
    MarkerEntry,
    ProjectManifest,
    TextUnit,
)
from core.token_guard import extract_critical_tokens
from core.workspace import GameWorkspace

DAF_MAGIC = b"DAF\x1a"
SNR_MAGIC = b"SNR\x1a"
L2_SEED = 0x3977141B

# Known Layer-1 decryption profiles: (name, init_key, add_r, div_r, step)
L1_PROFILES: Dict[str, Tuple[int, int, int, int]] = {
    "tukikage_main": (0x84, 2, 3, 0x99),
    "tukikage_fd": (0x71, 4, 5, 0x47),
}

_TEXT_SINGLE_OPCODES = (0x0001, 0x0013, 0x0014)
_CHOICE_OPCODE = 0x0008
_SPEAKER_OPCODE = 0x0015
_JUMP_OPCODES = (0x0006, 0x0007)

_GBK_PUNCT_MAP = str.maketrans(
    {
        "・": "·",
        "〜": "～",
        "―": "—",
        "−": "－",
        "♥": "♡",
        "♪": "♪",
    }
)


def _make_crc32_msb_table(poly: int = 0x04C11DB7) -> List[int]:
    tbl: List[int] = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFFFFFFFF if (c & 0x80000000) else ((c << 1) & 0xFFFFFFFF)
        tbl.append(c)
    return tbl


_CRC32_MSB_TABLE = _make_crc32_msb_table()


def crc32_miris(data: bytes) -> int:
    """Standard MSB-first CRC-32 (poly 0x04C11DB7, init 0xFFFFFFFF, xorout 0xFFFFFFFF)."""
    c = 0xFFFFFFFF
    tbl = _CRC32_MSB_TABLE
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ tbl[((c >> 24) ^ b) & 0xFF]
    return (~c) & 0xFFFFFFFF


def _rol32(v: int, n: int) -> int:
    v &= 0xFFFFFFFF
    return ((v << n) | (v >> (32 - n))) & 0xFFFFFFFF


def _decrypt_layer1(buf: bytearray, init_key: int, add_r: int, div_r: int, step: int) -> None:
    key = init_key
    for i in range(len(buf)):
        buf[i] = (buf[i] - key) & 0xFF
        r = i & 15
        if r > 0:
            key = (key + step * ((r + add_r) // div_r)) & 0xFF


def _encrypt_layer1(buf: bytearray, init_key: int, add_r: int, div_r: int, step: int) -> None:
    key = init_key
    for i in range(len(buf)):
        buf[i] = (buf[i] + key) & 0xFF
        r = i & 15
        if r > 0:
            key = (key + step * ((r + add_r) // div_r)) & 0xFF


def _xor_layer2(buf: bytearray, seed: int = L2_SEED) -> None:
    """Layer 2 is symmetric XOR (same for encrypt and decrypt)."""
    key = seed
    for i in range(len(buf) // 4):
        key = _rol32(key, 3)
        off = i * 4
        val = struct.unpack_from("<I", buf, off)[0] ^ key
        struct.pack_into("<I", buf, off, val)
        key = (key + seed) & 0xFFFFFFFF


@dataclass
class DafEntry:
    name: str
    offset: int
    size: int
    raw_name: bytes


def parse_daf_archive(raw: bytes) -> List[Tuple[DafEntry, bytes]]:
    """Parse a DAF\\x1a archive into ordered (entry, bytes) pairs."""
    if len(raw) < 8 or raw[:4] != DAF_MAGIC:
        raise ValueError("不是有效的 DAF\\x1a 封包")
    cnt = struct.unpack_from("<I", raw, 4)[0]
    if 8 + cnt * 32 > len(raw):
        raise ValueError(f"DAF 目录表越界：entries={cnt}, size={len(raw)}")
    items: List[Tuple[DafEntry, bytes]] = []
    for i in range(cnt):
        off, sz, name_raw = struct.unpack_from("<II24s", raw, 8 + i * 32)
        name = name_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        if off + sz > len(raw):
            raise ValueError(f"DAF 条目越界：{name} ({off}+{sz} > {len(raw)})")
        items.append((DafEntry(name=name, offset=off, size=sz, raw_name=name_raw), raw[off : off + sz]))
    return items


def build_daf_archive(items: List[Tuple[DafEntry, bytes]]) -> bytes:
    """Pack ordered (entry, bytes) pairs into a valid DAF\\x1a archive."""
    cnt = len(items)
    header = bytearray(8 + cnt * 32)
    struct.pack_into("<4sI", header, 0, DAF_MAGIC, cnt)
    cur_off = len(header)
    body_parts: List[bytes] = []
    for i, (entry, data) in enumerate(items):
        name_bytes = entry.raw_name if len(entry.raw_name) == 24 else entry.name.encode("ascii", errors="ignore")[:23].ljust(24, b"\x00")
        struct.pack_into("<II24s", header, 8 + i * 32, cur_off, len(data), name_bytes)
        body_parts.append(data)
        cur_off += len(data)
    return bytes(header) + b"".join(body_parts)


def decode_snr_bytes(snr_bytes: bytes, profile_name: str) -> bytes:
    """Decrypt, verify CRC-32, and decompress a single SNR\\x1a script."""
    if len(snr_bytes) < 16 or snr_bytes[:4] != SNR_MAGIC:
        raise ValueError("不是有效的 SNR\\x1a 脚本")
    comp_sz, uncomp_sz = struct.unpack_from("<II", snr_bytes, 4)
    if 12 + comp_sz > len(snr_bytes):
        raise ValueError("SNR 压缩体长度越界")
    payload = bytearray(snr_bytes[12 : 12 + comp_sz])
    _decrypt_layer1(payload, *L1_PROFILES[profile_name])
    _xor_layer2(payload)
    stored_crc = struct.unpack_from("<I", payload, 0)[0]
    comp_body = bytes(payload[4:])
    calc_crc = crc32_miris(comp_body)
    if stored_crc != calc_crc:
        raise ValueError(f"SNR CRC-32 校验失败：0x{stored_crc:08x} != 0x{calc_crc:08x}")
    raw = zlib.decompress(comp_body)
    if len(raw) != uncomp_sz:
        raise ValueError(f"SNR 解压长度不匹配：{len(raw)} != {uncomp_sz}")
    return raw


def encode_snr_bytes(raw_bytecode: bytes, profile_name: str) -> bytes:
    """Compress, prepend MSB-first CRC-32, and encrypt a single SNR\\x1a script."""
    comp_body = zlib.compress(raw_bytecode, level=6)
    crc = crc32_miris(comp_body)
    payload = bytearray(4 + len(comp_body))
    struct.pack_into("<I", payload, 0, crc)
    payload[4:] = comp_body
    _xor_layer2(payload)
    _encrypt_layer1(payload, *L1_PROFILES[profile_name])
    hdr = struct.pack("<4sII", SNR_MAGIC, len(payload), len(raw_bytecode))
    return hdr + bytes(payload)


def detect_snr_profile(snr_bytes: bytes) -> Optional[str]:
    """Probe known Layer-1 profiles against a single SNR\\x1a entry."""
    if len(snr_bytes) < 16 or snr_bytes[:4] != SNR_MAGIC:
        return None
    for pname in L1_PROFILES:
        try:
            decode_snr_bytes(snr_bytes, pname)
            return pname
        except Exception:
            continue
    return None


def _parse_snr_records(raw: bytes) -> Tuple[List[Tuple[int, int, bytes]], int, bytes]:
    """
    Parse decompressed SNR bytecode into:
      - records: list of (orig_offset, opcode, record_bytes)
      - sentinel_offset: offset of end sentinel (`00 00 ff ff ...`)
      - trailing_bytes: end sentinel + any trailing padding bytes
    """
    records: List[Tuple[int, int, bytes]] = []
    pos = 0
    n = len(raw)
    while pos + 4 <= n:
        op, rlen = struct.unpack_from("<HH", raw, pos)
        if op == 0 and rlen == 0xFFFF:
            return records, pos, raw[pos:]
        if rlen < 4 or pos + rlen > n:
            raise ValueError(f"SNR 字节码记录异常：offset=0x{pos:x}, op=0x{op:04x}, len={rlen}")
        records.append((pos, op, raw[pos : pos + rlen]))
        pos += rlen
    return records, pos, raw[pos:]


def _encode_target_text(text: str, orig_source: str) -> bytes:
    """
    Encode text for GBK-patched MIRIS engine.
    Always prefers GBK (even when text == orig_source, e.g. 悠志郎 or ……！)
    so GB2312_CHARSET rendering never turns CP932 bytes into mojibake.
    """
    norm = text.translate(_GBK_PUNCT_MAP)
    try:
        return norm.encode("gbk")
    except UnicodeEncodeError:
        return norm.encode("gbk", errors="replace")


def _route_group_key(arc_tag: str, snr_name: str) -> str:
    stem = snr_name.rsplit(".", 1)[0].lower()
    head = stem.split("_", 1)[0] if "_" in stem else stem
    return f"{arc_tag}_{head}"


_CREATEFONT_SJIS_SIG = b"\x6a\x31\x6a\x00\x6a\x00\x6a\x00\x68\x80\x00\x00\x00"
_CREATEFONT_GBK_SIG = b"\x6a\x31\x6a\x00\x6a\x00\x6a\x00\x68\x86\x00\x00\x00"
_ENUMFONT_SJIS_SIG = b"\xc6\x44\x24\x4f\x80"
_ENUMFONT_GBK_SIG = b"\xc6\x44\x24\x4f\x86"
_MS_GOTHIC_SJIS = "ＭＳ ゴシック".encode("cp932") + b"\x00"
_CN_FONT_GBK = "黑体".encode("gbk") + b"\x00"
_EXE_SJIS_TO_GBK_STRINGS: List[Tuple[bytes, bytes]] = [
    (_MS_GOTHIC_SJIS, _CN_FONT_GBK),
    (
        "月陽炎\u3000～つきかげろう～".encode("cp932") + b"\x00",
        "月阳炎　～月阳炎～".encode("gbk") + b"\x00",
    ),
    (
        "月陽炎\u3000～千秋恋歌～".encode("cp932") + b"\x00",
        "月阳炎　～千秋恋歌～".encode("gbk") + b"\x00",
    ),
    (
        "ゲームを終了してもよろしいですか？".encode("cp932") + b"\x00",
        "确定要退出游戏吗？".encode("gbk") + b"\x00",
    ),
    (
        "%4ld年%02ld月%02ld日 %02ld:%02ld".encode("cp932") + b"\x00",
        "%4ld年%02ld月%02ld日 %02ld:%02ld".encode("gbk") + b"\x00",
    ),
    ("字/秒".encode("cp932") + b"\x00", "字/秒".encode("gbk") + b"\x00"),
    ("ゃゅょ』，．】］゛゜〉》〕｝".encode("cp932") + b"\x00", "。，、』！？】）》〕｝…—".encode("gbk") + b"\x00"),
]


def patch_miris_exe_gbk(exe_bytes: bytes) -> Tuple[bytes, Dict[str, int]]:
    """
    Patch Studio Mebius Win32 executable (tukikage.exe / tuki_fun.exe) for native GBK Chinese rendering:
      - CreateFontA: SHIFTJIS_CHARSET (0x80) -> GB2312_CHARSET (0x86)
      - EnumFontFamiliesExA: lfCharSet 0x80 -> 0x86
      - Default font face & built-in UI strings (save date format, 字/秒, kinsoku) converted CP932 -> GBK
    """
    buf = bytearray(exe_bytes)
    cf_cnt = 0
    pos = 0
    while True:
        idx = buf.find(_CREATEFONT_SJIS_SIG, pos)
        if idx < 0:
            break
        buf[idx : idx + len(_CREATEFONT_SJIS_SIG)] = _CREATEFONT_GBK_SIG
        cf_cnt += 1
        pos = idx + len(_CREATEFONT_GBK_SIG)

    ef_cnt = 0
    pos = 0
    while True:
        idx = buf.find(_ENUMFONT_SJIS_SIG, pos)
        if idx < 0:
            break
        buf[idx : idx + len(_ENUMFONT_SJIS_SIG)] = _ENUMFONT_GBK_SIG
        ef_cnt += 1
        pos = idx + len(_ENUMFONT_GBK_SIG)

    str_cnt = 0
    for sjis_b, gbk_b in _EXE_SJIS_TO_GBK_STRINGS:
        if len(gbk_b) > len(sjis_b):
            continue
        repl = gbk_b.ljust(len(sjis_b), b"\x00")
        pos = 0
        while True:
            idx = buf.find(sjis_b, pos)
            if idx < 0:
                break
            buf[idx : idx + len(sjis_b)] = repl
            str_cnt += 1
            pos = idx + len(sjis_b)

    return bytes(buf), {"createfont_patched": cf_cnt, "enumfont_patched": ef_cnt, "strings_patched": str_cnt}


def _probe_miris_archives(game_dir: Path) -> List[Dict[str, Any]]:
    """Detect all valid DAF\\x1a archives containing SNR\\x1a scripts in game_dir."""
    found: List[Dict[str, Any]] = []
    for arc_fp in sorted(game_dir.glob("*.arc")):
        try:
            head = arc_fp.read_bytes()[:8]
            if len(head) < 8 or head[:4] != DAF_MAGIC:
                continue
            raw = arc_fp.read_bytes()
            items = parse_daf_archive(raw)
        except Exception:
            continue
        snr_items = [(e, d) for e, d in items if e.name.lower().endswith(".snr") and d[:4] == SNR_MAGIC]
        if not snr_items:
            continue
        prof = detect_snr_profile(snr_items[0][1])
        if not prof:
            continue
        arc_tag = "fd" if ("2" in arc_fp.stem.lower() or prof == "tukikage_fd") else "main"
        found.append(
            {
                "arc_file": arc_fp.name,
                "arc_tag": arc_tag,
                "profile": prof,
                "snr_count": len(snr_items),
                "total_entries": len(items),
            }
        )
    return found


def _rebuild_snr_bytecode(
    raw: bytes,
    rec_updates: Dict[int, Any],
    speaker_map: Dict[str, str],
) -> bytes:
    """
    Rebuild a decompressed SNR bytecode buffer with updated text records and
    relocated 0x0006 / 0x0007 jump target offsets.
    """
    records, sentinel_off, trailing = _parse_snr_records(raw)

    new_records: List[Tuple[int, int, bytearray]] = []
    offset_map: Dict[int, int] = {}
    cur_off = 0

    for rec_idx, (orig_off, op, rec_bytes) in enumerate(records):
        offset_map[orig_off] = cur_off
        if rec_idx in rec_updates:
            upd = rec_updates[rec_idx]
            if op in _TEXT_SINGLE_OPCODES:
                new_text, orig_src = upd
                encoded = _encode_target_text(new_text, orig_src) + b"\x00"
                rebuilt = bytearray(rec_bytes[:18]) + encoded
                struct.pack_into("<H", rebuilt, 2, len(rebuilt))
            elif op == _CHOICE_OPCODE:
                # upd is dict {choice_idx: (new_text, orig_src)}
                n_ch = struct.unpack_from("<H", rec_bytes, 10)[0]
                orig_parts = rec_bytes[18:].split(b"\x00")[:n_ch]
                rebuilt_parts: List[bytes] = []
                for ci in range(n_ch):
                    if ci in upd:
                        nt, os_ = upd[ci]
                        rebuilt_parts.append(_encode_target_text(nt, os_))
                    else:
                        rebuilt_parts.append(orig_parts[ci] if ci < len(orig_parts) else b"")
                rebuilt = bytearray(rec_bytes[:18]) + b"\x00".join(rebuilt_parts) + b"\x00"
                struct.pack_into("<H", rebuilt, 2, len(rebuilt))
            else:
                rebuilt = bytearray(rec_bytes)
        elif op == _SPEAKER_OPCODE and len(rec_bytes) > 19:
            orig_spk = rec_bytes[18:].split(b"\x00", 1)[0].decode("cp932", errors="replace")
            if orig_spk and orig_spk in speaker_map:
                new_spk = speaker_map[orig_spk]
                encoded = _encode_target_text(new_spk, orig_spk) + b"\x00"
                rebuilt = bytearray(rec_bytes[:18]) + encoded
                struct.pack_into("<H", rebuilt, 2, len(rebuilt))
            else:
                rebuilt = bytearray(rec_bytes)
        else:
            rebuilt = bytearray(rec_bytes)

        new_records.append((orig_off, op, rebuilt))
        cur_off += len(rebuilt)

    offset_map[sentinel_off] = cur_off

    # Relocate all 0x0006 / 0x0007 jump target offsets at +6
    out = bytearray()
    for _orig_off, op, rebuilt in new_records:
        if op in _JUMP_OPCODES and len(rebuilt) >= 10:
            old_target = struct.unpack_from("<I", rebuilt, 6)[0]
            if old_target in offset_map:
                struct.pack_into("<I", rebuilt, 6, offset_map[old_target])
        out.extend(rebuilt)
    out.extend(trailing)
    return bytes(out)


class MirisDafAdapter(GameAdapter):
    """Pure-Python bidirectional adapter for Studio Mebius DAF/SNR ADV engine."""

    name = "miris_daf"
    family = "adv"
    priority = 18

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        archives = _probe_miris_archives(game_dir)
        if not archives:
            return None
        total_snr = sum(a["snr_count"] for a in archives)
        names = ", ".join(f"{a['arc_file']}({a['snr_count']})" for a in archives)
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=f"Studio Mebius DAF/SNR ({names})",
            confidence=0.97,
            encoding="utf-8",
            details={
                "archives": archives,
                "total_snr": total_snr,
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        archives = _probe_miris_archives(game_dir)
        if not archives:
            raise FileNotFoundError(f"未在 {game_dir} 检测到有效的 Studio Mebius DAF/SNR 脚本封包")

        unpacked_dir = workspace.unpacked_dir
        unpacked_dir.mkdir(parents=True, exist_ok=True)

        unique_speakers: "OrderedDict[str, int]" = OrderedDict()
        grouped_units: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

        for arc_info in archives:
            arc_file = arc_info["arc_file"]
            arc_tag = arc_info["arc_tag"]
            profile = arc_info["profile"]
            src_arc = game_dir / arc_file
            dst_arc = unpacked_dir / arc_file
            shutil.copy2(src_arc, dst_arc)

            entries = parse_daf_archive(dst_arc.read_bytes())
            for entry, snr_bytes in entries:
                if not entry.name.lower().endswith(".snr") or snr_bytes[:4] != SNR_MAGIC:
                    continue
                raw = decode_snr_bytes(snr_bytes, profile)
                records, _sent, _trail = _parse_snr_records(raw)

                gkey = _route_group_key(arc_tag, entry.name)
                if gkey not in grouped_units:
                    grouped_units[gkey] = {
                        "arc_file": arc_file,
                        "arc_tag": arc_tag,
                        "units": [],
                        "markers": [],
                        "seq": 0,
                    }
                bucket = grouped_units[gkey]
                cur_speaker: Optional[str] = None
                file_first = True

                for rec_idx, (_orig_off, op, rec_bytes) in enumerate(records):
                    if op == _SPEAKER_OPCODE:
                        spk = rec_bytes[18:].split(b"\x00", 1)[0].decode("cp932", errors="replace").strip()
                        if spk:
                            cur_speaker = spk
                            unique_speakers[spk] = unique_speakers.get(spk, 0) + 1
                        else:
                            cur_speaker = None
                        continue

                    if op in _TEXT_SINGLE_OPCODES:
                        text = rec_bytes[18:].split(b"\x00", 1)[0].decode("cp932", errors="replace")
                        if not text.strip():
                            continue
                        bucket["seq"] += 1
                        uid = f"{bucket['seq']:04d}"
                        if file_first:
                            bucket["markers"].append(
                                MarkerEntry(before_uid=uid, text=f"---------- 【{arc_file} :: {entry.name}】 ----------")
                            )
                            file_first = False
                        spk_for_unit = cur_speaker if op in (0x0013, 0x0014) else None
                        field_name = "title" if op == 0x0001 else ("monologue" if op == 0x0014 else "dialogue")
                        bucket["units"].append(
                            TextUnit(
                                uid=uid,
                                source=text,
                                speaker=spk_for_unit,
                                field_name=field_name,
                                context=f"{entry.name}#R{rec_idx}",
                                tokens=extract_critical_tokens(text, profile="adv"),
                                meta={
                                    "arc_file": arc_file,
                                    "snr_name": entry.name,
                                    "rec_index": rec_idx,
                                    "opcode": op,
                                },
                            )
                        )
                    elif op == _CHOICE_OPCODE:
                        n_ch = struct.unpack_from("<H", rec_bytes, 10)[0]
                        parts = rec_bytes[18:].split(b"\x00")[:n_ch]
                        for ci, raw_part in enumerate(parts):
                            ch_text = raw_part.decode("cp932", errors="replace")
                            if not ch_text.strip():
                                continue
                            bucket["seq"] += 1
                            uid = f"{bucket['seq']:04d}"
                            if file_first:
                                bucket["markers"].append(
                                    MarkerEntry(before_uid=uid, text=f"---------- 【{arc_file} :: {entry.name}】 ----------")
                                )
                                file_first = False
                            bucket["units"].append(
                                TextUnit(
                                    uid=uid,
                                    source=ch_text,
                                    speaker=None,
                                    field_name=f"choice_{ci + 1}",
                                    context=f"{entry.name}#R{rec_idx}:C{ci}",
                                    tokens=extract_critical_tokens(ch_text, profile="adv"),
                                    meta={
                                        "arc_file": arc_file,
                                        "snr_name": entry.name,
                                        "rec_index": rec_idx,
                                        "opcode": op,
                                        "choice_index": ci,
                                    },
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
                    source_file=",".join(a["arc_file"] for a in archives),
                    token_profile="adv",
                    encoding="utf-8",
                    units=name_units,
                    meta={"kind": "speaker_names"},
                )
            )

        # 2. Route-grouped script documents
        for gkey, bucket in grouped_units.items():
            if not bucket["units"]:
                continue
            docs.append(
                DocumentIR(
                    doc_id=f"script_{gkey}",
                    doc_kind="script",
                    rel_txt_path=f"scripts/{gkey}.txt",
                    source_file=bucket["arc_file"],
                    token_profile="adv",
                    encoding="utf-8",
                    units=bucket["units"],
                    markers=bucket["markers"],
                    meta={"arc_file": bucket["arc_file"], "arc_tag": bucket["arc_tag"]},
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
            engine_label="Studio Mebius DAF/SNR (ADV)",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={"archives": archives},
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
        archives = list(manifest.adapter_meta.get("archives") or [])
        if not archives:
            raise RuntimeError("manifest 缺少 archives 元数据")

        docs = workspace.load_all_document_maps()
        speaker_map: Dict[str, str] = {}
        # arc_file -> snr_name -> rec_index -> update payload
        updates_by_arc: Dict[str, Dict[str, Dict[int, Any]]] = {}

        for doc in docs:
            if doc.doc_id not in translated_docs:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                if unit.uid not in uid_map:
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{unit.uid}]")
                tr = uid_map[unit.uid]
                if unit.meta.get("op") == "speaker_name":
                    speaker_map[str(unit.meta["orig_speaker"])] = tr
                    continue
                arc_file = str(unit.meta["arc_file"])
                snr_name = str(unit.meta["snr_name"])
                rec_idx = int(unit.meta["rec_index"])
                op = int(unit.meta["opcode"])
                snr_map = updates_by_arc.setdefault(arc_file, {}).setdefault(snr_name, {})
                if op == _CHOICE_OPCODE:
                    ci = int(unit.meta["choice_index"])
                    snr_map.setdefault(rec_idx, {})[ci] = (tr, unit.source)
                else:
                    snr_map[rec_idx] = (tr, unit.source)

        out_dir = workspace.patch_output_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        prog_cb = options.progress_cb if (options is not None and callable(options.progress_cb)) else None

        outputs: List[Path] = []
        updated_snrs = 0
        total_arcs = len(archives)

        for arc_idx, arc_info in enumerate(archives, start=1):
            arc_file = str(arc_info["arc_file"])
            profile = str(arc_info["profile"])
            src_arc = workspace.unpacked_dir / arc_file
            if not src_arc.is_file():
                raise FileNotFoundError(f"缺少原始封包备份：{src_arc}")
            orig_items = parse_daf_archive(src_arc.read_bytes())
            arc_updates = updates_by_arc.get(arc_file, {})

            new_items: List[Tuple[DafEntry, bytes]] = []
            for entry, snr_bytes in orig_items:
                if entry.name.lower().endswith(".snr") and snr_bytes[:4] == SNR_MAGIC:
                    rec_updates = arc_updates.get(entry.name, {})
                    raw = decode_snr_bytes(snr_bytes, profile)
                    rebuilt_raw = _rebuild_snr_bytecode(raw, rec_updates, speaker_map)
                    repacked_snr = encode_snr_bytes(rebuilt_raw, profile)
                    # Immediate self-verification: decode back and verify CRC + record structure
                    verify_raw = decode_snr_bytes(repacked_snr, profile)
                    _parse_snr_records(verify_raw)
                    new_items.append((entry, repacked_snr))
                    updated_snrs += 1
                else:
                    new_items.append((entry, snr_bytes))

            out_arc_bytes = build_daf_archive(new_items)
            out_arc_fp = out_dir / arc_file
            out_arc_fp.write_bytes(out_arc_bytes)
            outputs.append(out_arc_fp)
            if prog_cb is not None:
                try:
                    prog_cb(arc_idx, total_arcs, arc_file)
                except Exception:
                    pass

        # Patch Studio Mebius executables (tukikage.exe / tuki_fun.exe) to GB2312_CHARSET in 05_patch_output/
        game_dir = Path(manifest.game_dir) if manifest.game_dir else None
        if game_dir and game_dir.is_dir():
            for exe_fp in sorted(game_dir.glob("*.exe")):
                try:
                    orig_exe = exe_fp.read_bytes()
                    patched_exe, pstats = patch_miris_exe_gbk(orig_exe)
                    if pstats["createfont_patched"] > 0:
                        out_exe_fp = out_dir / exe_fp.name
                        out_exe_fp.write_bytes(patched_exe)
                        outputs.append(out_exe_fp)
                except Exception:
                    continue

        manifest.stats["last_injected_snrs"] = updated_snrs
        manifest.stats["last_output_files_count"] = len(outputs)
        manifest.stats["last_output_dir"] = str(out_dir)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
