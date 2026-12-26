"""
TyranoScript / TyranoBuilder (Electron app.asar or unpacked data/scenario/*.ks) bidirectional adapter.

Zero third-party dependencies (Python 3 stdlib only).
- Pure-Python Electron ASAR reader & streaming repacker
- Lossless TyranoScript (.ks) parser & span-based writer:
  * Skips [iscript]..[endscript], [html]..[endhtml], comments (;), labels (*), @commands
  * Tracks #speaker / # lines to attach speaker tags
  * Strips leading/trailing Tyrano tags ([p], [l], [r], etc.) during editing and restores
    them + exact original CRLF/LF line endings on inject (byte-for-byte lossless when unmodified)
  * Extracts [glink ... text="..."] choice labels
"""

from __future__ import annotations

import json
import re
import shutil
import struct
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

# TyranoScript regexes
SPEAKER_LINE_RE = re.compile(r"^#([^\r\n]*)$")
PURE_TAGS_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+$")
LEADING_TAGS_RE = re.compile(r"^((?:\s*\[[^\]]+\])+)")
TRAILING_TAGS_RE = re.compile(r"((?:\[[^\]]+\]\s*)+)$")
GLINK_TEXT_RE = re.compile(r'(\[glink\b[^\]]*\btext\s*=\s*")([^"]+)(")', re.IGNORECASE)
HAS_TEXT_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaffA-Za-z0-9]")


# ---------------------------------------------------------------------------
# Pure-Python Electron ASAR reader & streaming repacker
# ---------------------------------------------------------------------------

def is_asar_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            hdr = f.read(16)
        if len(hdr) < 16:
            return False
        a, b, c, jlen = struct.unpack("<IIII", hdr)
        return a == 4 and b > 4 and jlen > 0 and jlen <= b
    except OSError:
        return False


def read_asar_header(path: Path) -> Tuple[Dict[str, Any], int]:
    """Read ASAR JSON directory tree and return (tree_dict, payload_base_offset)."""
    with path.open("rb") as f:
        hdr = f.read(16)
        if len(hdr) < 16:
            raise ValueError(f"无效的 ASAR 头部：{path}")
        a, b, _c, jlen = struct.unpack("<IIII", hdr)
        if a != 4 or jlen <= 0 or jlen > b:
            raise ValueError(f"无效的 ASAR Pickle 长度：{path}")
        jraw = f.read(jlen)
    tree = json.loads(jraw.decode("utf-8"))
    payload_base = 8 + b
    return tree, payload_base


def list_asar_files(tree: Dict[str, Any]) -> List[Tuple[str, int, int, bool]]:
    """Return [(posix_path, offset, size, unpacked), ...] for all files in an ASAR tree."""
    out: List[Tuple[str, int, int, bool]] = []

    def _walk(node: Dict[str, Any], prefix: str) -> None:
        for name, meta in node.get("files", {}).items():
            full = f"{prefix}/{name}" if prefix else name
            if "files" in meta:
                _walk(meta, full)
            else:
                unpacked = bool(meta.get("unpacked", False))
                off = int(meta.get("offset", 0)) if not unpacked else 0
                sz = int(meta.get("size", 0))
                out.append((full, off, sz, unpacked))

    _walk(tree, "")
    return out


def extract_asar_files(
    asar_path: Path,
    dest_dir: Path,
    rel_paths: List[str],
) -> List[Path]:
    """Extract only the specified relative POSIX paths from an ASAR archive."""
    tree, payload_base = read_asar_header(asar_path)
    index = {p: (off, sz, unp) for p, off, sz, unp in list_asar_files(tree)}
    written: List[Path] = []

    with asar_path.open("rb") as f:
        for rel in rel_paths:
            if rel not in index:
                continue
            off, sz, unp = index[rel]
            if unp:
                continue
            f.seek(payload_base + off)
            data = f.read(sz)
            out_fp = dest_dir / Path(rel)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_bytes(data)
            written.append(out_fp)
    return written


def build_asar_from_files(files: Dict[str, bytes]) -> bytes:
    """Build a valid Electron ASAR binary buffer from {posix_path: bytes}."""
    tree: Dict[str, Any] = {"files": {}}
    payloads: List[bytes] = []
    cur_off = 0

    for posix_path in sorted(files.keys()):
        data = files[posix_path]
        parts = posix_path.split("/")
        node = tree
        for folder in parts[:-1]:
            node = node["files"].setdefault(folder, {"files": {}})
        node["files"][parts[-1]] = {
            "size": len(data),
            "offset": str(cur_off),
        }
        payloads.append(data)
        cur_off += len(data)

    jbytes = json.dumps(tree, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(jbytes) % 4)) % 4
    jbytes_padded = jbytes + (b"\x00" * pad)
    header_size = len(jbytes_padded) + 4
    pickle_size = header_size + 4
    hdr = struct.pack("<IIII", 4, pickle_size, header_size, len(jbytes))
    return hdr + jbytes_padded + b"".join(payloads)


