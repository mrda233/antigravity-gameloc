"""Workspace state machine and directory layout manager."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import DocumentIR, ProjectManifest, WorkspaceState

DIR_UNPACKED = "01_unpacked"
DIR_EXTRACTED = "02_extracted"
DIR_TO_TRANSLATE = "03_to_translate"
DIR_TRANSLATED = "04_translated"
DIR_PATCH_OUTPUT = "05_patch_output"
DIR_GAME_BACKUP = "06_game_backup"
MANIFEST_FILENAME = "manifest.json"
MAPS_SUBDIR = "maps"

CLEAN_MODES = ("none", "extract_only", "full_reset")
FLYWHEEL_CHECKPOINT_FILENAME = "flywheel_checkpoint.json"
DB_CORE_CACHE_FILENAME = "db_core_translated.json"
LEAD_GUIDE_RAW_FILENAME = "lead_guide_raw.md"
PIPELINE_STATE_FILENAME = "pipeline_state.json"
PILOT_EXEMPLAR_FILENAME = "pilot_exemplar.json"
PROOFREAD_REPORT_FILENAME = "proofread_report.json"

_EXTRACT_ONLY_PRESERVE_IN_02 = frozenset({
    FLYWHEEL_CHECKPOINT_FILENAME,
    DB_CORE_CACHE_FILENAME,
    LEAD_GUIDE_RAW_FILENAME,
})
_ROOT_PIPELINE_CACHE_FILES = (
    PIPELINE_STATE_FILENAME,
    PILOT_EXEMPLAR_FILENAME,
    PROOFREAD_REPORT_FILENAME,
)


def _count_files(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(1 for p in directory.rglob("*") if p.is_file())


def _clear_dir_contents(directory: Path, *, preserve_names: Set[str] | frozenset[str] = frozenset()) -> int:
    """Remove files and subdirectories inside `directory` (skipping top-level `preserve_names`)."""
    if not directory.is_dir():
        return 0
    removed = 0
    for child in list(directory.iterdir()):
        if child.name in preserve_names:
            continue
        if child.is_dir():
            removed += _count_files(child)
            shutil.rmtree(child)
        else:
            child.unlink()
            removed += 1
    return removed


def _unlink_if_file(path: Path) -> bool:
    if path.is_file():
        path.unlink()
        return True
    return False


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

    def has_active_deployment(self) -> Tuple[bool, str]:
        """
        Return (True, reason) if the workspace currently has an active (unrolled-back)
        patch deployment in the game directory, else (False, "").
        Strictly read-only; never modifies 06_game_backup/ or manifest.json.
        """
        if self.manifest_path.is_file():
            try:
                raw_mf = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw_mf, dict) and str(raw_mf.get("state") or "").strip().lower() == "deployed":
                    return True, "manifest.state == deployed"
            except Exception:
                pass

        backup_root = self.root / DIR_GAME_BACKUP
        if backup_root.is_dir():
            for child in sorted(backup_root.iterdir(), key=lambda p: p.name, reverse=True):
                if not child.is_dir():
                    continue
                mf = child / "backup_manifest.json"
                if not mf.is_file():
                    continue
                try:
                    rec = json.loads(mf.read_text(encoding="utf-8"))
                    if isinstance(rec, dict) and not bool(rec.get("rolled_back", False)):
                        bid = str(rec.get("backup_id") or child.name)
                        return True, f"active_backup:{bid}"
                except Exception:
                    continue
        return False, ""

    def prepare_reextract(self, clean_mode: str = "extract_only") -> Dict[str, Any]:
        """
        Prepare workspace directories before running `adapter.extract()`.

        Whitelisted paths ONLY:
          - 01_unpacked/, 02_extracted/, 03_to_translate/, 04_translated/, 05_patch_output/
          - Root pipeline caches (pipeline_state.json, pilot_exemplar.json, proofread_report.json)
        NEVER touches 06_game_backup/ or user custom rules/glossaries.
        """
        mode = (clean_mode or "extract_only").strip().lower()
        if mode not in CLEAN_MODES:
            raise ValueError(f"不支持的清理模式：{clean_mode!r}（可选：{', '.join(CLEAN_MODES)}）")

        old_adapter = ""
        old_docs: Dict[str, Dict[str, Any]] = {}
        if self.manifest_path.is_file():
            try:
                old_mf = self.load_manifest()
                old_adapter = str(old_mf.adapter_name or "")
                for entry in old_mf.documents:
                    if not isinstance(entry, dict):
                        continue
                    did = str(entry.get("doc_id") or "").strip()
                    if not did:
                        continue
                    old_docs[did] = {
                        "unit_count": int(entry.get("unit_count") or 0),
                        "rel_txt_path": str(entry.get("rel_txt_path") or "").replace("\\", "/"),
                        "doc_kind": str(entry.get("doc_kind") or ""),
                    }
            except Exception:
                pass

        ctx: Dict[str, Any] = {
            "clean_mode": mode,
            "old_adapter": old_adapter,
            "old_docs": old_docs,
            "removed_maps": 0,
            "removed_to_translate": 0,
            "removed_translated_files": 0,
            "removed_cache_files": 0,
            "pruned_checkpoint_chunks": 0,
            "pruned_db_core_docs": 0,
        }

        if mode == "none":
            return ctx

        ctx["removed_maps"] = _count_files(self.maps_dir)
        ctx["removed_to_translate"] = _count_files(self.to_translate_dir)

        if mode == "extract_only":
            _clear_dir_contents(self.unpacked_dir)
            _clear_dir_contents(self.extracted_dir, preserve_names=_EXTRACT_ONLY_PRESERVE_IN_02)
            _clear_dir_contents(self.to_translate_dir)
            _clear_dir_contents(self.patch_output_dir)
            self.ensure_layout()
            return ctx

        # mode == "full_reset"
        cp_path = self.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME
        if cp_path.is_file():
            try:
                cp_raw = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(cp_raw, dict) and isinstance(cp_raw.get("chunks"), dict):
                    ctx["pruned_checkpoint_chunks"] = len(cp_raw["chunks"])
            except Exception:
                pass
            ctx["removed_cache_files"] += 1

        db_core_path = self.extracted_dir / DB_CORE_CACHE_FILENAME
        if db_core_path.is_file():
            try:
                db_raw = json.loads(db_core_path.read_text(encoding="utf-8"))
                if isinstance(db_raw, dict):
                    ctx["pruned_db_core_docs"] = len(db_raw)
            except Exception:
                pass
            ctx["removed_cache_files"] += 1

        _clear_dir_contents(self.unpacked_dir)
        _clear_dir_contents(self.extracted_dir)
        _clear_dir_contents(self.to_translate_dir)
        ctx["removed_translated_files"] = _clear_dir_contents(self.translated_dir)
        _clear_dir_contents(self.patch_output_dir)

        for fname in _ROOT_PIPELINE_CACHE_FILES:
            if _unlink_if_file(self.root / fname):
                ctx["removed_cache_files"] += 1
        _unlink_if_file(self.manifest_path)

        self.ensure_layout()
        return ctx

    def reconcile_reextract(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Reconcile 04_translated/ and flywheel/db_core caches after `adapter.extract()`
        completes, invalidating only changed/disappeared docs (or all docs if adapter
        changed) while preserving unchanged translations.
        """
        mode = str(ctx.get("clean_mode") or "none")
        old_adapter = str(ctx.get("old_adapter") or "")
        old_docs: Dict[str, Dict[str, Any]] = dict(ctx.get("old_docs") or {})

        new_adapter = ""
        new_docs: Dict[str, Dict[str, Any]] = {}
        if self.manifest_path.is_file():
            try:
                new_mf = self.load_manifest()
                new_adapter = str(new_mf.adapter_name or "")
                for entry in new_mf.documents:
                    if not isinstance(entry, dict):
                        continue
                    did = str(entry.get("doc_id") or "").strip()
                    if not did:
                        continue
                    new_docs[did] = {
                        "unit_count": int(entry.get("unit_count") or 0),
                        "rel_txt_path": str(entry.get("rel_txt_path") or "").replace("\\", "/"),
                        "doc_kind": str(entry.get("doc_kind") or ""),
                    }
            except Exception:
                pass

        adapter_changed = bool(old_adapter and new_adapter and old_adapter != new_adapter)
        removed_maps = int(ctx.get("removed_maps") or 0)
        removed_to_translate = int(ctx.get("removed_to_translate") or 0)
        removed_translated = int(ctx.get("removed_translated_files") or 0)
        removed_cache_files = int(ctx.get("removed_cache_files") or 0)
        pruned_chunks = int(ctx.get("pruned_checkpoint_chunks") or 0)
        pruned_db_core_docs = int(ctx.get("pruned_db_core_docs") or 0)

        if mode == "none":
            return {
                "clean_mode": "none",
                "adapter_changed": adapter_changed,
                "old_adapter": old_adapter,
                "new_adapter": new_adapter,
                "removed_maps": 0,
                "removed_to_translate": 0,
                "removed_translated_files": 0,
                "invalidated_docs": [],
                "preserved_docs": [],
                "pruned_checkpoint_chunks": 0,
                "pruned_db_core_docs": 0,
                "removed_cache_files": 0,
            }

        if mode == "full_reset":
            return {
                "clean_mode": "full_reset",
                "adapter_changed": adapter_changed,
                "old_adapter": old_adapter,
                "new_adapter": new_adapter,
                "removed_maps": removed_maps,
                "removed_to_translate": removed_to_translate,
                "removed_translated_files": removed_translated,
                "invalidated_docs": sorted(old_docs.keys()),
                "preserved_docs": [],
                "pruned_checkpoint_chunks": pruned_chunks,
                "pruned_db_core_docs": pruned_db_core_docs,
                "removed_cache_files": removed_cache_files,
            }

        # mode == "extract_only"
        invalidated_set: Set[str] = set()
        if adapter_changed:
            invalidated_set.update(old_docs.keys())
            removed_translated += _clear_dir_contents(self.translated_dir)
            (self.translated_dir / "database").mkdir(parents=True, exist_ok=True)
            (self.translated_dir / "scripts").mkdir(parents=True, exist_ok=True)

            cp_path = self.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME
            if cp_path.is_file():
                try:
                    cp_raw = json.loads(cp_path.read_text(encoding="utf-8"))
                    if isinstance(cp_raw, dict) and isinstance(cp_raw.get("chunks"), dict):
                        pruned_chunks += len(cp_raw["chunks"])
                except Exception:
                    pass
                if _unlink_if_file(cp_path):
                    removed_cache_files += 1

            db_core_path = self.extracted_dir / DB_CORE_CACHE_FILENAME
            if db_core_path.is_file():
                try:
                    db_raw = json.loads(db_core_path.read_text(encoding="utf-8"))
                    if isinstance(db_raw, dict):
                        pruned_db_core_docs += len(db_raw)
                except Exception:
                    pass
                if _unlink_if_file(db_core_path):
                    removed_cache_files += 1

            for fname in _ROOT_PIPELINE_CACHE_FILES:
                if _unlink_if_file(self.root / fname):
                    removed_cache_files += 1

            return {
                "clean_mode": "extract_only",
                "adapter_changed": True,
                "old_adapter": old_adapter,
                "new_adapter": new_adapter,
                "removed_maps": removed_maps,
                "removed_to_translate": removed_to_translate,
                "removed_translated_files": removed_translated,
                "invalidated_docs": sorted(invalidated_set),
                "preserved_docs": [],
                "pruned_checkpoint_chunks": pruned_chunks,
                "pruned_db_core_docs": pruned_db_core_docs,
                "removed_cache_files": removed_cache_files,
            }

        # Same adapter (or fresh workspace): selectively invalidate disappeared / changed docs
        for did, old_info in old_docs.items():
            new_info = new_docs.get(did)
            if new_info is None:
                invalidated_set.add(did)
            elif (
                int(old_info.get("unit_count") or 0) != int(new_info.get("unit_count") or 0)
                or str(old_info.get("rel_txt_path") or "") != str(new_info.get("rel_txt_path") or "")
            ):
                invalidated_set.add(did)

        # Delete translated files for invalidated docs
        for did in invalidated_set:
            candidate_rels: Set[str] = set()
            if did in old_docs and old_docs[did].get("rel_txt_path"):
                candidate_rels.add(old_docs[did]["rel_txt_path"])
            if did in new_docs and new_docs[did].get("rel_txt_path"):
                candidate_rels.add(new_docs[did]["rel_txt_path"])
            for rel in candidate_rels:
                if _unlink_if_file(self.translated_dir / Path(rel)):
                    removed_translated += 1

        # Remove any orphan translated files not matching any current doc's rel_txt_path
        valid_rel_paths = {info["rel_txt_path"] for info in new_docs.values() if info.get("rel_txt_path")}
        if self.translated_dir.is_dir():
            for p in list(self.translated_dir.rglob("*")):
                if not p.is_file():
                    continue
                rel_posix = p.relative_to(self.translated_dir).as_posix()
                if rel_posix not in valid_rel_paths:
                    p.unlink()
                    removed_translated += 1

        # Prune flywheel_checkpoint.json for invalidated or orphan doc_ids
        cp_path = self.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME
        if cp_path.is_file():
            try:
                cp_raw = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(cp_raw, dict):
                    modified = False
                    chunks = cp_raw.get("chunks")
                    if isinstance(chunks, dict):
                        keep_chunks: Dict[str, Any] = {}
                        for ck, entry in chunks.items():
                            c_did = str(entry.get("doc_id") or "") if isinstance(entry, dict) else ""
                            if not c_did and "#" in ck:
                                c_did = ck.split("#", 1)[0]
                            if c_did in invalidated_set or (c_did and c_did not in new_docs):
                                pruned_chunks += 1
                                modified = True
                                continue
                            keep_chunks[ck] = entry
                        if modified:
                            cp_raw["chunks"] = keep_chunks
                            pilot_ck = str(cp_raw.get("pilot_chunk_key") or "")
                            if pilot_ck and pilot_ck not in keep_chunks:
                                cp_raw["pilot_chunk_key"] = ""

                    story_states = cp_raw.get("story_states")
                    if isinstance(story_states, list):
                        keep_states = [
                            st for st in story_states
                            if not (
                                isinstance(st, dict)
                                and str(st.get("doc_id") or "")
                                and (
                                    str(st.get("doc_id") or "") in invalidated_set
                                    or str(st.get("doc_id") or "") not in new_docs
                                )
                            )
                        ]
                        if len(keep_states) != len(story_states):
                            cp_raw["story_states"] = keep_states
                            modified = True

                    if modified:
                        cp_path.write_text(
                            json.dumps(cp_raw, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
            except Exception:
                pass

        # Prune db_core_translated.json for invalidated or orphan doc_ids
        db_core_path = self.extracted_dir / DB_CORE_CACHE_FILENAME
        if db_core_path.is_file():
            try:
                db_raw = json.loads(db_core_path.read_text(encoding="utf-8"))
                if isinstance(db_raw, dict):
                    keep_db = {
                        did: val
                        for did, val in db_raw.items()
                        if did not in invalidated_set and did in new_docs
                    }
                    removed_n = len(db_raw) - len(keep_db)
                    if removed_n > 0:
                        pruned_db_core_docs += removed_n
                        db_core_path.write_text(
                            json.dumps(keep_db, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
            except Exception:
                pass

        # Prune pilot_exemplar.json if it references an invalidated or missing doc
        pilot_path = self.root / PILOT_EXEMPLAR_FILENAME
        if pilot_path.is_file():
            try:
                p_raw = json.loads(pilot_path.read_text(encoding="utf-8"))
                p_did = str(p_raw.get("doc_id") or "") if isinstance(p_raw, dict) else ""
                if p_did and (p_did in invalidated_set or p_did not in new_docs):
                    if _unlink_if_file(pilot_path):
                        removed_cache_files += 1
            except Exception:
                pass

        preserved_docs = sorted(
            did
            for did, info in new_docs.items()
            if did not in invalidated_set
            and info.get("rel_txt_path")
            and (self.translated_dir / Path(info["rel_txt_path"])).is_file()
        )

        return {
            "clean_mode": "extract_only",
            "adapter_changed": False,
            "old_adapter": old_adapter,
            "new_adapter": new_adapter,
            "removed_maps": removed_maps,
            "removed_to_translate": removed_to_translate,
            "removed_translated_files": removed_translated,
            "invalidated_docs": sorted(invalidated_set),
            "preserved_docs": preserved_docs,
            "pruned_checkpoint_chunks": pruned_chunks,
            "pruned_db_core_docs": pruned_db_core_docs,
            "removed_cache_files": removed_cache_files,
        }
