"""Workspace state machine and directory layout manager."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .models import DocumentIR, ProjectManifest, WorkspaceState

DIR_UNPACKED = "01_unpacked"
DIR_EXTRACTED = "02_extracted"
DIR_TO_TRANSLATE = "03_to_translate"
DIR_TRANSLATED = "04_translated"
DIR_PATCH_OUTPUT = "05_patch_output"
MANIFEST_FILENAME = "manifest.json"
MAPS_SUBDIR = "maps"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class GameWorkspace:
    """Manages a standardized antigravity-gameloc project workspace."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_FILENAME

    @property
    def unpacked_dir(self) -> Path:
        return self.root / DIR_UNPACKED

    @property
    def extracted_dir(self) -> Path:
        return self.root / DIR_EXTRACTED

    @property
    def maps_dir(self) -> Path:
        return self.extracted_dir / MAPS_SUBDIR

    @property
    def to_translate_dir(self) -> Path:
        return self.root / DIR_TO_TRANSLATE

    @property
    def translated_dir(self) -> Path:
        return self.root / DIR_TRANSLATED

    @property
    def patch_output_dir(self) -> Path:
        return self.root / DIR_PATCH_OUTPUT

    def ensure_layout(self) -> None:
        """Create standard 5-stage workspace directories."""
        for d in (
            self.root,
            self.unpacked_dir,
            self.extracted_dir,
            self.maps_dir,
            self.to_translate_dir / "database",
            self.to_translate_dir / "scripts",
            self.translated_dir / "database",
            self.translated_dir / "scripts",
            self.patch_output_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    def exists(self) -> bool:
        return self.manifest_path.is_file()

    def load_manifest(self) -> ProjectManifest:
        if not self.manifest_path.is_file():
            raise FileNotFoundError(f"工作区未初始化，缺少 {self.manifest_path}")
        raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        return ProjectManifest.from_dict(raw)

    def save_manifest(
        self,
        manifest: ProjectManifest,
        new_state: Optional[WorkspaceState] = None,
    ) -> ProjectManifest:
        self.ensure_layout()
        now = _now_iso()
        if not manifest.created_at:
            manifest.created_at = now
        manifest.updated_at = now
        if new_state is not None:
            manifest.state = new_state
        self.manifest_path.write_text(
            json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest

    def assert_adapter_locked(self, expected_adapter: str) -> ProjectManifest:
        """Enforce the 'who extracts, who injects' rule via manifest.json."""
        manifest = self.load_manifest()
        if manifest.adapter_name != expected_adapter:
            raise RuntimeError(
                f"后端锁定冲突：工作区由适配器 '{manifest.adapter_name}' 提取，"
                f"禁止使用 '{expected_adapter}' 回封。"
            )
        return manifest

    def map_path_for(self, doc_id: str) -> Path:
        safe = doc_id.replace("/", "__").replace("\\", "__")
        return self.maps_dir / f"{safe}.map.json"

    def save_document_map(self, doc: DocumentIR) -> Path:
        self.maps_dir.mkdir(parents=True, exist_ok=True)
        path = self.map_path_for(doc.doc_id)
        path.write_text(
            json.dumps(doc.to_map_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def load_document_map(self, doc_id: str) -> DocumentIR:
        path = self.map_path_for(doc_id)
        if not path.is_file():
            raise FileNotFoundError(f"缺少回封索引文件：{path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return DocumentIR.from_map_dict(raw)

    def load_all_document_maps(self) -> List[DocumentIR]:
        manifest = self.load_manifest()
        docs: List[DocumentIR] = []
        for entry in manifest.documents:
            docs.append(self.load_document_map(entry["doc_id"]))
        return docs

    def to_translate_path(self, doc: DocumentIR) -> Path:
        return self.to_translate_dir / Path(doc.rel_txt_path)

    def translated_path(self, doc: DocumentIR) -> Path:
        return self.translated_dir / Path(doc.rel_txt_path)
