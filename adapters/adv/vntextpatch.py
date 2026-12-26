"""
VNTextPatch CLI adapter (RealLive SEEN.TXT, Siglus Scene.pck, AdvHD .ws2 fallback).

Bridges VNTextPatch's extractlocal / insertlocal JSON workflow with antigravity-gameloc's
unified [#0001]-anchored text + map.json + validator pipeline.
Requires bin/adv/VNTextPatch.exe (or VNTextPatch on PATH).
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


def _detect_vntextpatch_signature(game_dir: Path) -> Optional[Tuple[str, Path]]:
    # Classic VNTextPatch targets
    if (game_dir / "SEEN.TXT").is_file():
        return "RealLive", game_dir / "SEEN.TXT"
    if (game_dir / "Scene.pck").is_file():
        return "SiglusEngine", game_dir / "Scene.pck"
    ws2_hits = list(game_dir.rglob("*.ws2"))
    if ws2_hits:
        return "AdvHD (.ws2)", ws2_hits[0].parent
    return None


def _vntp_json_to_doc(rel_json: str, entries: List[Dict[str, Any]]) -> Optional[DocumentIR]:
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
                meta={"json_rel": rel_json, "entry_index": idx},
            )
        )
    if not units:
        return None

    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", rel_json.removesuffix(".json"))
    return DocumentIR(
        doc_id=f"vntp_{safe_id}",
        doc_kind="script",
        rel_txt_path=f"scripts/{safe_id}.txt",
        source_file=rel_json,
        token_profile="adv",
        encoding="utf-8",
        units=units,
        meta={"json_rel": rel_json},
    )


class VNTextPatchAdapter(GameAdapter):
    """External fallback CLI adapter backed by bin/adv/VNTextPatch.exe."""

    name = "vntextpatch"
    family = "adv"
    priority = 80

    def detect(self, game_dir: Path) -> Optional[DetectionResult]:
        if not game_dir.is_dir():
            return None
        sig = _detect_vntextpatch_signature(game_dir)
        if sig is None:
            return None
        engine_hint, target = sig
        tool_path = locate_tool("VNTextPatch")
        status_note = "已就绪" if tool_path else "需放置 bin/adv/VNTextPatch.exe"
        return DetectionResult(
            adapter_name=self.name,
            engine_family="adv",
            engine_label=f"VNTextPatch ({engine_hint}, {status_note})",
            confidence=0.80 if tool_path else 0.68,
            encoding="utf-8",
            details={
                "engine_hint": engine_hint,
                "target": str(target),
                "tool_path": str(tool_path) if tool_path else None,
            },
        )

    def _require_binary(self) -> Path:
        tool_path = locate_tool("VNTextPatch")
        if tool_path is None:
            raise FileNotFoundError(
                "未找到外置工具 VNTextPatch.exe。请从 https://github.com/arcusmaximus/VNTranslationTools/releases "
                "下载后放置到插件目录 bin/adv/VNTextPatch.exe。"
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
        sig = _detect_vntextpatch_signature(game_dir)
        if sig is None:
            raise FileNotFoundError(f"在 {game_dir} 中未找到 VNTextPatch 支持的脚本目标")
        engine_hint, target = sig

        # Copy target into 01_unpacked/
        unpacked_target = workspace.unpacked_dir / target.name
        if target.is_dir():
            shutil.copytree(target, unpacked_target, dirs_exist_ok=True)
        else:
            shutil.copy2(target, unpacked_target)

        raw_json_dir = workspace.extracted_dir / "vntp_json"
        raw_json_dir.mkdir(parents=True, exist_ok=True)

        proc = subprocess.run(
            [str(tool_bin), "extractlocal", str(unpacked_target), str(raw_json_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"VNTextPatch 提取失败：{proc.stderr or proc.stdout}")

        docs: List[DocumentIR] = []
        for jfp in sorted(raw_json_dir.rglob("*.json")):
            rel_json = jfp.relative_to(raw_json_dir).as_posix()
            entries = json.loads(jfp.read_text(encoding="utf-8-sig"))
            if isinstance(entries, list):
                doc = _vntp_json_to_doc(rel_json, entries)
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
            engine_label=f"VNTextPatch ({engine_hint})",
            encoding="utf-8",
            state="extracted",
            documents=manifest_docs,
            adapter_meta={"engine_hint": engine_hint, "target_name": target.name},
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

        target_name = str(manifest.adapter_meta["target_name"])
        unpacked_target = workspace.unpacked_dir / target_name
        raw_json_dir = workspace.extracted_dir / "vntp_json"
        patched_json_dir = workspace.extracted_dir / "vntp_json_patched"
        patched_json_dir.mkdir(parents=True, exist_ok=True)

        updated_units = 0
        for doc in docs:
            rel_json = str(doc.meta["json_rel"])
            entries = json.loads((raw_json_dir / Path(rel_json)).read_text(encoding="utf-8-sig"))
            uid_map = translated_docs[doc.doc_id]
            for unit in doc.units:
                idx = int(unit.meta["entry_index"])
                entries[idx]["message"] = uid_map[unit.uid]
                updated_units += 1
            out_jfp = patched_json_dir / Path(rel_json)
            out_jfp.parent.mkdir(parents=True, exist_ok=True)
            out_jfp.write_text(
                json.dumps(entries, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        out_target = workspace.patch_output_dir / target_name
        out_target.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [str(tool_bin), "insertlocal", str(unpacked_target), str(patched_json_dir), str(out_target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"VNTextPatch 回封失败：{proc.stderr or proc.stdout}")

        outputs = sorted(out_target.rglob("*")) if out_target.is_dir() else [out_target]
        outputs = [p for p in outputs if p.is_file()]
        manifest.stats["last_injected_units"] = updated_units
        manifest.stats["last_output_files_count"] = len(outputs)
        workspace.save_manifest(manifest, new_state="injected")
        return outputs
