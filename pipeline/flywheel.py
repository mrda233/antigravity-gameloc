"""
Multi-lane KV-Cache Flywheel Engine for antigravity-gameloc (Phase 5).

Key invariants:
  1. Three-layer KV Cache prefix architecture:
       - Layer 0: Immutable shared prefix (`system` + Lead Pilot few-shot pair)
       - Warmup-then-Fork: Lane 1 finishes Turn 1 to warm Layer 0 before Lanes 2..N launch
       - Layer 1: Single Epoch-level 1-hop chained glossary pre-scan (max_direct=80, max_chained=35)
                  + timeline story_state + predecessor tail-5-lines seam (Turn 1 only)
       - Layer 2: Pure-append `epoch_history` (Turns 2..K never mutate prior turns or repeat glossary)
  2. Strict Contiguous-Run Resume Invariant:
       - Pending/abnormal chunks are strictly split by `(doc_id, consecutive chunk_index)`.
       - Pause / disconnect / holes / concurrency changes NEVER stitch non-adjacent chunks.
       - Permanent error inside an Epoch immediately seals/resets `epoch_history` (never skips `k`
         to append `k+1` onto `k-1`).
       - Timeline `story_state` strictly filters `up_to_chunk_index < start_idx` (zero spoilers).
  3. Matrix-ready atomic checkpoint (`02_extracted/flywheel_checkpoint.json`) for Phase 5.5 UI.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.ir_codec import format_anchored_text
from core.models import DocumentIR, TextUnit, ValidationIssue
from core.term_graph import format_matched_terms, match_terms_with_chain
from core.validator import validate_document
from core.workspace import GameWorkspace
from .api_client import ChatFn, consume_last_call_usage, is_likely_refusal
from .store import (
    build_database_style_guide,
    clean_style_guide_for_prompt,
    strip_static_glossary_tables_for_prompt,
)

FLYWHEEL_CHECKPOINT_FILENAME = "flywheel_checkpoint.json"
EPOCH_MAX_DIRECT_TERMS = 80
EPOCH_MAX_CHAINED_TERMS = 35
DEFAULT_EPOCH_MAX_CHARS = 24000
DEFAULT_EPOCH_MAX_CHUNKS = 8
DEFAULT_TINY_DOC_THRESHOLD_CHARS = 1000
DEFAULT_TINY_EPOCH_MAX_CHARS = 16000
DEFAULT_TINY_EPOCH_MAX_CHUNKS = 24
DEFAULT_SEAM_TAIL_LINES = 5
MAX_CHUNK_RETRIES = 2
MAX_DUAL_POOL_TOTAL_LANES = 16
CONCURRENCY_TIERS = (2, 6, 10, 16)
DEFAULT_CONCURRENCY = 6


def normalize_concurrency_tier(value: Any, *, default: int = DEFAULT_CONCURRENCY) -> int:
    """
    Normalize persisted or user-supplied concurrency into the 4 standard UI tiers
    (2 / 6 / 10 / 16) while preserving backward compatibility with legacy tiers
    (1 -> 2, 2 -> 2, 4 -> 6, 8 -> 10).
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n <= 0:
        return default
    if n <= 2:
        return 2
    if n <= 6:
        return 6
    if n <= 10:
        return 10
    return 16


