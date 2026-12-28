"""Safe patch deployment with automatic 06_game_backup/ snapshots and one-click rollback."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .workspace import GameWorkspace

DIR_GAME_BACKUP = "06_game_backup"
BACKUP_MANIFEST_NAME = "backup_manifest.json"


def _now_stamp() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S_%f")[:20]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class DeployResult:
    ok: bool
    backup_id: str
    backup_dir: str
    target_game_dir: str
    deployed_files: List[str] = field(default_factory=list)
    backed_up_files: List[str] = field(default_factory=list)
    added_files: List[str] = field(default_factory=list)
    disabled_archives: List[str] = field(default_factory=list)
    unpacked_archive_count: int = 0
    dry_run: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "backup_id": self.backup_id,
            "backup_dir": self.backup_dir,
            "target_game_dir": self.target_game_dir,
            "deployed_files": self.deployed_files,
            "backed_up_files": self.backed_up_files,
            "added_files": self.added_files,
            "disabled_archives": self.disabled_archives,
            "unpacked_archive_count": self.unpacked_archive_count,
            "dry_run": self.dry_run,
        }


def backup_root_dir(workspace: GameWorkspace) -> Path:
    return workspace.root / DIR_GAME_BACKUP


def list_patch_files(workspace: GameWorkspace) -> List[Path]:
    """Return all patch files under 05_patch_output/ (sorted relative paths)."""
    patch_root = workspace.patch_output_dir
    if not patch_root.is_dir():
        return []
    files = [p for p in patch_root.rglob("*") if p.is_file()]
    files.sort(key=lambda p: str(p.relative_to(patch_root)).lower())
    return files


def deploy_patch(
    workspace: GameWorkspace,
    target_game_dir: Optional[Path | str] = None,
    dry_run: bool = False,
) -> DeployResult:
    """
    Copy files from <workspace>/05_patch_output/ into target_game_dir.
    Before overwriting any existing file, save a clean copy into
    <workspace>/06_game_backup/<backup_id>/files/ along with backup_manifest.json.
    """
    manifest = workspace.load_manifest()
    dest_root = Path(target_game_dir).resolve() if target_game_dir else Path(manifest.game_dir).resolve()
    if not dest_root.is_dir():
        raise FileNotFoundError(f"目标游戏目录不存在：{dest_root}")

    patch_root = workspace.patch_output_dir
    patch_files = list_patch_files(workspace)
    if not patch_files:
        raise FileNotFoundError(f"补丁输出目录为空，请先执行 inject：{patch_root}")

    backup_id = _now_stamp()
    b_dir = backup_root_dir(workspace) / backup_id
    b_files_dir = b_dir / "files"

    deployed: List[str] = []
    backed_up: List[str] = []
    added: List[str] = []
    renamed_archives: List[Dict[str, str]] = []
    unpacked_archive_files: List[str] = []

    if not dry_run:
        b_files_dir.mkdir(parents=True, exist_ok=True)

    # RGSS3 (RPG Maker VX Ace) prioritizes Game.rgss3a over loose Data/*.rvdata2.
    # If Game.rgss3a is present alongside .rvdata2 patches, unpack any missing files
    # (Data/Scripts.rvdata2, Graphics/*, etc.) and rename Game.rgss3a -> Game.rgss3a.gameloc_bak
    # so the engine reads our loose translated Data/*.rvdata2 immediately.
    rgss3a_path = dest_root / "Game.rgss3a"
    has_rvdata2_patch = any(p.suffix.lower() == ".rvdata2" for p in patch_files)
    if rgss3a_path.is_file() and has_rvdata2_patch:
        from adapters.rpg.rgss3a import is_rgss3a_file, unpack_rgss3a

        if is_rgss3a_file(rgss3a_path):
            bak_name = "Game.rgss3a.gameloc_bak"
            bak_path = dest_root / bak_name
            if bak_path.exists():
                bak_name = f"Game.rgss3a.gameloc_bak_{backup_id}"
                bak_path = dest_root / bak_name

            if not dry_run:
                written_arc = unpack_rgss3a(
                    rgss3a_path,
                    dest_root,
                    predicate=lambda ent: not (dest_root / Path(ent.name)).exists(),
                )
                for wp in written_arc:
                    try:
                        unpacked_archive_files.append(wp.relative_to(dest_root).as_posix())
                    except ValueError:
                        pass
                rgss3a_path.rename(bak_path)

            renamed_archives.append({"original": "Game.rgss3a", "backup": bak_name})

    for src in patch_files:
        rel = src.relative_to(patch_root)
        rel_posix = rel.as_posix()
        dst = dest_root / rel

        if dst.is_file():
            backed_up.append(rel_posix)
            if not dry_run:
                b_dst = b_files_dir / rel
                b_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, b_dst)
        else:
            added.append(rel_posix)

        deployed.append(rel_posix)
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    if not dry_run:
        record = {
            "backup_id": backup_id,
            "created_at": _now_iso(),
            "adapter_name": manifest.adapter_name,
            "target_game_dir": str(dest_root),
            "deployed_files": deployed,
            "backed_up_files": backed_up,
            "added_files": added,
            "renamed_archives": renamed_archives,
            "unpacked_archive_files": unpacked_archive_files,
            "rolled_back": False,
        }
        (b_dir / BACKUP_MANIFEST_NAME).write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return DeployResult(
        ok=True,
        backup_id=backup_id,
        backup_dir=str(b_dir),
        target_game_dir=str(dest_root),
        deployed_files=deployed,
        backed_up_files=backed_up,
        added_files=added,
        disabled_archives=[item["original"] for item in renamed_archives],
        unpacked_archive_count=len(unpacked_archive_files),
        dry_run=dry_run,
    )


def list_backups(workspace: GameWorkspace) -> List[Dict[str, Any]]:
    """Return deployment backup snapshots sorted newest-first."""
    b_root = backup_root_dir(workspace)
    if not b_root.is_dir():
        return []
    records: List[Dict[str, Any]] = []
    for child in sorted(b_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not child.is_dir():
            continue
        mf = child / BACKUP_MANIFEST_NAME
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data["backup_dir"] = str(child)
                records.append(data)
        except Exception:
            continue
    return records


def delete_backup(workspace: GameWorkspace, backup_id: str) -> Dict[str, Any]:
    """
    Delete a historical deployment backup snapshot under 06_game_backup/.
    The initial (oldest) original backup and the latest (current) backup are protected
    and cannot be deleted.
    """
    bid = str(backup_id or "").strip()
    if not bid:
        raise ValueError("未指定要删除的备份 ID")

    backups = list_backups(workspace)
    if not backups:
        raise FileNotFoundError(f"未找到任何部署备份：{backup_root_dir(workspace)}")

    target_rec: Optional[Dict[str, Any]] = None
    for rec in backups:
        if rec.get("backup_id") == bid:
            target_rec = rec
            break
    if target_rec is None:
        raise FileNotFoundError(f"未找到指定备份 ID：{bid}")

    latest_id = backups[0].get("backup_id")
    initial_id = backups[-1].get("backup_id")
    if bid == initial_id:
        raise ValueError("最开始的原始备份受保护，不允许删除")
    if bid == latest_id:
        raise ValueError("当前最新一次备份受保护，不允许删除")

    b_root = backup_root_dir(workspace).resolve()
    target_dir = Path(target_rec["backup_dir"]).resolve()
    if target_dir.parent != b_root or not target_dir.is_dir():
        raise ValueError(f"非法备份路径，拒绝删除：{target_dir}")

    shutil.rmtree(target_dir)
    return {
        "ok": True,
        "deleted_backup_id": bid,
        "remaining_count": len(backups) - 1,
    }


def rollback_patch(
    workspace: GameWorkspace,
    backup_id: Optional[str] = None,
    to_initial: bool = False,
) -> Dict[str, Any]:
    """
    Restore overwritten original files from 06_game_backup/<backup_id>/files/
    and remove files newly added during deployment.

    When ``to_initial=True`` (or an explicit ``backup_id`` older than the latest
    snapshot is given), any newer unrolled-back snapshots are also unwound in
    reverse chronological order before applying the target snapshot so no stale
    added files or intermediate overwrites are left behind.
    """
    backups = list_backups(workspace)
    if not backups:
        raise FileNotFoundError(f"未找到可回滚的部署备份：{backup_root_dir(workspace)}")

    target_idx: Optional[int] = None
    if to_initial:
        target_idx = len(backups) - 1
    elif backup_id:
        for idx, rec in enumerate(backups):
            if rec.get("backup_id") == backup_id:
                target_idx = idx
                break
        if target_idx is None:
            raise FileNotFoundError(f"未找到指定备份 ID：{backup_id}")
    else:
        # Prefer the most recent backup that has not been rolled back yet
        for idx, rec in enumerate(backups):
            if not rec.get("rolled_back"):
                target_idx = idx
                break
        if target_idx is None:
            target_idx = 0

    target_rec = backups[target_idx]
    dest_root = Path(target_rec["target_game_dir"])
    if not dest_root.is_dir():
        raise FileNotFoundError(f"目标游戏目录不存在：{dest_root}")

    if to_initial or backup_id:
        chain: List[Dict[str, Any]] = [
            rec for rec in backups[:target_idx] if not rec.get("rolled_back")
        ]
        chain.append(target_rec)
    else:
        chain = [target_rec]

    restored: List[str] = []
    removed: List[str] = []
    restored_archives: List[str] = []
    rolled_back_ids: List[str] = []
    seen_restored = set()
    seen_removed = set()
    seen_archives = set()

    for rec in chain:
        b_dir = Path(rec["backup_dir"])
        b_files_dir = b_dir / "files"
        rec_dest_root = Path(rec["target_game_dir"])
        if not rec_dest_root.is_dir():
            continue

        for rel_posix in rec.get("backed_up_files", []):
            src = b_files_dir / Path(rel_posix)
            dst = rec_dest_root / Path(rel_posix)
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                if rel_posix not in seen_restored:
                    seen_restored.add(rel_posix)
                    restored.append(rel_posix)

        for rel_posix in rec.get("added_files", []):
            dst = rec_dest_root / Path(rel_posix)
            if dst.is_file():
                dst.unlink()
                if rel_posix not in seen_removed:
                    seen_removed.add(rel_posix)
                    removed.append(rel_posix)

        # Clean up files unpacked from Game.rgss3a and restore the original archive
        for rel_posix in rec.get("unpacked_archive_files", []):
            dst = rec_dest_root / Path(rel_posix)
            if dst.is_file():
                dst.unlink()
                if rel_posix not in seen_removed:
                    seen_removed.add(rel_posix)
                    removed.append(rel_posix)

        for arc_rec in rec.get("renamed_archives", []):
            orig_name = str(arc_rec.get("original") or "")
            bak_name = str(arc_rec.get("backup") or "")
            if not orig_name or not bak_name:
                continue
            orig_path = rec_dest_root / orig_name
            bak_path = rec_dest_root / bak_name
            if bak_path.is_file() and not orig_path.exists():
                bak_path.rename(orig_path)
                if orig_name not in seen_archives:
                    seen_archives.add(orig_name)
                    restored_archives.append(orig_name)

        rec["rolled_back"] = True
        rec["rolled_back_at"] = _now_iso()
        mf = b_dir / BACKUP_MANIFEST_NAME
        mf.write_text(
            json.dumps(
                {k: v for k, v in rec.items() if k != "backup_dir"},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        rolled_back_ids.append(str(rec["backup_id"]))

    return {
        "ok": True,
        "backup_id": target_rec["backup_id"],
        "to_initial": bool(to_initial),
        "rolled_back_ids": rolled_back_ids,
        "target_game_dir": str(dest_root),
        "restored_files": restored,
        "removed_files": removed,
        "restored_archives": restored_archives,
    }