def repack_asar_with_overrides(
    src_asar: Path,
    dst_asar: Path,
    overrides: Dict[str, bytes],
) -> Path:
    """
    Stream-repack src_asar into dst_asar replacing only files in `overrides`
    (never loads the entire multi-hundred-MB archive into memory).
    """
    tree, src_base = read_asar_header(src_asar)
    # Collect all packed files in deterministic order and update offsets/sizes in a cloned tree
    new_tree: Dict[str, Any] = {"files": {}}
    copy_plan: List[Tuple[Optional[Tuple[int, int]], Optional[bytes]]] = []
    cur_off = 0

    def _clone(src_node: Dict[str, Any], dst_node: Dict[str, Any], prefix: str) -> None:
        nonlocal cur_off
        for name, meta in src_node.get("files", {}).items():
            full = f"{prefix}/{name}" if prefix else name
            if "files" in meta:
                sub: Dict[str, Any] = {"files": {}}
                dst_node["files"][name] = sub
                _clone(meta, sub, full)
            else:
                if meta.get("unpacked"):
                    dst_node["files"][name] = dict(meta)
                    continue
                if full in overrides:
                    new_data = overrides[full]
                    dst_node["files"][name] = {"size": len(new_data), "offset": str(cur_off)}
                    copy_plan.append((None, new_data))
                    cur_off += len(new_data)
                else:
                    old_off = int(meta["offset"])
                    old_sz = int(meta["size"])
                    dst_node["files"][name] = {"size": old_sz, "offset": str(cur_off)}
                    copy_plan.append(((old_off, old_sz), None))
                    cur_off += old_sz

    _clone(tree, new_tree, "")
    jbytes = json.dumps(new_tree, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(jbytes) % 4)) % 4
    jbytes_padded = jbytes + (b"\x00" * pad)
    header_size = len(jbytes_padded) + 4
    pickle_size = header_size + 4
    hdr = struct.pack("<IIII", 4, pickle_size, header_size, len(jbytes))

    dst_asar.parent.mkdir(parents=True, exist_ok=True)
    chunk_size = 1024 * 1024
    with src_asar.open("rb") as fin, dst_asar.open("wb") as fout:
        fout.write(hdr)
        fout.write(jbytes_padded)
        for src_span, override_bytes in copy_plan:
            if override_bytes is not None:
                fout.write(override_bytes)
            else:
                assert src_span is not None
                off, remaining = src_span
                fin.seek(src_base + off)
                while remaining > 0:
                    buf = fin.read(min(chunk_size, remaining))
                    if not buf:
                        break
                    fout.write(buf)
                    remaining -= len(buf)
    return dst_asar


# ---------------------------------------------------------------------------
# Lossless TyranoScript (.ks) parser & writer
# ---------------------------------------------------------------------------