def resolve_dual_pool_lanes(
    concurrency: int,
    *,
    enable_dual_pool: bool = True,
    large_pending: Optional[int] = None,
    small_pending: Optional[int] = None,
) -> Tuple[int, int]:
    """
    Dynamically allocate total concurrency `N` (1..16, UI tiers 2 / 6 / 10 / 16)
    between `(large_workers, small_workers)`:
      - When `enable_dual_pool=False` or `N == 1`: returns `(N, 0)`.
      - When both pools have pending tasks (or pending counts unspecified):
          `small_workers = min(max(1, N // 4), small_pending)` (capped to `N - 1`)
          `large_workers = max(1, N - small_workers)`
        Examples (when both pools have work):
          * N=2  -> (1, 1)
          * N=6  -> (5, 1)
          * N=10 -> (8, 2)
          * N=16 -> (12, 4)
      - When either pool has 0 pending tasks, 100% of workers go to the other pool.
      - At runtime, any lane whose home pool empties immediately steals batches from
        the peer pool so 100% of concurrency stays utilized.
    """
    total = max(1, min(MAX_DUAL_POOL_TOTAL_LANES, int(concurrency or 1)))
    if not enable_dual_pool or total == 1:
        return total, 0

    if small_pending is not None and small_pending <= 0:
        eff_large = min(total, large_pending) if (large_pending is not None and large_pending > 0) else total
        return max(1, eff_large), 0
    if large_pending is not None and large_pending <= 0:
        eff_small = min(total, small_pending) if (small_pending is not None and small_pending > 0) else total
        return 0, max(1, eff_small)

    base_small = max(1, total // 4)
    if small_pending is not None:
        small = min(base_small, int(small_pending), total - 1)
    else:
        small = min(base_small, total - 1)
    small = max(0, small)
    large = max(1, total - small)
    if large + small > total:
        small = max(0, total - large)
    return large, small

_FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n```\s*$", re.S)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _strip_markdown_fence(text: str) -> str:
    m = _FENCE_RE.match((text or "").strip())
    return m.group(1) if m else (text or "")


def make_chunk_key(doc_id: str, chunk_index: int) -> str:
    return f"{doc_id}#{chunk_index:04d}"


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class ChunkTask:
    chunk_key: str
    doc: DocumentIR
    chunk_index: int
    chunk_total: int
    units: List[TextUnit]
    char_count: int
    target_encoding: str
    is_tiny_doc: bool = False
    event_group: str = ""
    map_region: str = ""
    pool: str = ""


@dataclass
class EpochBatch:
    batch_id: int
    doc_id: str
    is_tiny_shared: bool
    chunks: List[ChunkTask]
    start_chunk_index: int
    end_chunk_index: int
    event_group: str = ""
    map_region: str = ""
    pool: str = "large"


@dataclass
class FlywheelResult:
    completed_chunks: int = 0
    skipped_chunks: int = 0
    abnormal_chunks: List[Dict[str, Any]] = field(default_factory=list)
    paused: bool = False
    completed_doc_ids: List[str] = field(default_factory=list)
    doc_translations: Dict[str, Dict[str, str]] = field(default_factory=dict)
    usage_stats: Dict[str, Any] = field(default_factory=dict)


_PATH_IO_LOCKS_GUARD = threading.Lock()
_PATH_IO_LOCKS: Dict[str, threading.RLock] = {}


def _get_path_io_lock(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _PATH_IO_LOCKS_GUARD:
        lk = _PATH_IO_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _PATH_IO_LOCKS[key] = lk
        return lk


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8", retries: int = 15) -> None:
    """
    Windows-safe atomic text write:
      1. Serializes in-process readers/writers on the same path via a shared RLock
      2. Uses a unique per-thread temp file to avoid `.tmp` collisions
      3. Retries `os.replace()` on transient Windows WinError 5 (Access Denied) /
         WinError 32 (Sharing Violation) caused by AV scanners or concurrent readers
    """
    io_lock = _get_path_io_lock(path)
    with io_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(text, encoding=encoding)
            last_exc: Optional[BaseException] = None
            for attempt in range(retries):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError as exc:
                    last_exc = exc
                except OSError as exc:
                    if getattr(exc, "winerror", None) in (5, 32):
                        last_exc = exc
                    else:
                        raise
                time.sleep(min(0.08, 0.012 * (attempt + 1)))
            if last_exc is not None:
                raise last_exc
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def safe_read_text(path: Path, *, encoding: str = "utf-8", retries: int = 5) -> str:
    """Read text under the shared per-path lock with brief retry for transient Windows sharing locks."""
    io_lock = _get_path_io_lock(path)
    with io_lock:
        last_exc: Optional[BaseException] = None
        for attempt in range(retries):
            try:
                return path.read_text(encoding=encoding)
            except PermissionError as exc:
                last_exc = exc
            except OSError as exc:
                if getattr(exc, "winerror", None) in (5, 32):
                    last_exc = exc
                else:
                    raise
            time.sleep(0.015 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        return ""


# ---------------------------------------------------------------------------
# Matrix-Ready Atomic Checkpoint (`02_extracted/flywheel_checkpoint.json`)
# ---------------------------------------------------------------------------

class FlywheelCheckpoint:
    """Thread-safe atomic checkpoint compatible with future Phase 5.5 5-color Chunk Matrix UI."""

    def __init__(self, path: Path, data: Optional[Dict[str, Any]] = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._last_save_ts: float = 0.0
        self._dirty: bool = False
        base = data if isinstance(data, dict) else {}
        self.data: Dict[str, Any] = {
            "schema_version": "1.0",
            "pilot_chunk_key": str(base.get("pilot_chunk_key") or ""),
            "chunks": dict(base.get("chunks") or {}),
            "story_states": list(base.get("story_states") or []),
            "cache_stats": dict(base.get("cache_stats") or {}),
        }

    @classmethod
    def load(cls, workspace: GameWorkspace) -> "FlywheelCheckpoint":
        path = workspace.extracted_dir / FLYWHEEL_CHECKPOINT_FILENAME
        if path.is_file():
            try:
                raw = json.loads(safe_read_text(path, encoding="utf-8"))
                if isinstance(raw, dict):
                    return cls(path, raw)
            except Exception:
                pass
        return cls(path, None)

    def _save_unlocked(self) -> None:
        payload = json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, payload, encoding="utf-8")
        self._last_save_ts = time.monotonic()
        self._dirty = False

    def save(self) -> None:
        with self._lock:
            self._save_unlocked()

    def flush(self) -> None:
        with self._lock:
            if self._dirty:
                self._save_unlocked()

    def set_pilot_chunk_key(self, chunk_key: str) -> None:
        with self._lock:
            self.data["pilot_chunk_key"] = chunk_key
            if chunk_key in self.data["chunks"]:
                self.data["chunks"][chunk_key]["status"] = "pilot"
            self._save_unlocked()

    def register_chunks(self, tasks: List[ChunkTask], *, reset_stale_running: bool = True) -> None:
        with self._lock:
            chunks_map = self.data["chunks"]
            now = _now_iso()
            for t in tasks:
                eff_pool = t.pool or ("database" if t.doc.doc_kind == "database" else ("small" if t.is_tiny_doc else "large"))
                existing = chunks_map.get(t.chunk_key)
                if isinstance(existing, dict):
                    existing["chunk_total"] = t.chunk_total
                    existing["uids"] = [u.uid for u in t.units]
                    existing["char_count"] = t.char_count
                    existing["pool"] = eff_pool
                    if reset_stale_running and existing.get("status") == "running":
                        existing["status"] = "pending"
                        existing["updated_at"] = now
                else:
                    chunks_map[t.chunk_key] = {
                        "chunk_key": t.chunk_key,
                        "doc_id": t.doc.doc_id,
                        "doc_kind": t.doc.doc_kind,
                        "pool": eff_pool,
                        "chunk_index": t.chunk_index,
                        "chunk_total": t.chunk_total,
                        "status": "pending",
                        "lane_id": 0,
                        "epoch_id": 0,
                        "uids": [u.uid for u in t.units],
                        "char_count": t.char_count,
                        "model": "",
                        "error": "",
                        "translations": {},
                        "manual_overrides": {},
                        "manual_fixes": 0,
                        "updated_at": now,
                    }
            self._save_unlocked()

    def get_chunk_status(self, chunk_key: str) -> str:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            return str(entry.get("status") or "pending") if isinstance(entry, dict) else "pending"

    def has_incomplete_chunks(self, doc_id: str) -> bool:
        """Return True if any recorded checkpoint chunk for ``doc_id`` is not yet done/pilot."""
        with self._lock:
            for entry in self.data.get("chunks", {}).values():
                if isinstance(entry, dict) and entry.get("doc_id") == doc_id:
                    if str(entry.get("status") or "") not in ("done", "pilot"):
                        return True
            return False

    def get_chunk_translations(self, chunk_key: str) -> Dict[str, str]:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict) and isinstance(entry.get("translations"), dict):
                return dict(entry["translations"])
            return {}

    def get_doc_translations(self, doc_id: str) -> Dict[str, str]:
        with self._lock:
            merged: Dict[str, str] = {}
            entries = [
                v for v in self.data["chunks"].values()
                if isinstance(v, dict) and v.get("doc_id") == doc_id and v.get("status") in ("done", "pilot")
            ]
            entries.sort(key=lambda x: int(x.get("chunk_index") or 0))
            for e in entries:
                tr = e.get("translations")
                if isinstance(tr, dict):
                    merged.update(tr)
            return merged

    def mark_running(self, chunk_key: str, *, lane_id: int, epoch_id: int) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                entry["status"] = "running"
                entry["lane_id"] = lane_id
                entry["epoch_id"] = epoch_id
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    @staticmethod
    def _locked_manual_uids_unlocked(entry: Dict[str, Any]) -> set[str]:
        mo = entry.get("manual_overrides")
        if not isinstance(mo, dict):
            return set()
        return {
            str(uid)
            for uid, rec in mo.items()
            if isinstance(rec, dict) and bool(rec.get("locked", True))
        }

    def get_locked_manual_uids(self, chunk_key: str) -> set[str]:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if not isinstance(entry, dict):
                return set()
            return self._locked_manual_uids_unlocked(entry)

    def get_manual_overrides(self, chunk_key: str) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if not isinstance(entry, dict):
                return {}
            mo = entry.get("manual_overrides")
            if not isinstance(mo, dict):
                return {}
            return {str(k): dict(v) for k, v in mo.items() if isinstance(v, dict)}

    def apply_manual_edits(
        self,
        chunk_key: str,
        edits: Dict[str, str],
        *,
        source: str = "inline",
    ) -> Dict[str, Any]:
        """Atomically apply UID-level manual edits with lock protection and Stage-B flag convergence."""
        src_val = source if source in ("inline", "external_import") else "inline"
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if not isinstance(entry, dict):
                raise KeyError(f"Chunk not found: {chunk_key}")
            tr_map = entry.get("translations")
            if not isinstance(tr_map, dict):
                tr_map = {}
                entry["translations"] = tr_map
            mo = entry.get("manual_overrides")
            if not isinstance(mo, dict):
                mo = {}
                entry["manual_overrides"] = mo

            now = _now_iso()
            applied: List[str] = []
            reverted: List[str] = []
            skipped: List[str] = []
            cleared_flags: List[str] = []

            pr_flags = entry.get("proofread_flags")
            pr_flags_list = pr_flags if isinstance(pr_flags, list) else None

            for raw_uid, raw_text in (edits or {}).items():
                uid = str(raw_uid)
                new_text = str(raw_text)
                cur_text = str(tr_map.get(uid) or "")
                if new_text == cur_text:
                    skipped.append(uid)
                    continue

                existing_rec = mo.get(uid)
                if isinstance(existing_rec, dict):
                    orig_before = str(existing_rec.get("before") or "")
                    if new_text == orig_before:
                        del mo[uid]
                        reverted.append(uid)
                    else:
                        existing_rec["after"] = new_text
                        existing_rec["source"] = src_val
                        existing_rec["locked"] = True
                        existing_rec["updated_at"] = now
                        applied.append(uid)
                else:
                    mo[uid] = {
                        "before": cur_text,
                        "after": new_text,
                        "source": src_val,
                        "locked": True,
                        "updated_at": now,
                    }
                    applied.append(uid)

                tr_map[uid] = new_text

                if pr_flags_list is not None:
                    before_len = len(pr_flags_list)
                    pr_flags_list = [
                        f for f in pr_flags_list
                        if not (isinstance(f, dict) and str(f.get("uid") or "") == uid)
                    ]
                    if len(pr_flags_list) < before_len:
                        cleared_flags.append(uid)

            if pr_flags_list is not None:
                entry["proofread_flags"] = pr_flags_list
                if (
                    cleared_flags
                    and str(entry.get("proofread_status") or "").strip().lower() == "flagged"
                    and not pr_flags_list
                ):
                    entry["proofread_status"] = "passed"

            entry["manual_fixes"] = len(mo)
            if applied or reverted or cleared_flags:
                entry["updated_at"] = now
                self._save_unlocked()

            return {
                "chunk_key": chunk_key,
                "applied": applied,
                "reverted": reverted,
                "skipped": skipped,
                "cleared_flags": cleared_flags,
                "manual_fixes": len(mo),
                "proofread_status": str(entry.get("proofread_status") or ""),
            }

    def revert_manual_edit(
        self,
        chunk_key: str,
        uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Revert one UID (or all UIDs in the chunk when uid=None) back to pre-manual text."""
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if not isinstance(entry, dict):
                raise KeyError(f"Chunk not found: {chunk_key}")
            tr_map = entry.get("translations")
            if not isinstance(tr_map, dict):
                tr_map = {}
                entry["translations"] = tr_map
            mo = entry.get("manual_overrides")
            if not isinstance(mo, dict):
                mo = {}
                entry["manual_overrides"] = mo

            reverted: List[str] = []
            if uid is not None:
                uid_s = str(uid)
                rec = mo.get(uid_s)
                if isinstance(rec, dict):
                    tr_map[uid_s] = str(rec.get("before") or "")
                    del mo[uid_s]
                    reverted.append(uid_s)
            else:
                for k in list(mo.keys()):
                    rec = mo.pop(k, None)
                    if isinstance(rec, dict):
                        tr_map[str(k)] = str(rec.get("before") or "")
                        reverted.append(str(k))

            entry["manual_fixes"] = len(mo)
            if reverted:
                entry["updated_at"] = _now_iso()
                self._save_unlocked()
            return {
                "chunk_key": chunk_key,
                "reverted": reverted,
                "manual_fixes": len(mo),
            }

    def mark_done(
        self,
        chunk_key: str,
        translations: Dict[str, str],
        *,
        lane_id: int,
        epoch_id: int,
        model: str = "",
        usage: Optional[Dict[str, int]] = None,
        preserve_manual: bool = False,
    ) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                is_pilot = (chunk_key == self.data.get("pilot_chunk_key"))
                entry["status"] = "pilot" if is_pilot else "done"
                entry["lane_id"] = lane_id
                entry["epoch_id"] = epoch_id
                entry["model"] = model
                entry["error"] = ""
                merged_tr = dict(translations)
                if preserve_manual:
                    mo = entry.get("manual_overrides")
                    if isinstance(mo, dict):
                        for m_uid, rec in mo.items():
                            if isinstance(rec, dict) and bool(rec.get("locked", True)):
                                merged_tr[str(m_uid)] = str(rec.get("after") or "")
                        entry["manual_fixes"] = len(mo)
                    else:
                        entry["manual_overrides"] = {}
                        entry["manual_fixes"] = 0
                else:
                    entry["manual_overrides"] = {}
                    entry["manual_fixes"] = 0
                entry["translations"] = merged_tr
                # Fresh translation invalidates any prior proofread badge on this chunk
                entry["proofread_status"] = ""
                entry["proofread_fixes"] = 0
                entry["proofread_error"] = ""
                entry["proofread_changes"] = []
                entry["proofread_flags"] = []
                if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("completion_tokens")):
                    entry["usage"] = {
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "cached_tokens": int(usage.get("cached_tokens") or 0),
                        "completion_tokens": int(usage.get("completion_tokens") or 0),
                    }
                    self._accumulate_cache_stats_unlocked(lane_id, entry["usage"])
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    def _accumulate_cache_stats_unlocked(self, lane_id: int, usage: Dict[str, int]) -> None:
        cs = self.data.setdefault("cache_stats", {})
        pt = int(cs.get("prompt_tokens") or 0) + int(usage.get("prompt_tokens") or 0)
        ct = int(cs.get("cached_tokens") or 0) + int(usage.get("cached_tokens") or 0)
        comp = int(cs.get("completion_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        calls = int(cs.get("calls") or 0) + 1
        by_lane = cs.setdefault("by_lane", {})
        lk = str(lane_id)
        lrec = by_lane.setdefault(lk, {"calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "hit_rate": 0.0})
        lrec["calls"] = int(lrec.get("calls") or 0) + 1
        lrec["prompt_tokens"] = int(lrec.get("prompt_tokens") or 0) + int(usage.get("prompt_tokens") or 0)
        lrec["cached_tokens"] = int(lrec.get("cached_tokens") or 0) + int(usage.get("cached_tokens") or 0)
        lrec["hit_rate"] = round(lrec["cached_tokens"] / lrec["prompt_tokens"], 4) if lrec["prompt_tokens"] > 0 else 0.0
        cs["calls"] = calls
        cs["prompt_tokens"] = pt
        cs["cached_tokens"] = ct
        cs["completion_tokens"] = comp
        cs["hit_rate"] = round(ct / pt, 4) if pt > 0 else 0.0

    def mark_abnormal(self, chunk_key: str, error: str, *, lane_id: int, epoch_id: int) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                entry["status"] = "abnormal"
                entry["lane_id"] = lane_id
                entry["epoch_id"] = epoch_id
                entry["error"] = error
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    # ------------------------------------------------------------------
    # Stage 4 Proofread Checkpoint Helpers
    # ------------------------------------------------------------------

    def get_chunk_pool(self, chunk_key: str) -> str:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            return str(entry.get("pool") or "") if isinstance(entry, dict) else ""

    def get_proofread_status(self, chunk_key: str) -> str:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            return str(entry.get("proofread_status") or "") if isinstance(entry, dict) else ""

    def get_proofread_flags(self, chunk_key: str) -> List[Dict[str, Any]]:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict) and isinstance(entry.get("proofread_flags"), list):
                return [dict(x) for x in entry["proofread_flags"] if isinstance(x, dict)]
            return []

    def reset_stale_proofread_checking(self) -> int:
        changed = 0
        with self._lock:
            now = _now_iso()
            for entry in self.data.get("chunks", {}).values():
                if not isinstance(entry, dict):
                    continue
                st = entry.get("proofread_status")
                if st == "checking":
                    entry["proofread_status"] = ""
                    entry["updated_at"] = now
                    changed += 1
                elif st == "reviewing":
                    # Interrupted during Stage 2 Lead review: revert to 'flagged' so Stage 1 is skipped on resume
                    entry["proofread_status"] = "flagged" if entry.get("proofread_flags") else ""
                    entry["updated_at"] = now
                    changed += 1
            if changed:
                self._save_unlocked()
        return changed

    def mark_proofread_checking(self, chunk_key: str, *, throttle_sec: float = 0.0) -> None:
        self.mark_proofread_checking_batch([chunk_key], throttle_sec=throttle_sec)

    def mark_proofread_checking_batch(self, chunk_keys: List[str], *, throttle_sec: float = 2.0) -> None:
        if not chunk_keys:
            return
        with self._lock:
            now = _now_iso()
            touched = False
            for ck in chunk_keys:
                entry = self.data["chunks"].get(ck)
                if isinstance(entry, dict):
                    entry["proofread_status"] = "checking"
                    entry["proofread_error"] = ""
                    entry["updated_at"] = now
                    touched = True
            if touched:
                self._dirty = True
                if throttle_sec <= 0 or (time.monotonic() - self._last_save_ts) >= throttle_sec:
                    self._save_unlocked()

    def mark_proofread_reviewing_batch(self, chunk_keys: List[str], *, throttle_sec: float = 2.0) -> None:
        if not chunk_keys:
            return
        with self._lock:
            now = _now_iso()
            touched = False
            for ck in chunk_keys:
                entry = self.data["chunks"].get(ck)
                if isinstance(entry, dict):
                    entry["proofread_status"] = "reviewing"
                    entry["proofread_error"] = ""
                    entry["updated_at"] = now
                    touched = True
            if touched:
                self._dirty = True
                if throttle_sec <= 0 or (time.monotonic() - self._last_save_ts) >= throttle_sec:
                    self._save_unlocked()

    def mark_proofread_batch_settled(self, results: List[Dict[str, Any]]) -> None:
        """Atomically update multiple proofread chunks in a single lock & disk write."""
        if not results:
            return
        with self._lock:
            now = _now_iso()
            touched = False
            for item in results:
                ck = str(item.get("chunk_key") or "")
                entry = self.data["chunks"].get(ck)
                if not isinstance(entry, dict):
                    continue
                locked_uids = self._locked_manual_uids_unlocked(entry)
                st = str(item.get("status") or "").strip().lower()
                if st == "flagged":
                    raw_flags = list(item.get("flagged_items") or [])
                    filtered_flags = [
                        f for f in raw_flags
                        if not (isinstance(f, dict) and str(f.get("uid") or "") in locked_uids)
                    ]
                    if filtered_flags:
                        entry["proofread_status"] = "flagged"
                        entry["proofread_error"] = ""
                        entry["proofread_flags"] = filtered_flags
                    else:
                        entry["proofread_status"] = "passed"
                        entry["proofread_error"] = ""
                        entry["proofread_flags"] = []
                elif st == "failed":
                    entry["proofread_status"] = "failed"
                    entry["proofread_error"] = str(item.get("error") or "")
                elif st in ("passed", "fixed"):
                    raw_changes = list(item.get("changes") or [])
                    filtered_changes = [
                        c for c in raw_changes
                        if not (isinstance(c, dict) and str(c.get("uid") or "") in locked_uids)
                    ]
                    upd = item.get("updated_translations")
                    filtered_upd = None
                    skipped_upd = 0
                    if isinstance(upd, dict) and upd:
                        filtered_upd = {
                            str(k): v for k, v in upd.items()
                            if str(k) not in locked_uids
                        }
                        skipped_upd = len(upd) - len(filtered_upd)
                    if raw_changes:
                        n_fixes = len(filtered_changes)
                    elif skipped_upd > 0:
                        n_fixes = max(0, int(item.get("fixes") or 0) - skipped_upd)
                    else:
                        n_fixes = int(item.get("fixes") or 0)
                    entry["proofread_status"] = "fixed" if n_fixes > 0 else "passed"
                    entry["proofread_fixes"] = n_fixes
                    entry["proofread_error"] = ""
                    entry["proofread_changes"] = filtered_changes
                    entry["proofread_flags"] = []
                    if filtered_upd:
                        tr_map = entry.get("translations")
                        if not isinstance(tr_map, dict):
                            tr_map = {}
                            entry["translations"] = tr_map
                        tr_map.update(filtered_upd)
                else:
                    continue
                entry["updated_at"] = now
                touched = True
            if touched:
                self._dirty = True
                self._save_unlocked()

    def mark_proofread_flagged(
        self,
        chunk_key: str,
        *,
        flagged_items: Optional[List[Dict[str, Any]]] = None,
        flagged_count: int = 0,
    ) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                locked_uids = self._locked_manual_uids_unlocked(entry)
                raw_flags = list(flagged_items or [])
                filtered_flags = [
                    f for f in raw_flags
                    if not (isinstance(f, dict) and str(f.get("uid") or "") in locked_uids)
                ]
                if filtered_flags:
                    entry["proofread_status"] = "flagged"
                    entry["proofread_error"] = ""
                    entry["proofread_flags"] = filtered_flags
                else:
                    entry["proofread_status"] = "passed"
                    entry["proofread_error"] = ""
                    entry["proofread_flags"] = []
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    def mark_proofread_done(
        self,
        chunk_key: str,
        *,
        fixes: int = 0,
        changes: Optional[List[Dict[str, Any]]] = None,
        updated_translations: Optional[Dict[str, str]] = None,
    ) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                locked_uids = self._locked_manual_uids_unlocked(entry)
                raw_changes = list(changes or [])
                filtered_changes = [
                    c for c in raw_changes
                    if not (isinstance(c, dict) and str(c.get("uid") or "") in locked_uids)
                ]
                filtered_upd = None
                skipped_upd = 0
                if isinstance(updated_translations, dict) and updated_translations:
                    filtered_upd = {
                        str(k): v for k, v in updated_translations.items()
                        if str(k) not in locked_uids
                    }
                    skipped_upd = len(updated_translations) - len(filtered_upd)
                if raw_changes:
                    n_fixes = len(filtered_changes)
                elif skipped_upd > 0:
                    n_fixes = max(0, int(fixes or 0) - skipped_upd)
                else:
                    n_fixes = int(fixes or 0)
                entry["proofread_status"] = "fixed" if n_fixes > 0 else "passed"
                entry["proofread_fixes"] = n_fixes
                entry["proofread_error"] = ""
                entry["proofread_changes"] = filtered_changes
                entry["proofread_flags"] = []
                if filtered_upd:
                    tr_map = entry.get("translations")
                    if not isinstance(tr_map, dict):
                        tr_map = {}
                        entry["translations"] = tr_map
                    tr_map.update(filtered_upd)
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    def mark_proofread_failed(self, chunk_key: str, error: str) -> None:
        with self._lock:
            entry = self.data["chunks"].get(chunk_key)
            if isinstance(entry, dict):
                entry["proofread_status"] = "failed"
                entry["proofread_error"] = str(error or "")
                entry["updated_at"] = _now_iso()
                self._save_unlocked()

    def add_story_state(self, doc_id: str, up_to_chunk_index: int, summary: str) -> None:
        s = (summary or "").strip()
        if not s:
            return
        with self._lock:
            states = self.data["story_states"]
            now = _now_iso()
            for item in states:
                if item.get("doc_id") == doc_id and int(item.get("up_to_chunk_index") or 0) == up_to_chunk_index:
                    item["summary"] = s
                    item["updated_at"] = now
                    self._save_unlocked()
                    return
            states.append(
                {
                    "doc_id": doc_id,
                    "up_to_chunk_index": int(up_to_chunk_index),
                    "summary": s,
                    "updated_at": now,
                }
            )
            states.sort(key=lambda x: (str(x.get("doc_id") or ""), int(x.get("up_to_chunk_index") or 0)))
            self._save_unlocked()

    def get_latest_story_state_before(self, doc_id: str, start_chunk_index: int) -> Optional[Dict[str, Any]]:
        """Strictly return the latest story_state with `up_to_chunk_index < start_chunk_index` (zero spoilers)."""
        with self._lock:
            candidates = [
                dict(s)
                for s in self.data["story_states"]
                if isinstance(s, dict)
                and s.get("doc_id") == doc_id
                and int(s.get("up_to_chunk_index") or 0) < int(start_chunk_index)
                and str(s.get("summary") or "").strip()
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda x: int(x.get("up_to_chunk_index") or 0))
            return candidates[-1]


# ---------------------------------------------------------------------------
# Strict Contiguous-Run & Epoch Batch Planner
# ---------------------------------------------------------------------------

def split_contiguous_runs(pending_tasks: List[ChunkTask]) -> List[List[ChunkTask]]:
    """
    Group pending/abnormal tasks by `(doc_id, event_group)` (preserving document/event appearance order)
    and split strictly on any discontinuity (`chunk_index != prev + 1`).

    Guarantees that holes, pauses, concurrency changes, or unrelated CommonEvents
    NEVER stitch non-adjacent chunks.
    """
    if not pending_tasks:
        return []

    by_group: Dict[Tuple[str, str], List[ChunkTask]] = {}
    group_order: List[Tuple[str, str]] = []
    for task in pending_tasks:
        gkey = (task.doc.doc_id, task.event_group or "")
        if gkey not in by_group:
            by_group[gkey] = []
            group_order.append(gkey)
        by_group[gkey].append(task)

    runs: List[List[ChunkTask]] = []
    for gkey in group_order:
        items = sorted(by_group[gkey], key=lambda x: x.chunk_index)
        cur: List[ChunkTask] = []
        for task in items:
            if cur and task.chunk_index != cur[-1].chunk_index + 1:
                runs.append(cur)
                cur = []
            cur.append(task)
        if cur:
            runs.append(cur)
    return runs


def _count_direct_glossary_hits(text: str, glossary_pairs: List[Tuple[str, str]]) -> set[str]:
    if not text or not glossary_pairs:
        return set()
    hits: set[str] = set()
    for src, dst in glossary_pairs:
        if src and dst and src in text:
            hits.add(src)
    return hits


def build_epoch_batches(
    pending_tasks: List[ChunkTask],
    *,
    concurrency: int = 1,
    epoch_max_chars: int = DEFAULT_EPOCH_MAX_CHARS,
    epoch_max_chunks: int = DEFAULT_EPOCH_MAX_CHUNKS,
    tiny_doc_threshold_chars: int = DEFAULT_TINY_DOC_THRESHOLD_CHARS,
    tiny_epoch_max_chars: int = DEFAULT_TINY_EPOCH_MAX_CHARS,
    tiny_epoch_max_chunks: int = DEFAULT_TINY_EPOCH_MAX_CHUNKS,
    allow_tiny_shared: bool = True,
    glossary_pairs: Optional[List[Tuple[str, str]]] = None,
    max_direct_terms: int = EPOCH_MAX_DIRECT_TERMS,
) -> List[EpochBatch]:
    """
    Plan EpochBatches from pending ChunkTasks:
      1. Separate single-chunk tiny script docs / tiny CommonEvents (< tiny_doc_threshold_chars)
         from normal runs.
      2. Normal runs: split strictly by contiguous `(doc_id, event_group)` runs first; if a single
         huge run needs to feed multiple lanes (`concurrency > 1`), shard into contiguous sub-runs;
         then cap each sub-run by `epoch_max_chars` / `epoch_max_chunks`.
      3. Tiny script docs: bucket by semantic `map_region` first (so dungeon floors, town/inn maps,
         and test/system maps never pollute each other), and dynamically seal a tiny epoch early if
         combined unique direct glossary hits would exceed `max_direct_terms` (80).
    """
    if not pending_tasks:
        return []

    tiny_tasks: List[ChunkTask] = []
    normal_tasks: List[ChunkTask] = []
    for t in pending_tasks:
        if allow_tiny_shared and t.is_tiny_doc and t.char_count < tiny_doc_threshold_chars and (
            t.chunk_total == 1 or bool(t.event_group)
        ):
            tiny_tasks.append(t)
        else:
            normal_tasks.append(t)

    runs = split_contiguous_runs(normal_tasks)

    # First-pass epoch slicing on normal contiguous runs
    normal_slices: List[List[ChunkTask]] = []
    for run in runs:
        cur: List[ChunkTask] = []
        cur_chars = 0
        for t in run:
            if cur and (cur_chars + t.char_count > epoch_max_chars or len(cur) >= epoch_max_chunks):
                normal_slices.append(cur)
                cur = []
                cur_chars = 0
            cur.append(t)
            cur_chars += t.char_count
        if cur:
            normal_slices.append(cur)

    # If concurrency > 1 and we have fewer normal slices than lanes (e.g. 1 large doc with 6 chunks),
    # shard evenly into balanced contiguous sub-slices so multiple lanes run in parallel.
    eff_conc = max(1, int(concurrency or 1))
    if eff_conc > 1 and normal_slices and not tiny_tasks and len(normal_slices) < eff_conc:
        if len(normal_slices) == 1 and len(normal_slices[0]) >= 2:
            only = normal_slices[0]
            k = min(eff_conc, len(only))
            base = len(only) // k
            rem = len(only) % k
            sharded: List[List[ChunkTask]] = []
            pos = 0
            for idx in range(k):
                sz = base + (1 if idx < rem else 0)
                sharded.append(only[pos : pos + sz])
                pos += sz
            normal_slices = sharded
        else:
            while len(normal_slices) < eff_conc:
                longest_idx = -1
                longest_len = 1
                for idx, sl in enumerate(normal_slices):
                    if len(sl) > longest_len:
                        longest_len = len(sl)
                        longest_idx = idx
                if longest_idx < 0:
                    break
                sl = normal_slices.pop(longest_idx)
                mid = len(sl) // 2
                normal_slices.insert(longest_idx, sl[mid:])
                normal_slices.insert(longest_idx, sl[:mid])

    batches: List[EpochBatch] = []
    batch_id = 0
    for sl in normal_slices:
        batch_id += 1
        for c in sl:
            if not c.pool:
                c.pool = "database" if c.doc.doc_kind == "database" else "large"
        batches.append(
            EpochBatch(
                batch_id=batch_id,
                doc_id=sl[0].doc.doc_id,
                is_tiny_shared=False,
                chunks=sl,
                start_chunk_index=sl[0].chunk_index,
                end_chunk_index=sl[-1].chunk_index,
                event_group=sl[0].event_group,
                map_region=sl[0].map_region,
                pool="large",
            )
        )

    # Pack tiny script docs into semantically bucketed shared KV epochs
    if tiny_tasks:
        # Group tiny tasks by semantic map_region (preserving appearance order)
        region_buckets: Dict[str, List[ChunkTask]] = {}
        region_order: List[str] = []
        for t in tiny_tasks:
            if not t.pool:
                t.pool = "small"
            rk = t.map_region or "__default__"
            if rk not in region_buckets:
                region_buckets[rk] = []
                region_order.append(rk)
            region_buckets[rk].append(t)

        # If there are few tiny docs overall (<= eff_conc) and no normal batches, keep them separate for parallelism
        if eff_conc > 1 and len(tiny_tasks) <= eff_conc and not batches:
            for t in tiny_tasks:
                batch_id += 1
                batches.append(
                    EpochBatch(
                        batch_id=batch_id,
                        doc_id=t.doc.doc_id,
                        is_tiny_shared=False,
                        chunks=[t],
                        start_chunk_index=t.chunk_index,
                        end_chunk_index=t.chunk_index,
                        event_group=t.event_group,
                        map_region=t.map_region,
                        pool="small",
                    )
                )
        else:
            eff_pairs = list(glossary_pairs or [])
            for rk in region_order:
                bucket_tasks = region_buckets[rk]
                per_batch_cap = tiny_epoch_max_chunks
                if eff_conc > 1 and len(region_order) == 1 and len(bucket_tasks) > eff_conc:
                    per_batch_cap = min(
                        tiny_epoch_max_chunks,
                        max(2, (len(bucket_tasks) + eff_conc - 1) // eff_conc),
                    )
                cur_tiny: List[ChunkTask] = []
                cur_chars = 0
                cur_hits: set[str] = set()
                for t in bucket_tasks:
                    t_hits = (
                        _count_direct_glossary_hits("\n".join(u.source for u in t.units), eff_pairs)
                        if eff_pairs and max_direct_terms > 0
                        else set()
                    )
                    glossary_overflow = bool(
                        cur_tiny
                        and eff_pairs
                        and max_direct_terms > 0
                        and len(cur_hits | t_hits) > max_direct_terms
                    )
                    if cur_tiny and (
                        cur_chars + t.char_count > tiny_epoch_max_chars
                        or len(cur_tiny) >= per_batch_cap
                        or glossary_overflow
                    ):
                        batch_id += 1
                        is_shared = len(cur_tiny) > 1 or bool(cur_tiny[0].event_group)
                        batches.append(
                            EpochBatch(
                                batch_id=batch_id,
                                doc_id="__tiny_shared__" if is_shared else cur_tiny[0].doc.doc_id,
                                is_tiny_shared=is_shared,
                                chunks=cur_tiny,
                                start_chunk_index=0 if is_shared else cur_tiny[0].chunk_index,
                                end_chunk_index=0 if is_shared else cur_tiny[0].chunk_index,
                                map_region=rk,
                                pool="small",
                            )
                        )
                        cur_tiny = []
                        cur_chars = 0
                        cur_hits = set()
                    cur_tiny.append(t)
                    cur_chars += t.char_count
                    cur_hits |= t_hits
                if cur_tiny:
                    batch_id += 1
                    is_shared = len(cur_tiny) > 1 or bool(cur_tiny[0].event_group)
                    batches.append(
                        EpochBatch(
                            batch_id=batch_id,
                            doc_id="__tiny_shared__" if is_shared else cur_tiny[0].doc.doc_id,
                            is_tiny_shared=is_shared,
                            chunks=cur_tiny,
                            start_chunk_index=0 if is_shared else cur_tiny[0].chunk_index,
                            end_chunk_index=0 if is_shared else cur_tiny[0].chunk_index,
                            map_region=rk,
                            pool="small",
                        )
                    )

    return batches


def _assign_batches_to_lanes(batches: List[EpochBatch], concurrency: int) -> List[List[EpochBatch]]:
    """Assign EpochBatches into contiguous lane slices to preserve document flow per lane."""
    if not batches:
        return []
    num_lanes = max(1, min(int(concurrency or 1), len(batches)))
    if num_lanes == 1:
        return [batches]

    lanes: List[List[EpochBatch]] = []
    n = len(batches)
    base = n // num_lanes
    rem = n % num_lanes
    idx = 0
    for lane_idx in range(num_lanes):
        size = base + (1 if lane_idx < rem else 0)
        lanes.append(batches[idx : idx + size])
        idx += size
    return [ln for ln in lanes if ln]


# ---------------------------------------------------------------------------
# Prompt Builders (Layer 0 / Layer 1 / Layer 2)
# ---------------------------------------------------------------------------

def build_layer0_prefix_messages(
    *,
    doc_kind: str,
    target_lang: str,
    token_profile: str = "",
    style_guide_text: str = "",
    has_glossary: bool = False,
    pilot_source_block: str = "",
    pilot_target_block: str = "",
    exemplar_text: str = "",
) -> List[Dict[str, str]]:
    """
    Build the immutable Layer 0 shared prefix messages (`system` + optional Lead Pilot few-shot pair).
    Byte-identical across all lanes and epochs for maximum KV-cache fork hits.

    Strictly separates Database vs Script prefixes:
      - `database`: strips Galgame prose/H-scene/NPC quirks, enforces concise RPG UI rules.
      - `script`: cleans Plan A placeholders & empty headings, and appends VX Ace/RPG formatting
        guardrails (no auto-closing half-open `「` quotes, <=24 fullwidth chars/line) when RPG.
    """
    sys_lines = [
        f"你是一名专业游戏本地化译者，请将下方带锚点的游戏文本精准翻译为{target_lang}。",
        "必须严格遵守以下硬性规则：",
        "1. 严禁删改、合并、拆分或重排任何 `[#xxxx]` 锚点行；译文必须保留完全一致的锚点编号。",
        "2. 说话人前缀 `【...】` 或字段前缀 `[field]` 保持原格式位于译文前（说话人名可按术语表统一）。",
        "3. 严禁修改、删除或翻译任何游戏控制符与占位符（如 `\\V[n]`、`\\N[n]`、`\\C[n]`、`\\I[n]`、`%1`、`{0}`、`<color=...>`、`</color>`、`\\n` 等）。",
        "4. 直接输出翻译后的锚点文本，不要附加任何解释、前言或 Markdown 代码块包裹。",
    ]
    if doc_kind == "database":
        sys_lines.append(
            "5. 【RPG 数据库/UI 铁律】当前为游戏数据库词条（角色名/职业/道具/技能/敌人/状态/菜单），"
            "译文须简洁精炼、贴合界面显示长度、全作术语严格统一，避免冗长书面语。"
        )
    elif token_profile in ("rpg", "rpgmaker"):
        sys_lines.append(
            "5. 【RPG 对话框排版铁律】① 若原文台词只有开头左引号 `「` 或 `『` 而无结尾闭合引号，严禁擅自补全闭合引号；"
            "② 多行台词须尽量保持与原文一致的换行结构与全角缩进，单行尽量不超过 24 个全角字符，避免游戏对话框溢出。"
        )
    if has_glossary:
        sys_lines.append(
            "6. 【术语唯一权威】若本纪元头部提供的【本纪元命中术语表（含 1-hop 连锁关联词条）】与上方规范正文存在译名差异，一律以该动态术语表为最高权威。"
        )
    if style_guide_text.strip():
        if doc_kind == "database":
            eff_guide = build_database_style_guide(style_guide_text.strip())
        else:
            eff_guide = clean_style_guide_for_prompt(style_guide_text.strip(), fold_tables=has_glossary)
        if eff_guide:
            guide_title = (
                "【数据库本地化背景规范（仅保留世界观与基调）】"
                if doc_kind == "database"
                else "【权威翻译规范（全局规范 + 作品规范，必须严格遵守）】"
            )
            sys_lines.append(f"\n{guide_title}\n" + eff_guide)

    if exemplar_text.strip() and not (pilot_source_block.strip() and pilot_target_block.strip()):
        sys_lines.append(
            "\n【领航模型标杆译文范例（请严格对齐此文风、称谓与标点习惯）】\n" + exemplar_text.strip()
        )

    messages: List[Dict[str, str]] = [{"role": "system", "content": "\n".join(sys_lines)}]

    if pilot_source_block.strip() and pilot_target_block.strip():
        messages.append(
            {
                "role": "user",
                "content": (
                    "【领航标杆范例原文（请严格对齐下方答复的文风、称谓与标点习惯）】\n"
                    "【待翻译锚点文本】\n"
                    + pilot_source_block.strip()
                ),
            }
        )
        messages.append({"role": "assistant", "content": pilot_target_block.strip()})

    return messages


def _format_chunk_anchored_block(task: ChunkTask) -> str:
    chunk_doc = DocumentIR(
        doc_id=task.doc.doc_id,
        doc_kind=task.doc.doc_kind,
        rel_txt_path=task.doc.rel_txt_path,
        source_file=task.doc.source_file,
        encoding=task.doc.encoding,
        token_profile=task.doc.token_profile,
        units=task.units,
    )
    return format_anchored_text(chunk_doc, include_header=False)


def _extract_predecessor_seam(
    task: ChunkTask,
    all_tasks_by_key: Dict[str, ChunkTask],
    checkpoint: FlywheelCheckpoint,
    tail_lines: int = DEFAULT_SEAM_TAIL_LINES,
) -> str:
    """
    Build cold-start seam context from immediately preceding chunk (`chunk_index - 1`):
    prefer translated lines if already done; fall back to source lines otherwise.
    Strictly returns empty across different `event_group` boundaries (e.g. CommonEvents).
    """
    if task.chunk_index <= 1:
        return ""
    prev_key = make_chunk_key(task.doc.doc_id, task.chunk_index - 1)
    prev_task = all_tasks_by_key.get(prev_key)
    if prev_task is None or not prev_task.units:
        return ""
    if (task.event_group or "") != (prev_task.event_group or ""):
        return ""

    prev_tr = checkpoint.get_chunk_translations(prev_key)
    tail_units = prev_task.units[-tail_lines:]
    lines: List[str] = []
    for u in tail_units:
        spk = f"【{u.speaker}】" if u.speaker else (f"[{u.field_name}]" if u.field_name else "")
        txt = prev_tr.get(u.uid) or u.source
        lines.append(f"{spk}{txt}")
    return "\n".join(lines)


def _story_state_scope(doc_id: str, event_group: str = "") -> str:
    """Scope story_state per CommonEvent when event_group is set so unrelated events never share memory."""
    return f"{doc_id}::{event_group}" if event_group else doc_id


# ---------------------------------------------------------------------------
# Flywheel Executor
# ---------------------------------------------------------------------------

class FlywheelExecutor:
    """
    Multi-lane KV-Cache Flywheel Executor with:
      - Layer 0 immutable prefix + Lane 1 warmup fork (`warmup_event`)
      - Single Epoch-level 1-hop chained terminology pre-scan (80 direct + 35 chained)
      - Pure-append `epoch_history` + seal-on-error invariant
      - Timeline `story_state` (`up_to_chunk_index < start_idx`) + tail-5-lines seam
      - Bidirectional abnormal routing (Main fail -> Lead; Refusal -> alternate model)
      - Cooperative `pause_event` & atomic per-chunk checkpointing
    """

    def __init__(
        self,
        workspace: GameWorkspace,
        *,
        primary_chat_fn: ChatFn,
        fallback_chat_fn: Optional[ChatFn] = None,
        primary_model_name: str = "main",
        fallback_model_name: str = "lead",
        target_lang: str = "简体中文",
        doc_kind: str = "script",
        token_profile: str = "",
        style_guide_text: str = "",
        glossary_pairs: Optional[List[Tuple[str, str]]] = None,
        term_graph: Optional[Dict[str, Any]] = None,
        pilot_source_block: str = "",
        pilot_target_block: str = "",
        exemplar_text: str = "",
        concurrency: int = 1,
        enable_dual_pool: bool = False,
        epoch_max_chars: int = DEFAULT_EPOCH_MAX_CHARS,
        epoch_max_chunks: int = DEFAULT_EPOCH_MAX_CHUNKS,
        tiny_doc_threshold_chars: int = DEFAULT_TINY_DOC_THRESHOLD_CHARS,
        tiny_epoch_max_chars: int = DEFAULT_TINY_EPOCH_MAX_CHARS,
        allow_tiny_shared: bool = True,
        enable_story_summary: bool = True,
        max_direct_terms: int = EPOCH_MAX_DIRECT_TERMS,
        max_chained_terms: int = EPOCH_MAX_CHAINED_TERMS,
        resume: bool = True,
        pause_event: Optional[threading.Event] = None,
        checkpoint: Optional[FlywheelCheckpoint] = None,
        on_chunk_done: Optional[Callable[[ChunkTask, Dict[str, str]], None]] = None,
        on_doc_complete: Optional[Callable[[DocumentIR, Dict[str, str]], None]] = None,
        progress_cb: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.workspace = workspace
        self.primary_chat_fn = primary_chat_fn
        self.fallback_chat_fn = fallback_chat_fn if (fallback_chat_fn is not primary_chat_fn) else None
        self.primary_model_name = primary_model_name
        self.fallback_model_name = fallback_model_name
        self.target_lang = target_lang
        self.doc_kind = doc_kind
        self.token_profile = token_profile
        self.style_guide_text = style_guide_text
        self.glossary_pairs = list(glossary_pairs or [])
        self.term_graph = term_graph
        self.pilot_source_block = pilot_source_block
        self.pilot_target_block = pilot_target_block
        self.exemplar_text = exemplar_text
        self.concurrency = max(1, int(concurrency or 1))
        self.enable_dual_pool = bool(enable_dual_pool)
        self.epoch_max_chars = epoch_max_chars
        self.epoch_max_chunks = epoch_max_chunks
        self.tiny_doc_threshold_chars = tiny_doc_threshold_chars
        self.tiny_epoch_max_chars = tiny_epoch_max_chars
        self.allow_tiny_shared = allow_tiny_shared
        self.enable_story_summary = enable_story_summary and (doc_kind != "database")
        self.max_direct_terms = max_direct_terms
        self.max_chained_terms = max_chained_terms
        self.resume = resume
        self.pause_event = pause_event
        self.checkpoint = checkpoint or FlywheelCheckpoint.load(workspace)
        self.on_chunk_done = on_chunk_done
        self.on_doc_complete = on_doc_complete
        self.progress_cb = progress_cb
        self._glossary_lock = threading.Lock()
        self._result_lock = threading.Lock()

    def update_glossary_pairs(self, pairs: List[Tuple[str, str]]) -> None:
        """Thread-safely update glossary pairs (used by Stage 1 rolling database lock-in)."""
        with self._glossary_lock:
            self.glossary_pairs = list(pairs)

    def _is_paused(self) -> bool:
        return bool(self.pause_event is not None and self.pause_event.is_set())

    def _build_epoch_header(
        self,
        remaining_chunks: List[ChunkTask],
        *,
        is_tiny_shared: bool,
        all_tasks_by_key: Dict[str, ChunkTask],
    ) -> str:
        """Construct Layer 1 Epoch header: single 1-hop pre-scan + timeline story_state + predecessor seam."""
        first = remaining_chunks[0]
        parts: List[str] = []

        # 1. Timeline story_state (strictly < first.chunk_index, scoped per event_group if set)
        #    & predecessor seam (only for normal script docs, never across event_group boundaries)
        if not is_tiny_shared and first.doc.doc_kind != "database" and first.chunk_index > 1:
            scope_id = _story_state_scope(first.doc.doc_id, first.event_group)
            st = self.checkpoint.get_latest_story_state_before(scope_id, first.chunk_index)
            if st and st.get("summary"):
                parts.append(
                    f"【前情剧情记忆（截至块 #{st['up_to_chunk_index']}，仅作上下文参考）】\n"
                    + str(st["summary"]).strip()
                )
            seam = _extract_predecessor_seam(first, all_tasks_by_key, self.checkpoint)
            if seam:
                parts.append(
                    "【前文衔接参考（紧邻前块末尾，仅作语气与称谓衔接，切勿重复翻译）】\n" + seam
                )

        # 2. Single Epoch-level 1-hop chained glossary pre-scan across all chunks in this epoch
        with self._glossary_lock:
            cur_pairs = list(self.glossary_pairs)
        if cur_pairs:
            haystack = "\n".join(u.source for c in remaining_chunks for u in c.units)
            matched_items = match_terms_with_chain(
                haystack,
                cur_pairs,
                self.term_graph,
                max_direct=self.max_direct_terms,
                max_chained=self.max_chained_terms,
            )
            if matched_items:
                parts.append(
                    "【本纪元命中术语表（含 1-hop 连锁关联词条，请严格遵守）】\n"
                    + "\n".join(format_matched_terms(matched_items))
                )

        return "\n\n".join(parts)

    def _translate_turn_with_routing(
        self,
        task: ChunkTask,
        prefix_messages: List[Dict[str, str]],
        epoch_history: List[Dict[str, str]],
        user_content: str,
    ) -> Tuple[bool, Dict[str, str], str, str, str, Dict[str, int]]:
        """
        Execute one flywheel turn with validation retries & bidirectional abnormal routing:
          - Primary validation fail -> retry with error hint -> route to fallback model
          - Refusal detected (`is_likely_refusal`) -> immediately route to alternate model
        Returns `(ok, cleaned_map, clean_assistant_text, used_model_name, error_msg, usage)`.
        """
        chunk_doc = DocumentIR(
            doc_id=task.doc.doc_id,
            doc_kind=task.doc.doc_kind,
            rel_txt_path=task.doc.rel_txt_path,
            source_file=task.doc.source_file,
            encoding=task.doc.encoding,
            token_profile=task.doc.token_profile,
            units=task.units,
        )

        last_errors: List[ValidationIssue] = []
        last_exc: Optional[str] = None
        primary_refused = False
        agg_usage = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        def _add_usage(u: Dict[str, int]) -> None:
            for k in ("prompt_tokens", "cached_tokens", "completion_tokens", "total_tokens"):
                agg_usage[k] += int(u.get(k) or 0)

        for attempt in range(MAX_CHUNK_RETRIES + 1):
            retry_note = ""
            if attempt > 0 and last_errors:
                err_summary = "; ".join(f"[#{e.uid or '?'}] {e.message}" for e in last_errors[:6])
                retry_note = f"\n\n【上次输出校验失败，请严格修正以下问题后重新完整输出本块】\n{err_summary}"
            msgs = list(prefix_messages) + list(epoch_history) + [
                {"role": "user", "content": user_content + retry_note}
            ]
            try:
                consume_last_call_usage()
                raw_out = self.primary_chat_fn(msgs)
                _add_usage(consume_last_call_usage())
                if is_likely_refusal(raw_out):
                    primary_refused = True
                    last_exc = "主用模型触发内容审查拒答"
                    break
                cleaned_out = _strip_markdown_fence(raw_out)
                issues, cleaned_map = validate_document(
                    chunk_doc, cleaned_out, target_encoding=task.target_encoding
                )
                errs = [i for i in issues if i.severity == "error"]
                if not errs:
                    return True, cleaned_map, cleaned_out, self.primary_model_name, "", agg_usage
                last_errors = errs
                last_exc = None
            except Exception as exc:
                last_exc = str(exc)

        # Bidirectional fallback routing
        if self.fallback_chat_fn is not None:
            try:
                if primary_refused:
                    note = "\n\n【前序模型触发审查拒答，请由备用模型忠实完整地翻译下方锚点文本，严禁省略或篡改】"
                else:
                    err_summary = last_exc or "; ".join(f"[#{e.uid or '?'}] {e.message}" for e in last_errors[:6])
                    note = f"\n\n【前序模型输出校验未通过（{err_summary}），请由兜底模型严格按锚点与控制符完整输出】"
                # Send clean Layer 0 + current user turn (without potentially broken history) or with epoch_history
                msgs = list(prefix_messages) + list(epoch_history) + [
                    {"role": "user", "content": user_content + note}
                ]
                consume_last_call_usage()
                raw_out = self.fallback_chat_fn(msgs)
                _add_usage(consume_last_call_usage())
                if is_likely_refusal(raw_out):
                    last_exc = "兜底模型同样触发内容审查拒答"
                else:
                    cleaned_out = _strip_markdown_fence(raw_out)
                    issues, cleaned_map = validate_document(
                        chunk_doc, cleaned_out, target_encoding=task.target_encoding
                    )
                    errs = [i for i in issues if i.severity == "error"]
                    if not errs:
                        return True, cleaned_map, cleaned_out, self.fallback_model_name, "", agg_usage
                    last_errors = errs
                    last_exc = None
            except Exception as exc:
                last_exc = str(exc)

        err_msg = last_exc or "; ".join(e.message for e in last_errors[:5])
        return False, {}, "", "", err_msg, agg_usage

    def _summarize_epoch_fail_open(
        self,
        doc_id: str,
        up_to_chunk_index: int,
        prefix_messages: List[Dict[str, str]],
        epoch_history: List[Dict[str, str]],
    ) -> None:
        """Fail-open lightweight plot summary at the end of a completed normal script Epoch."""
        if not self.enable_story_summary or not epoch_history:
            return
        try:
            summary_prompt = (
                "请用不超过 200 字的简体中文，简要总结以上已翻译片段的核心剧情进展、出场角色关系变化与关键新专名"
                "（直接输出纯文本摘要，不要输出任何锚点编号或 Markdown 标题）。"
            )
            msgs = list(prefix_messages) + list(epoch_history) + [{"role": "user", "content": summary_prompt}]
            raw = self.primary_chat_fn(msgs)
            cleaned = _strip_markdown_fence(raw).strip()
            if cleaned and not is_likely_refusal(cleaned):
                self.checkpoint.add_story_state(doc_id, up_to_chunk_index, cleaned[:400])
        except Exception:
            # Strictly fail-open: never block main pipeline on summary failure
            return

    def run(self, all_tasks: List[ChunkTask]) -> FlywheelResult:
        """Execute all provided ChunkTasks using the multi-lane KV-cache flywheel."""
        res = FlywheelResult()
        if not all_tasks:
            return res

        self.checkpoint.register_chunks(all_tasks, reset_stale_running=True)
        all_tasks_by_key: Dict[str, ChunkTask] = {t.chunk_key: t for t in all_tasks}

        # Group tasks by doc_id to track per-doc completion
        doc_by_id: Dict[str, DocumentIR] = {}
        doc_total_chunks: Dict[str, int] = {}
        for t in all_tasks:
            doc_by_id[t.doc.doc_id] = t.doc
            doc_total_chunks[t.doc.doc_id] = doc_total_chunks.get(t.doc.doc_id, 0) + 1

        pending_tasks: List[ChunkTask] = []
        for t in all_tasks:
            status = self.checkpoint.get_chunk_status(t.chunk_key)
            if self.resume and status in ("done", "pilot"):
                res.skipped_chunks += 1
            else:
                pending_tasks.append(t)

        # Flush already-completed docs from checkpoint if needed
        flushed_docs: set[str] = set()

        def _check_and_flush_doc(doc_id: str) -> None:
            with self._result_lock:
                if doc_id in flushed_docs:
                    return
                doc_tasks = [t for t in all_tasks if t.doc.doc_id == doc_id]
                if not all(self.checkpoint.get_chunk_status(t.chunk_key) in ("done", "pilot") for t in doc_tasks):
                    return
                merged = self.checkpoint.get_doc_translations(doc_id)
                res.doc_translations[doc_id] = merged
                res.completed_doc_ids.append(doc_id)
                flushed_docs.add(doc_id)
            if self.on_doc_complete is not None:
                self.on_doc_complete(doc_by_id[doc_id], merged)

        for did in list(doc_by_id.keys()):
            _check_and_flush_doc(did)

        if not pending_tasks:
            return res

        with self._glossary_lock:
            cur_pairs_for_plan = list(self.glossary_pairs)
        batches = build_epoch_batches(
            pending_tasks,
            concurrency=self.concurrency,
            epoch_max_chars=self.epoch_max_chars,
            epoch_max_chunks=self.epoch_max_chunks,
            tiny_doc_threshold_chars=self.tiny_doc_threshold_chars,
            tiny_epoch_max_chars=self.tiny_epoch_max_chars,
            allow_tiny_shared=self.allow_tiny_shared,
            glossary_pairs=cur_pairs_for_plan,
            max_direct_terms=self.max_direct_terms,
        )

        # Build immutable Layer 0 shared prefix ONCE across all lanes
        has_glossary = bool(cur_pairs_for_plan)
        eff_token_profile = self.token_profile or (all_tasks[0].doc.token_profile if all_tasks else "")
        prefix_messages = build_layer0_prefix_messages(
            doc_kind=self.doc_kind,
            target_lang=self.target_lang,
            token_profile=eff_token_profile,
            style_guide_text=self.style_guide_text,
            has_glossary=has_glossary,
            pilot_source_block=self.pilot_source_block,
            pilot_target_block=self.pilot_target_block,
            exemplar_text=self.exemplar_text,
        )

        def _execute_batch(
            lane_id: int,
            batch: EpochBatch,
            *,
            lane_label: str,
            on_first_turn_done: Optional[Callable[[], None]] = None,
        ) -> bool:
            """Execute a single atomic EpochBatch. Returns False if paused early."""
            epoch_history: List[Dict[str, str]] = []
            need_epoch_header = True
            chunks = batch.chunks
            last_done_idx = 0
            done_in_epoch = 0

            for idx, task in enumerate(chunks):
                if self._is_paused():
                    with self._result_lock:
                        res.paused = True
                    return False

                self.checkpoint.mark_running(task.chunk_key, lane_id=lane_id, epoch_id=batch.batch_id)
                if self.progress_cb:
                    self.progress_cb(
                        "translating" if self.doc_kind != "database" else "translating_database",
                        f"[{lane_label}/纪元{batch.batch_id}] {task.doc.doc_id}（块 {task.chunk_index}/{task.chunk_total}，共 {len(task.units)} 条）",
                    )

                chunk_block = _format_chunk_anchored_block(task)
                user_parts: List[str] = []

                if need_epoch_header:
                    header = self._build_epoch_header(
                        chunks[idx:],
                        is_tiny_shared=batch.is_tiny_shared,
                        all_tasks_by_key=all_tasks_by_key,
                    )
                    if header:
                        user_parts.append(header)
                    need_epoch_header = False

                if batch.is_tiny_shared:
                    scene_label = (
                        f"{task.doc.doc_id} · {task.event_group}"
                        if task.event_group
                        else f"{task.doc.doc_id}（{task.doc.rel_txt_path}）"
                    )
                    user_parts.append(f"【场景切换：{scene_label}】")

                user_parts.append("【待翻译锚点文本】\n" + chunk_block)
                user_content = "\n\n".join(user_parts)

                try:
                    ok, cleaned_map, cleaned_out, used_model, err_msg, turn_usage = (
                        self._translate_turn_with_routing(
                            task, prefix_messages, epoch_history, user_content
                        )
                    )
                finally:
                    if on_first_turn_done is not None:
                        on_first_turn_done()
                        on_first_turn_done = None

                if ok:
                    self.checkpoint.mark_done(
                        task.chunk_key,
                        cleaned_map,
                        lane_id=lane_id,
                        epoch_id=batch.batch_id,
                        model=used_model,
                        usage=turn_usage,
                        preserve_manual=True,
                    )
                    # Pure append to Layer 2 epoch_history (never mutate prior turns)
                    epoch_history.append({"role": "user", "content": user_content})
                    epoch_history.append({"role": "assistant", "content": cleaned_out})
                    last_done_idx = task.chunk_index
                    done_in_epoch += 1

                    with self._result_lock:
                        res.completed_chunks += 1
                    if self.on_chunk_done is not None:
                        self.on_chunk_done(task, cleaned_map)
                    _check_and_flush_doc(task.doc.doc_id)
                else:
                    self.checkpoint.mark_abnormal(
                        task.chunk_key, err_msg, lane_id=lane_id, epoch_id=batch.batch_id
                    )
                    with self._result_lock:
                        res.abnormal_chunks.append(
                            {
                                "doc_id": task.doc.doc_id,
                                "rel_txt_path": task.doc.rel_txt_path,
                                "chunk_key": task.chunk_key,
                                "chunk_index": task.chunk_index,
                                "chunk_total": task.chunk_total,
                                "uids": [u.uid for u in task.units],
                                "error": err_msg,
                            }
                        )
                    # Seal-on-error invariant: immediately seal & reset epoch_history
                    # so chunk k+1 NEVER appends onto k-1 across a missing/failed hole!
                    if done_in_epoch >= 1 and not batch.is_tiny_shared and last_done_idx > 0:
                        self._summarize_epoch_fail_open(
                            _story_state_scope(task.doc.doc_id, task.event_group),
                            last_done_idx,
                            prefix_messages,
                            epoch_history,
                        )
                    epoch_history = []
                    need_epoch_header = True
                    done_in_epoch = 0

            # End of normal script epoch: fail-open story summary for subsequent epochs/resumes
            # Only summarize if more chunks exist within the SAME doc/event_group!
            if (
                done_in_epoch >= 1
                and not batch.is_tiny_shared
                and last_done_idx > 0
                and last_done_idx < chunks[-1].chunk_total
                and not self._is_paused()
            ):
                has_more_in_group = True
                if batch.event_group:
                    next_key = make_chunk_key(batch.doc_id, last_done_idx + 1)
                    nxt = all_tasks_by_key.get(next_key)
                    has_more_in_group = bool(nxt and nxt.event_group == batch.event_group)
                if has_more_in_group:
                    self._summarize_epoch_fail_open(
                        _story_state_scope(batch.doc_id, batch.event_group),
                        last_done_idx,
                        prefix_messages,
                        epoch_history,
                    )
            return True

        if self.enable_dual_pool:
            # Dual-Pool Dynamic Work-Stealing Scheduler (total N in 1..16; UI tiers 2 / 6 / 10 / 16)
            large_q: deque[EpochBatch] = deque(b for b in batches if b.pool != "small")
            small_q: deque[EpochBatch] = deque(b for b in batches if b.pool == "small")
            large_lanes, small_lanes = resolve_dual_pool_lanes(
                self.concurrency,
                enable_dual_pool=True,
                large_pending=len(large_q),
                small_pending=len(small_q),
            )
            q_lock = threading.Lock()

            lane_specs: List[Tuple[int, str]] = []
            for idx in range(1, large_lanes + 1):
                lane_specs.append((idx, "large"))
            for idx in range(large_lanes + 1, large_lanes + small_lanes + 1):
                lane_specs.append((idx, "small"))

            # Never spawn more worker threads than total available epochs
            if len(lane_specs) > len(batches):
                # Keep at least 1 large lane (Lane 1 for warmup) and fill remaining up to len(batches)
                kept: List[Tuple[int, str]] = []
                if large_q:
                    kept.extend([s for s in lane_specs if s[1] == "large"][: min(large_lanes, len(large_q))])
                if small_q:
                    kept.extend([s for s in lane_specs if s[1] == "small"][: min(small_lanes, len(small_q))])
                # Fill any remaining slots up to min(len(lane_specs), len(batches)) for work-stealing
                target_workers = min(len(lane_specs), len(batches))
                if len(kept) < target_workers:
                    used_ids = {s[0] for s in kept}
                    for s in lane_specs:
                        if s[0] not in used_ids:
                            kept.append(s)
                            if len(kept) >= target_workers:
                                break
                lane_specs = [(i, role) for i, (_old_id, role) in enumerate(kept, start=1)]

            warmup_event = threading.Event()
            if len(lane_specs) <= 1:
                warmup_event.set()

            def _pop_next_batch(home_pool: str) -> Tuple[Optional[EpochBatch], bool]:
                """Atomically claim one untouched EpochBatch: prefer home pool, else steal from peer pool."""
                with q_lock:
                    if home_pool == "large":
                        if large_q:
                            return large_q.popleft(), False
                        if small_q:
                            return small_q.popleft(), True
                        return None, False
                    else:
                        if small_q:
                            return small_q.popleft(), False
                        if large_q:
                            return large_q.popleft(), True
                        return None, False

            def _run_dual_pool_lane(lane_id: int, home_pool: str) -> None:
                if lane_id > 1:
                    while not warmup_event.wait(timeout=0.05):
                        if self._is_paused():
                            with self._result_lock:
                                res.paused = True
                            return

                lane1_warmed = (lane_id > 1)
                try:
                    while True:
                        if self._is_paused():
                            with self._result_lock:
                                res.paused = True
                            return
                        batch, stolen = _pop_next_batch(home_pool)
                        if batch is None:
                            return

                        if home_pool == "large":
                            lbl = f"飞轮·大池支援小池·泳道{lane_id}" if stolen else f"飞轮·大池泳道{lane_id}"
                        else:
                            lbl = f"飞轮·小池支援大池·泳道{lane_id}" if stolen else f"飞轮·小池泳道{lane_id}"

                        def _mark_warmed() -> None:
                            nonlocal lane1_warmed
                            if not lane1_warmed:
                                lane1_warmed = True
                                warmup_event.set()

                        ok_cont = _execute_batch(
                            lane_id,
                            batch,
                            lane_label=lbl,
                            on_first_turn_done=_mark_warmed if not lane1_warmed else None,
                        )
                        if not ok_cont:
                            return
                finally:
                    if not lane1_warmed:
                        warmup_event.set()

            if len(lane_specs) == 1:
                _run_dual_pool_lane(lane_specs[0][0], lane_specs[0][1])
            else:
                with ThreadPoolExecutor(max_workers=len(lane_specs)) as pool:
                    futs = [pool.submit(_run_dual_pool_lane, lid, role) for lid, role in lane_specs]
                    for fut in as_completed(futs):
                        fut.result()
        else:
            lanes = _assign_batches_to_lanes(batches, self.concurrency)
            # Warmup-then-Fork synchronization: Lane 1 warms Layer 0 KV cache before Lanes 2..N fire
            warmup_event = threading.Event()
            if len(lanes) <= 1:
                warmup_event.set()

            def _run_lane(lane_id: int, lane_batches: List[EpochBatch]) -> None:
                # Non-primary lanes wait for Lane 1's first chunk to warm the upstream Layer 0 KV cache
                if lane_id > 1:
                    while not warmup_event.wait(timeout=0.05):
                        if self._is_paused():
                            with self._result_lock:
                                res.paused = True
                            return

                lane1_warmed = (lane_id > 1)
                try:
                    for batch in lane_batches:
                        if self._is_paused():
                            with self._result_lock:
                                res.paused = True
                            return

                        def _mark_warmed() -> None:
                            nonlocal lane1_warmed
                            if not lane1_warmed:
                                lane1_warmed = True
                                warmup_event.set()

                        ok_cont = _execute_batch(
                            lane_id,
                            batch,
                            lane_label=f"飞轮·泳道{lane_id}",
                            on_first_turn_done=_mark_warmed if not lane1_warmed else None,
                        )
                        if not ok_cont:
                            return
                finally:
                    if not lane1_warmed:
                        warmup_event.set()

            if len(lanes) == 1:
                _run_lane(1, lanes[0])
            else:
                with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
                    futs = [pool.submit(_run_lane, lane_id, lb) for lane_id, lb in enumerate(lanes, start=1)]
                    for fut in as_completed(futs):
                        fut.result()

        # Final sweep: collect partial translations for any doc with abnormal chunks so caller can still write fallback if desired
        for did in doc_by_id:
            if did not in res.doc_translations:
                res.doc_translations[did] = self.checkpoint.get_doc_translations(did)

        res.usage_stats = dict(self.checkpoint.data.get("cache_stats") or {})
        return res
