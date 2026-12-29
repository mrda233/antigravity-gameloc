"""Pure-Python native adapter for TEATIME 3D ADV/Action engine (LoveDeath 555 / らぶデス５５５！).

Supports:
- Loose Shift-JIS script files under ``text/`` (``[TextStart]..[TextEnd]`` & ``[Choices]``)
- Deduplicated speaker name database (``db_names``, ``field_name="speaker_name"``)
- Lossless line-range writeback with GBK (CP936) re-encoding (including fullwidth punctuation safety)
- Native ``LoveDeath555.exe`` GBK + 4GB LAA binary patch (no Locale Emulator required):
  * ``CreateFontA`` & ``D3DXCreateFontIndirectA`` ``SHIFTJIS_CHARSET (0x80)`` -> ``GB2312_CHARSET (0x86)``
  * Shift-JIS lead-byte range checks (``0x81..0x9F`` -> ``0x81..0xFE``)
  * Japanese font names (``ＭＳ ゴシック`` / ``ＭＳ Ｐゴシック`` -> ``SimHei``)
  * 4GB Large Address Aware (``IMAGE_FILE_LARGE_ADDRESS_AWARE``) + PE checksum recalculation
"""

from __future__ import annotations

import re
import shutil
import struct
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

_SPEAKER_RE = re.compile(r"^【([^】]+)】$")
_TEXT_START_RE = re.compile(r"^\[\s*TextStart\s*\]$")
_TEXT_END_RE = re.compile(r"^\[\s*TextEnd\s*\]$")
_CHOICES_RE = re.compile(r"^\[\s*Choices\s*\]$")

_GBK_SAFE_MAP = str.maketrans(
    {
        "\u30fb": "\u00b7",  # ・ -> ·
        "\u301c": "\uff5e",  # 〜 -> ～
        "\u2015": "\u2014",  # ― -> —
        "\u2212": "\uff0d",  # − -> －
        "\u2661": "\u2665",  # ♡ -> ♥
        "\u266a": "\u266a",  # ♪ (in GBK)
        "\u2025": "\u2026",  # ‥ -> …
        "\uff65": "\u00b7",  # ･ -> ·
        "\u00a0": " ",       # NBSP -> space
    }
)


def encode_gbk_safe(text: str) -> bytes:
    """Encode Unicode text to GBK (CP936), normalizing rare CP932-only symbols safely."""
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