def _extract_ks_document(
    rel_ks_path: str,
    raw_text: str,
) -> Optional[DocumentIR]:
    lines = raw_text.splitlines(keepends=True)
    units: List[TextUnit] = []
    markers: List[MarkerEntry] = []

    in_script_block = False
    current_speaker: Optional[str] = None
    seq = 0

    for line_idx, full_line in enumerate(lines):
        if full_line.endswith("\r\n"):
            core_line = full_line[:-2]
            eol = "\r\n"
        elif full_line.endswith("\n"):
            core_line = full_line[:-1]
            eol = "\n"
        else:
            core_line = full_line
            eol = ""

        stripped = core_line.strip()
        lower = stripped.lower()

        # Track embedded JS / HTML blocks (never extract code as dialogue)
        if lower.startswith("[iscript") or lower.startswith("@iscript") or lower.startswith("[html"):
            in_script_block = True
            continue
        if lower.startswith("[endscript") or lower.startswith("@endscript") or lower.startswith("[endhtml"):
            in_script_block = False
            continue
        if in_script_block:
            continue

        if not stripped or stripped.startswith(";") or stripped.startswith("@"):
            continue

        if stripped.startswith("*"):
            continue

        # Speaker directive: #ymn or # (reset)
        m_spk = SPEAKER_LINE_RE.match(stripped)
        if m_spk:
            spk_val = m_spk.group(1).strip()
            current_speaker = spk_val if spk_val else None
            continue

        # Choice button: [glink ... text="..."]
        m_glink = GLINK_TEXT_RE.search(core_line)
        if m_glink:
            choice_text = m_glink.group(2)
            if HAS_TEXT_CHAR_RE.search(choice_text):
                seq += 1
                uid = f"{seq:04d}"
                units.append(
                    TextUnit(
                        uid=uid,
                        source=choice_text,
                        field_name="choice",
                        tokens=extract_critical_tokens(choice_text, profile="adv"),
                        meta={
                            "ks_rel_path": rel_ks_path,
                            "op": "span",
                            "line_index": line_idx,
                            "span_start": m_glink.start(2),
                            "span_end": m_glink.end(2),
                            "eol": eol,
                        },
                    )
                )
            continue

        # Pure TyranoScript tag lines
        if PURE_TAGS_RE.match(stripped):
            continue

        # Plain dialogue / narration line (possibly wrapped with leading/trailing [tags])
        lead_m = LEADING_TAGS_RE.match(core_line)
        lead_end = lead_m.end() if lead_m else 0
        rest = core_line[lead_end:]

        trail_m = TRAILING_TAGS_RE.search(rest)
        trail_start = trail_m.start() if trail_m else len(rest)

        body = rest[:trail_start]
        if not body.strip() or not HAS_TEXT_CHAR_RE.search(body):
            continue

        span_start = lead_end
        span_end = lead_end + trail_start

        seq += 1
        uid = f"{seq:04d}"
        units.append(
            TextUnit(
                uid=uid,
                source=body,
                speaker=current_speaker,
                tokens=extract_critical_tokens(body, profile="adv"),
                meta={
                    "ks_rel_path": rel_ks_path,
                    "op": "span",
                    "line_index": line_idx,
                    "span_start": span_start,
                    "span_end": span_end,
                    "eol": eol,
                },
            )
        )

    if not units:
        return None

    # Create clean relative output path under scripts/
    sub_rel = rel_ks_path
    if sub_rel.lower().startswith("data/scenario/"):
        sub_rel = sub_rel[len("data/scenario/") :]
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", sub_rel.removesuffix(".ks"))
    rel_txt = f"scripts/{sub_rel.removesuffix('.ks')}.txt"

    return DocumentIR(
        doc_id=f"ks_{safe_id}",
        doc_kind="script",
        rel_txt_path=rel_txt,
        source_file=rel_ks_path,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        markers=markers,
        meta={"ks_rel_path": rel_ks_path},
    )


def _apply_units_to_ks(raw_text: str, units_and_texts: List[Tuple[TextUnit, str]]) -> str:
    lines = raw_text.splitlines(keepends=True)
    # Group edits by line_index and apply from right to left (in case of multiple spans on 1 line)
    by_line: Dict[int, List[Tuple[int, int, str]]] = {}
    for unit, new_text in units_and_texts:
        m = unit.meta
        by_line.setdefault(int(m["line_index"]), []).append(
            (int(m["span_start"]), int(m["span_end"]), new_text)
        )

    for line_idx, spans in by_line.items():
        full_line = lines[line_idx]
        if full_line.endswith("\r\n"):
            core = full_line[:-2]
            eol = "\r\n"
        elif full_line.endswith("\n"):
            core = full_line[:-1]
            eol = "\n"
        else:
            core = full_line
            eol = ""

        spans.sort(key=lambda s: s[0], reverse=True)
        for start, end, replacement in spans:
            core = core[:start] + replacement + core[end:]
        lines[line_idx] = core + eol

    return "".join(lines)


