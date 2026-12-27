"""
msg-tool CLI adapter (Kirikiri .scn/.ks, Artemis .ast, CatSystem2 .cst, Escude .bin, Softpal .src).

Bridges msg-tool's JSON export/import format with antigravity-gameloc's unified
[#0001]-anchored text + map.json + validator pipeline.
Requires bin/adv/msg-tool.exe (or msg-tool on PATH) to run external extraction/injection.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from adapters.base import GameAdapter
from core.bin_locator import locate_tool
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

# File extensions commonly handled by msg-tool
MSGTOOL_EXTS = {
    ".ast": "Artemis Engine",
    ".cst": "CatSystem2",
    ".scn": "Kirikiri / FreeMote",
    ".mjil": "Majiro",
    ".wsc": "WillPlus",
    ".mes": "Silky / AdvHD",
}


def _scan_msgtool_scripts(game_dir: Path) -> Tuple[List[Path], Optional[str]]:
    found: List[Path] = []
    engine_hint: Optional[str] = None
    for ext, label in MSGTOOL_EXTS.items():
        hits = sorted(game_dir.rglob(f"*{ext}"))
        if hits:
            found.extend(hits)
            if engine_hint is None:
                engine_hint = label
    return found, engine_hint


def _msgtool_json_to_doc(rel_json: str, orig_script_rel: str, entries: List[Dict[str, Any]]) -> Optional[DocumentIR]:
    units: List[TextUnit] = []
    seq = 0
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        msg = item.get("message")
        if not isinstance(msg, str) or not msg.strip():
            continue
        spk = item.get("name")
        spk_str = spk.strip() if isinstance(spk, str) and spk.strip() else None
        seq += 1
        units.append(
            TextUnit(
                uid=f"{seq:04d}",
                source=msg,
                speaker=spk_str,
                tokens=extract_critical_tokens(msg, profile="adv"),
                meta={
                    "json_rel": rel_json,
                    "script_rel": orig_script_rel,
                    "entry_index": idx,
                },
            )
        )

    if not units:
        return None

    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", orig_script_rel)
    return DocumentIR(
        doc_id=f"msgtool_{safe_id}",
        doc_kind="script",
        rel_txt_path=f"scripts/{safe_id}.txt",
        source_file=orig_script_rel,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        meta={"json_rel": rel_json, "script_rel": orig_script_rel},
    )


class MsgToolAdapter(GameAdapter):
    """External CLI adapter backed by bin/adv/msg-tool.exe."""

    name = "msgtool"
    family = "adv"
    priority = 50

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        scripts, engine_hint = _scan_msgtool_scripts(game_dir)
        if not scripts:
            return None
        tool_path = locate_tool("msg-tool")
        status_note = "已就绪" if tool_path else "需放置 bin/adv/msg-tool.exe"
        return DetectionResult(
            adapter_name=self.name,
            engine_family="adv",
            engine_label=f"msg-tool ({engine_hint}, {status_note})",
            confidence=0.82 if tool_path else 0.70,
            encoding="utf-8",
            details={
                "engine_hint": engine_hint,
                "script_count": len(scripts),
                "tool_path": str(tool_path) if tool_path else None,
            },
        )

    def _require_binary(self) -> Path:
        tool_path = locate_tool("msg-tool")
        if tool_path is None:
            raise FileNotFoundError(
                "未找到外置工具 msg-tool.exe。请从 https://github.com/lifegpc/msg-tool/releases "
                "下载后放置到插件目录 bin/adv/msg-tool.exe。"
            )
        return tool_path

    def extract(
        self,
        game_dir: Path,
        workspace: GameWorkspace,
        options: Optional[ExtractOptions] = None,
    ) -> List[DocumentIR]:
        tool_bin = self._require_binary()
        workspace.ensure_layout()
        scripts, engine_hint = _scan_msgtool_scripts(game_dir)
        if not scripts:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 msg-tool 支持的剧本文件")

        raw_json_dir = workspace.extracted_dir / "msgtool_json"
        raw_json_dir.mkdir(parents=True, exist_ok=True)
        docs: List[DocumentIR] = []

        for src_fp in scripts:
            rel_script = src_fp.relative_to(game_dir).as_posix()
            backup_fp = workspace.unpacked_dir / Path(rel_script)
            backup_fp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fp, backup_fp)

            rel_json = f"{rel_script}.json"
            out_json = raw_json_dir / Path(rel_json)
            out_json.parent.mkdir(parents=True, exist_ok=True)

            proc = subprocess.run(
                [str(tool_bin), "export", str(backup_fp), str(out_json)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0 or not out_json.is_file():
                continue

            entries = json.loads(out_json.read_text(encoding="utf-8-sig"))
            if isinstance(entries, list):
                doc = _msgtool_json_to_doc(rel_json, rel_script, entries)
                if doc:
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
            engine_label=f"msg-tool ({engine_hint})",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={"engine_hint": engine_hint},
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
        tool_bin = self._require_binary()
        manifest = workspace.assert_adapter_locked(self.name)
        docs = workspace.load_all_document_maps()

        raw_json_dir = workspace.extracted_dir / "msgtool_json"
        patched_json_dir = workspace.extracted_dir / "msgtool_json_patched"
        patched_json_dir.mkdir(parents=True, exist_ok=True)

        outputs: List[Path] = []
        updated_units = 0

        for doc in docs:
            rel_json = str(doc.meta["json_rel"])
            rel_script = str(doc.meta["script_rel"])
            orig_json_fp = raw_json_dir / Path(rel_json)
            orig_script_fp = workspace.unpacked_dir / Path(rel_script)

            entries = json.loads(orig_json_fp.read_text(encoding="utf-8-sig"))
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                idx = int(unit.meta["entry_index"])
                entries[idx]["message"] = uid_map[unit.uid]
                updated_units += 1

            new_json_fp = patched_json_dir / Path(rel_json)
            new_json_fp.parent.mkdir(parents=True, exist_ok=True)
            new_json_fp.write_text(
                json.dumps(entries, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            out_script_fp = workspace.patch_output_dir / Path(rel_script)
            out_script_fp.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [str(tool_bin), "import", str(orig_script_fp), str(new_json_fp), str(out_script_fp)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                raise RuntimeError(f"msg-tool 回封失败（{rel_script}）：{proc.stderr or proc.stdout}")
            outputs.append(out_script_fp)

        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