def parse_teatime_script(text: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Parse a TEATIME ``text/*.txt`` script into raw lines and structured text/choice items."""
    lines = text.splitlines()
    items: List[Dict[str, Any]] = []
    i = 0
    n_lines = len(lines)

    while i < n_lines:
        stripped = lines[i].strip()
        if _TEXT_START_RE.match(stripped):
            j = i + 1
            while j < n_lines and not _TEXT_END_RE.match(lines[j].strip()):
                j += 1
            block = lines[i + 1 : j]
            if block:
                first_stripped = block[0].strip()
                m_spk = _SPEAKER_RE.match(first_stripped)
                if m_spk and len(block) >= 2:
                    spk = m_spk.group(1)
                    body_lines = block[1:]
                    body_text = "\n".join(body_lines)
                    if body_text.strip():
                        items.append(
                            {
                                "kind": "dialogue",
                                "speaker": spk,
                                "speaker_line": i + 1,
                                "body_start": i + 2,
                                "body_end": j,
                                "text": body_text,
                            }
                        )
                elif first_stripped == "" and len(block) >= 2:
                    body_lines = block[1:]
                    body_text = "\n".join(body_lines)
                    if body_text.strip():
                        items.append(
                            {
                                "kind": "narration",
                                "speaker": "",
                                "speaker_line": -1,
                                "body_start": i + 2,
                                "body_end": j,
                                "text": body_text,
                            }
                        )
                else:
                    body_text = "\n".join(block)
                    if body_text.strip():
                        items.append(
                            {
                                "kind": "text",
                                "speaker": "",
                                "speaker_line": -1,
                                "body_start": i + 1,
                                "body_end": j,
                                "text": body_text,
                            }
                        )
            i = j + 1
            continue

        if _CHOICES_RE.match(stripped):
            if i + 1 < n_lines and lines[i + 1].strip().isdigit():
                cnt = int(lines[i + 1].strip())
                for k in range(cnt):
                    idx = i + 2 + k
                    if idx < n_lines:
                        raw_ch = lines[idx]
                        if raw_ch.strip():
                            items.append(
                                {
                                    "kind": "choice",
                                    "speaker": "",
                                    "speaker_line": -1,
                                    "body_start": idx,
                                    "body_end": idx + 1,
                                    "text": raw_ch,
                                }
                            )
                i = i + 2 + 2 * cnt
                continue

        i += 1

    return lines, items


def apply_teatime_script_edits(
    orig_text: str,
    *,
    speaker_edits: Dict[int, str],
    slice_edits: List[Tuple[int, int, List[str]]],
) -> str:
    """Apply speaker-line updates and body/choice slice edits cleanly while preserving newlines."""
    newline = "\r\n" if "\r\n" in orig_text else "\n"
    trailing_nl = orig_text.endswith("\r\n") or orig_text.endswith("\n")
    lines = orig_text.splitlines()

    for line_idx, new_speaker in speaker_edits.items():
        if 0 <= line_idx < len(lines):
            lines[line_idx] = f"【{new_speaker}】"

    for start_idx, end_idx, repl_lines in sorted(slice_edits, key=lambda x: x[0], reverse=True):
        if 0 <= start_idx <= end_idx <= len(lines):
            lines[start_idx:end_idx] = repl_lines

    out = newline.join(lines)
    if trailing_nl:
        out += newline
    return out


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


def patch_teatime_exe_gbk(
    exe_bytes: bytes,
    *,
    font_name: str = "SimHei",
) -> Tuple[bytes, Dict[str, int]]:
    """Patch TEATIME LoveDeath555.exe for native GBK (no Locale Emulator) + 4GB LAA."""
    buf = bytearray(exe_bytes)
    stats: Dict[str, int] = {
        "create_font_charset": 0,
        "d3dx_font_charset": 0,
        "sjis_lead_patched": 0,
        "fonts_patched": 0,
        "laa_patched": 0,
    }

    # 1. CreateFontA: push 0x07; push 0x80 (SHIFTJIS_CHARSET -> 0x86 GB2312_CHARSET)
    pat_cf = re.compile(rb"\x6a\x07\x68(\x80)\x00\x00\x00(?:\x6a\x00){7}.{1,8}\xff\x15", re.S)
    for m in pat_cf.finditer(buf):
        buf[m.start(1)] = 0x86
        stats["create_font_charset"] += 1

    # 2. D3DXCreateFontIndirectA: FW_NORMAL (400) followed by mov byte ptr [esp+0x20], 0x80 -> 0x86
    pat_d3dx = re.compile(rb"\xc7\x44\x24\x14\x90\x01\x00\x00.{0,16}\xc6\x44\x24\x20(\x80)", re.S)
    for m in pat_d3dx.finditer(buf):
        buf[m.start(1)] = 0x86
        stats["d3dx_font_charset"] += 1

    # 3. Shift-JIS lead-byte checks: cmp al,0x81; jb +4; cmp al,0x9F; jbe +6; add al,0x20; cmp al,0x1C; ja +7
    pat_sjis = re.compile(rb"\x3c\x81\x72\x04\x3c(\x9f)\x76\x06\x04\x20\x3c\x1c\x77\x07", re.S)
    for m in pat_sjis.finditer(buf):
        buf[m.start(1)] = 0xFE
        stats["sjis_lead_patched"] += 1

    # 4. Japanese font names in .rdata -> ASCII/GBK Chinese font (null-padded to original length)
    repl_font_bytes = encode_gbk_safe(font_name)
    for jp_font in ("ＭＳ Ｐゴシック", "ＭＳ ゴシック", "ＭＳ Ｐ明朝", "ＭＳ 明朝"):
        needle = jp_font.encode("cp932") + b"\x00"
        if len(repl_font_bytes) + 1 > len(needle):
            continue
        replacement = repl_font_bytes + b"\x00" * (len(needle) - len(repl_font_bytes))
        pos = 0
        while True:
            idx = buf.find(needle, pos)
            if idx < 0:
                break
            buf[idx : idx + len(needle)] = replacement
            stats["fonts_patched"] += 1
            pos = idx + len(needle)

    # 5. Enable 4GB Large Address Aware (IMAGE_FILE_LARGE_ADDRESS_AWARE = 0x0020)
    if len(buf) >= 0x40 and buf[:2] == b"MZ":
        pe_off = struct.unpack_from("<I", buf, 0x3C)[0]
        if pe_off + 24 <= len(buf) and buf[pe_off : pe_off + 4] == b"PE\x00\x00":
            chars_off = pe_off + 22
            chars = struct.unpack_from("<H", buf, chars_off)[0]
            if not (chars & 0x0020):
                struct.pack_into("<H", buf, chars_off, chars | 0x0020)
                stats["laa_patched"] = 1
            _recompute_pe_checksum(buf)

    return bytes(buf), stats


def _teatime_group_key(rel_under_text: str) -> str:
    """Group 373 text/*.txt scripts into ~12 balanced route/chapter documents."""
    norm = rel_under_text.replace("\\", "/")
    low = norm.lower()
    if low.startswith("area/") or "/" not in norm:
        return "area_misc"
    if low.startswith("memory/"):
        return "memory"
    stem = Path(norm).stem.lower()
    if re.match(r"^\d{2}", stem) or stem.startswith("kyoutu") or stem.startswith("eve"):
        return "event_main"
    if stem.startswith("sen_"):
        m = re.match(r"^sen_(\d+)", stem)
        if m:
            num = int(m.group(1))
            if num <= 20:
                return "event_sen_01"
            if num <= 40:
                return "event_sen_02"
            return "event_sen_03"
        return "event_sen_03"
    if stem.startswith("mizuno") or (stem.startswith("a") and not stem.startswith("ab")):
        return "event_mizuno"
    if stem.startswith("sakura") or stem.startswith("b"):
        return "event_sakura"
    if stem.startswith("tubame"):
        return "event_tubame"
    if stem.startswith("touka"):
        return "event_touka"
    if stem.startswith("ichigo"):
        return "event_ichigo"
    return "event_misc"


def _find_teatime_exe(game_dir: Path) -> Optional[Path]:
    """Locate primary TEATIME LoveDeath executable in game_dir."""
    for p in sorted(game_dir.glob("*.exe")):
        if "lovedeath" in p.name.lower():
            return p
    return None


class TeatimeLoveDeathAdapter(GameAdapter):
    """Pure-Python adapter for TEATIME LoveDeath 555 (text/*.txt + LoveDeath555.exe)."""

    name = "teatime_lovedeath"
    family = "adv"
    priority = 22

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        game_dir = Path(game_dir)
        text_dir = game_dir / "text"
        if not text_dir.is_dir():
            return None

        txt_files = sorted(text_dir.rglob("*.txt"))
        if not txt_files:
            return None

        # Lightweight probe: sample up to 12 files for [TextStart] / [ScenarioOutFlag]
        marker_hits = 0
        for fp in txt_files[:12]:
            try:
                head = fp.read_bytes()[:2048]
            except OSError:
                continue
            if b"[TextStart]" in head or b"[ScenarioOutFlag]" in head or b"[ScenarioEnd]" in head:
                marker_hits += 1

        if marker_hits == 0:
            return None

        exe_fp = _find_teatime_exe(game_dir)
        has_odf = (game_dir / "odf").is_dir()
        confidence = 0.95 if (exe_fp is not None or has_odf) else 0.85
        label = f"TEATIME 3D ADV ({exe_fp.name if exe_fp else 'text/'}, {len(txt_files)} .txt)"
        return DetectionResult(
            adapter_name=self.name,
            engine_family=self.family,
            engine_label=label,
            confidence=confidence,
            encoding="gbk",
            details={
                "text_files": len(txt_files),
                "marker_hits": marker_hits,
                "exe_name": exe_fp.name if exe_fp else "",
                "has_odf": has_odf,
            },
        )

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        game_dir = Path(game_dir)
        workspace.ensure_layout()

        text_dir = game_dir / "text"
        if not text_dir.is_dir():
            raise RuntimeError(f"未找到 text/ 剧本目录：{text_dir}")

        txt_files = sorted(text_dir.rglob("*.txt"))
        if not txt_files:
            raise RuntimeError(f"text/ 目录下未找到任何 .txt 剧本文件：{text_dir}")

        # Backup clean EXE into 01_unpacked/ (prefer .orig.bak if user already backed it up)
        exe_fp = _find_teatime_exe(game_dir)
        exe_name = ""
        if exe_fp is not None:
            exe_name = exe_fp.name
            orig_bak = game_dir / f"{exe_name}.orig.bak"
            src_exe = orig_bak if orig_bak.is_file() else exe_fp
            dst_exe = workspace.unpacked_dir / exe_name
            dst_exe.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_exe, dst_exe)

        unique_speakers: Dict[str, int] = {}
        grouped_units: Dict[str, Dict[str, Any]] = {}

        for fp in txt_files:
            rel_under_text = fp.relative_to(text_dir).as_posix()
            rel_posix = f"text/{rel_under_text}"
            raw_bytes = fp.read_bytes()

            # Preserve clean original script in 01_unpacked/
            unpacked_fp = workspace.unpacked_dir / Path(rel_posix)
            unpacked_fp.parent.mkdir(parents=True, exist_ok=True)
            unpacked_fp.write_bytes(raw_bytes)

            orig_text = raw_bytes.decode("cp932", errors="replace")
            _, items = parse_teatime_script(orig_text)
            if not items:
                continue

            gkey = _teatime_group_key(rel_under_text)
            bucket = grouped_units.setdefault(gkey, {"units": [], "markers": []})
            first_uid = f"{len(bucket['units']) + 1:04d}"
            bucket["markers"].append(MarkerEntry(before_uid=first_uid, text=f"---------- 【{rel_under_text}】 ----------"))

            for item in items:
                spk = str(item.get("speaker") or "")
                if spk:
                    unique_speakers[spk] = unique_speakers.get(spk, 0) + 1

                uid = f"{len(bucket['units']) + 1:04d}"
                src_text = str(item["text"])
                tokens = extract_critical_tokens(src_text, profile="adv")
                bucket["units"].append(
                    TextUnit(
                        uid=uid,
                        source=src_text,
                        speaker=spk,
                        field_name=str(item["kind"]),
                        tokens=tokens,
                        meta={
                            "rel_posix": rel_posix,
                            "kind": str(item["kind"]),
                            "speaker_line": int(item["speaker_line"]),
                            "orig_speaker": spk,
                            "body_start": int(item["body_start"]),
                            "body_end": int(item["body_end"]),
                        },
                    )
                )

        docs: List[DocumentIR] = []

        # 1. Deduplicated speaker names database
        if unique_speakers:
            name_units: List[TextUnit] = []
            for idx, (spk, cnt) in enumerate(unique_speakers.items(), start=1):
                name_units.append(
                    TextUnit(
                        uid=f"{idx:04d}",
                        source=spk,
                        field_name="speaker_name",
                        context=f"occurs={cnt}",
                        tokens=[],
                        meta={"op": "speaker_name", "orig_speaker": spk},
                    )
                )
            docs.append(
                DocumentIR(
                    doc_id="db_names",
                    doc_kind="database",
                    rel_txt_path="database/names.txt",
                    source_file="text/",
                    token_profile="adv",
                    encoding="gbk",
                    units=name_units,
                    meta={"kind": "speaker_names"},
                )
            )

        # 2. Route/chapter grouped script documents
        for gkey in sorted(grouped_units.keys()):
            bucket = grouped_units[gkey]
            if not bucket["units"]:
                continue
            docs.append(
                DocumentIR(
                    doc_id=f"script_{gkey}",
                    doc_kind="script",
                    rel_txt_path=f"scripts/{gkey}.txt",
                    source_file="text/",
                    token_profile="adv",
                    encoding="gbk",
                    units=bucket["units"],
                    markers=bucket["markers"],
                    meta={"group": gkey},
                )
            )

        manifest_docs: List[Dict[str, Any]] = []
        total_units = 0
        for doc in docs:
            workspace.save_document_map(doc)
            txt_path = workspace.to_translate_dir / Path(doc.rel_txt_path)
            txt_path.parent.mkdir(parents=True, exist_ok=True)
            txt_path.write_text(format_anchored_text(doc), encoding="utf-8")
            total_units += len(doc.units)
            manifest_docs.append(
                {
                    "doc_id": doc.doc_id,
                    "doc_kind": doc.doc_kind,
                    "rel_txt_path": doc.rel_txt_path,
                    "source_file": doc.source_file,
                    "unit_count": len(doc.units),
                }
            )

        manifest = ProjectManifest(
            project_name=game_dir.resolve().name,
            game_dir=str(game_dir.resolve()),
            adapter_name=self.name,
            engine_label=f"TEATIME 3D ADV ({exe_name or 'text/'}, {len(txt_files)} .txt)",
            encoding="gbk",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "exe_name": exe_name,
                "text_file_count": len(txt_files),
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
        extra = options.extra if (options and options.extra) else {}
        partial = bool(extra.get("partial", False))
        allow_empty = bool(extra.get("allow_empty", False))

        docs = workspace.load_all_document_maps()
        speaker_map: Dict[str, str] = {}
        speaker_edits_by_file: Dict[str, Dict[int, str]] = {}
        slice_edits_by_file: Dict[str, List[Tuple[int, int, List[str]]]] = {}
        touched_files: set[str] = set()

        # Pass 1: collect speaker name translations
        for doc in docs:
            if doc.doc_id != "db_names":
                continue
            if doc.doc_id not in translated_docs:
                if partial or allow_empty:
                    continue
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs[doc.doc_id]
            for u in doc.units:
                if u.uid not in uid_map:
                    if partial or allow_empty:
                        continue
                    raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                tr = uid_map[u.uid].strip()
                if tr:
                    orig_spk = str(u.meta.get("orig_speaker") or u.source)
                    speaker_map[orig_spk] = tr

        # Pass 2: collect script edits
        for doc in docs:
            if doc.doc_kind == "database":
                continue
            has_doc = doc.doc_id in translated_docs
            if not has_doc and not (partial or allow_empty):
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            uid_map = translated_docs.get(doc.doc_id, {})

            for u in doc.units:
                rel_posix = str(u.meta.get("rel_posix") or "")
                if not rel_posix:
                    continue

                if not partial:
                    touched_files.add(rel_posix)

                spk_line = int(u.meta.get("speaker_line", -1))
                orig_spk = str(u.meta.get("orig_speaker") or "")
                if spk_line >= 0 and orig_spk and orig_spk in speaker_map:
                    speaker_edits_by_file.setdefault(rel_posix, {})[spk_line] = speaker_map[orig_spk]
                    if has_doc or speaker_map[orig_spk] != orig_spk:
                        touched_files.add(rel_posix)

                if u.uid not in uid_map:
                    if has_doc and not (partial or allow_empty):
                        raise RuntimeError(f"缺少锚点译文：{doc.doc_id} [#{u.uid}]")
                    continue

                tr_str = uid_map[u.uid]
                b_start = int(u.meta.get("body_start", -1))
                b_end = int(u.meta.get("body_end", -1))
                if b_start < 0 or b_end < b_start:
                    continue

                # GBK iron rule: never skip CJK even when tr == source (CP932 bytes != GBK bytes)
                if has_doc:
                    touched_files.add(rel_posix)
                if tr_str != u.source or has_doc:
                    repl_lines = tr_str.splitlines() if tr_str else [""]
                    slice_edits_by_file.setdefault(rel_posix, []).append((b_start, b_end, repl_lines))

        if not touched_files and not allow_empty:
            raise RuntimeError("没有检测到任何已翻译文本或人名译文；请先翻译至少一个文件后再回封。")

        workspace.patch_output_dir.mkdir(parents=True, exist_ok=True)
        outputs: List[Path] = []

        # Pass 3: write GBK-encoded loose scripts to 05_patch_output/text/...
        for rel_posix in sorted(touched_files):
            src_fp = workspace.unpacked_dir / Path(rel_posix)
            if not src_fp.is_file():
                continue
            orig_text = src_fp.read_bytes().decode("cp932", errors="replace")
            patched_text = apply_teatime_script_edits(
                orig_text,
                speaker_edits=speaker_edits_by_file.get(rel_posix, {}),
                slice_edits=slice_edits_by_file.get(rel_posix, []),
            )
            encoded = encode_gbk_safe(patched_text)
            # Self-verify roundtrip decode
            encoded.decode("gbk")
            out_fp = workspace.patch_output_dir / Path(rel_posix)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_bytes(encoded)
            outputs.append(out_fp)

        # Pass 4: patch EXE (GBK charset + SJIS lead-byte + font names + 4GB LAA)
        exe_name = str(manifest.adapter_meta.get("exe_name") or "").strip()
        if exe_name:
            src_exe = workspace.unpacked_dir / exe_name
            if src_exe.is_file():
                patched_exe, exe_stats = patch_teatime_exe_gbk(src_exe.read_bytes())
                out_exe = workspace.patch_output_dir / exe_name
                out_exe.write_bytes(patched_exe)
                outputs.append(out_exe)
                manifest.adapter_meta["exe_patch_stats"] = exe_stats
                workspace.save_manifest(manifest)

        return outputs