class TyranoAsarAdapter(GameAdapter):
    """Pure-Python TyranoScript / TyranoBuilder (Electron app.asar or loose data/scenario) adapter."""

    name = "tyrano_asar"
    family = "adv"
    priority = 18

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None

        asar_path = game_dir / "resources" / "app.asar"
        if asar_path.is_file() and is_asar_file(asar_path):
            try:
                tree, _ = read_asar_header(asar_path)
                files = list_asar_files(tree)
            except (OSError, ValueError, json.JSONDecodeError):
                return None
            ks_files = [
                p
                for p, _, _, _ in files
                if p.lower().startswith("data/scenario/") and p.lower().endswith(".ks")
            ]
            has_tyrano = any("tyrano" in p.lower() for p, _, _, _ in files)
            if ks_files and has_tyrano:
                return DetectionResult(
                    adapter_name=self.name,
                    engine_family="adv",
                    engine_label="TyranoScript / TyranoBuilder (Electron app.asar)",
                    confidence=0.96,
                    encoding="utf-8",
                    details={
                        "asar_path": str(asar_path),
                        "scenario_ks_count": len(ks_files),
                    },
                )

        loose_scen = game_dir / "data" / "scenario"
        if loose_scen.is_dir() and any(loose_scen.rglob("*.ks")):
            ks_cnt = len(list(loose_scen.rglob("*.ks")))
            return DetectionResult(
                adapter_name=self.name,
                engine_family="adv",
                engine_label="TyranoScript / TyranoBuilder (unpacked)",
                confidence=0.92,
                encoding="utf-8",
                details={
                    "scenario_dir": str(loose_scen),
                    "scenario_ks_count": ks_cnt,
                },
            )

        return None

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        workspace.ensure_layout()
        asar_path = game_dir / "resources" / "app.asar"
        loose_scen = game_dir / "data" / "scenario"

        ks_rel_paths: List[str] = []
        source_mode = "loose"

        if loose_scen.is_dir() and any(loose_scen.rglob("*.ks")):
            source_mode = "loose"
            for fp in sorted(loose_scen.rglob("*.ks")):
                rel = fp.relative_to(game_dir).as_posix()
                dst = workspace.unpacked_dir / Path(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst)
                ks_rel_paths.append(rel)
        elif asar_path.is_file() and is_asar_file(asar_path):
            source_mode = "asar"
            tree, _ = read_asar_header(asar_path)
            ks_rel_paths = sorted(
                p
                for p, _, _, unp in list_asar_files(tree)
                if not unp and p.lower().startswith("data/scenario/") and p.lower().endswith(".ks")
            )
            extract_asar_files(asar_path, workspace.unpacked_dir, ks_rel_paths)
        else:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 TyranoScript 剧本（app.asar 或 data/scenario/*.ks）")

        docs: List[DocumentIR] = []
        for rel in ks_rel_paths:
            fp = workspace.unpacked_dir / Path(rel)
            if not fp.is_file():
                continue
            raw_text = fp.read_bytes().decode("utf-8", errors="replace")
            doc = _extract_ks_document(rel, raw_text)
            if doc is not None:
                docs.append(doc)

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
            engine_family="adv",
            adapter_name=self.name,
            engine_label=(
                "TyranoScript / TyranoBuilder (Electron app.asar)"
                if source_mode == "asar"
                else "TyranoScript / TyranoBuilder (unpacked)"
            ),
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={
                "source_mode": source_mode,
                "source_asar_path": str(asar_path) if source_mode == "asar" else None,
                "total_ks_scanned": len(ks_rel_paths),
            },
            stats={
                "total_documents": len(docs),
                "database_documents": 0,
                "script_documents": len(docs),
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
        docs = workspace.load_all_document_maps()

        outputs: List[Path] = []
        overrides: Dict[str, bytes] = {}
        updated_units = 0

        for doc in docs:
            if doc.doc_id not in translated_docs:
                raise RuntimeError(f"缺少已校验的译文数据：doc_id={doc.doc_id}")
            rel_ks = str(doc.meta["ks_rel_path"])
            src_fp = workspace.unpacked_dir / Path(rel_ks)
            raw_text = src_fp.read_bytes().decode("utf-8")

            uid_map = translated_docs[doc.doc_id]
            pairs = [(u, uid_map[u.uid]) for u in doc.units]
            new_text = _apply_units_to_ks(raw_text, pairs)
            updated_units += len(pairs)

            out_fp = workspace.patch_output_dir / Path(rel_ks)
            out_fp.parent.mkdir(parents=True, exist_ok=True)
            out_fp.write_bytes(new_text.encode("utf-8"))
            outputs.append(out_fp)
            overrides[rel_ks] = new_text.encode("utf-8")

        # Optionally stream-repack full app.asar if requested via opts.extra["repack_asar"]
        if opts.extra.get("repack_asar") and manifest.adapter_meta.get("source_asar_path"):
            src_asar = Path(str(manifest.adapter_meta["source_asar_path"]))
            if src_asar.is_file():
                out_asar = workspace.patch_output_dir / "app.asar"
                repack_asar_with_overrides(src_asar, out_asar, overrides)
                outputs.append(out_asar)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
