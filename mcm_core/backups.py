"""MCM core module: backups."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

from . import config
from . import ui

def create_unique_backup_dir(backup_root: Path, prefix: str) -> Path:
    """Create a collision-free timestamped directory inside `backup_root`."""
    backup_root.mkdir(parents=True, exist_ok=True)
    safe_prefix = ui.sanitize_filename(prefix, "backup")
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
    base = f"{safe_prefix}_{timestamp}"
    for attempt in range(1, 10000):
        name = base if attempt == 1 else f"{base}_{attempt}"
        candidate = backup_root / name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise OSError(f"Could not create a unique backup folder inside {backup_root}")


def unique_backup_path(backup_dir: Path, filename: str) -> Path:
    """Allocate a non-colliding file/folder path inside `backup_dir`."""
    safe_name = ui.sanitize_filename(filename, "backup_item")
    candidate = backup_dir / safe_name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for attempt in range(2, 10000):
        alt = backup_dir / f"{stem}_{attempt}{suffix}"
        if not alt.exists():
            return alt
    raise OSError(f"Could not allocate unique backup name for {safe_name}")


def cleanup_empty_dir(path: Path | None) -> None:
    """Remove an empty directory without failing an already-completed operation."""
    if not path:
        return
    try:
        if path.exists() and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


def write_backup_manifest(
    backup_dir: Path,
    category: str,
    operation: str,
    target_dir: Path,
    entries: list[dict[str, Any]],
) -> Path | None:
    """Write `mcm_manifest.json` describing replaced, added, and deleted files in a snapshot."""
    if not entries:
        return None
    manifest = {
        "schema": 1,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "category": category,
        "operation": operation,
        "target_dir": str(target_dir),
        "entries": entries,
    }
    mpath = backup_dir / config.BACKUP_MANIFEST_FILENAME
    try:
        mpath.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return mpath
    except OSError:
        return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.stat(os.path.join(root, fname)).st_size
            except OSError:
                pass
    return total


def list_backup_snapshots(backup_root: Path) -> list[dict[str, Any]]:
    """Return all backup snapshots under `backup_root`, newest first, with sizes and manifests."""
    if not backup_root.exists() or not backup_root.is_dir():
        return []
    snapshots: list[dict[str, Any]] = []
    try:
        dirs = [p for p in backup_root.iterdir() if p.is_dir()]
    except OSError:
        return []

    for d in dirs:
        if d.name.startswith("pre_restore_"):
            continue
        mpath = d / config.BACKUP_MANIFEST_FILENAME
        manifest: dict[str, Any] | None = None
        if mpath.is_file():
            try:
                raw = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
                    manifest = raw
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                manifest = None
        entries: list[dict[str, Any]] = manifest["entries"] if manifest else []
        if not manifest:
            # Legacy snapshot fallback: treat every file/folder inside as a backed-up original.
            inferred_cat = d.name.split("_", 1)[0]
            try:
                for child in sorted(d.iterdir(), key=lambda p: p.name.lower()):
                    if child.name == config.BACKUP_MANIFEST_FILENAME:
                        continue
                    entries.append(
                        {
                            "action": "replaced",
                            "original_path": str(backup_root.parent / inferred_cat / child.name),
                            "installed_path": None,
                            "backup_file": child.name,
                        }
                    )
            except OSError:
                pass
        try:
            mtime = d.stat().st_mtime
        except OSError:
            mtime = 0.0
        snapshots.append(
            {
                "name": d.name,
                "path": d,
                "created_at": (manifest or {}).get("created_at", ""),
                "category": (manifest or {}).get("category", d.name.split("_", 1)[0]),
                "operation": (manifest or {}).get("operation", "legacy"),
                "target_dir": (manifest or {}).get("target_dir", ""),
                "entries": entries,
                "size_bytes": _dir_size_bytes(d),
                "has_manifest": manifest is not None,
                "_mtime": mtime,
            }
        )
    snapshots.sort(key=lambda s: (s["created_at"], s["_mtime"], s["name"]), reverse=True)
    return snapshots


def restore_backup_snapshot(
    snapshot: dict[str, Any],
    backup_root: Path,
    entry_indices: list[int] | None = None,
) -> tuple[bool, str, list[str]]:
    """
    Transactionally restore a backup snapshot (whole batch or selected 1-based entries):
      - Removes files that were newly added during that batch (backing them up first!)
      - Restores replaced/deleted originals from `snapshot['path']` (keeping the snapshot intact)
      - Preserves the current state via a `pre_restore_*` safety folder and rolls back EVERYTHING
        if any step fails (including Ctrl+C / SystemExit).
    Returns `(succeeded, summary_message, detail_warnings)`.
    """
    all_entries: list[dict[str, Any]] = list(snapshot.get("entries") or [])
    if not all_entries:
        return False, "Snapshot contains no restorable entries.", []
    if entry_indices is not None:
        selected = [all_entries[i - 1] for i in entry_indices if 1 <= i <= len(all_entries)]
    else:
        selected = all_entries
    if not selected:
        return False, "No valid entries selected to restore.", []

    snap_dir: Path = snapshot["path"]
    snap_resolved = snap_dir.resolve()
    try:
        safety_dir = create_unique_backup_dir(backup_root, "pre_restore")
    except OSError as err:
        return False, f"Could not create safety pre-restore backup folder: {err}", []

    # Undo log: list of (kind, current_path, saved_safety_path)
    undo_ops: list[tuple[str, Path, Path | None]] = []
    warnings: list[str] = []
    restored_count = 0
    removed_added_count = 0
    fatal_exc: BaseException | None = None
    failure_msg: str | None = None

    def _safe_move_to_safety(target: Path) -> Path:
        dest = unique_backup_path(safety_dir, target.name)
        shutil.move(str(target), str(dest))
        return dest

    try:
        for ent in selected:
            action = str(ent.get("action") or "replaced")
            inst_raw = ent.get("installed_path")
            orig_raw = ent.get("original_path")
            bkp_name = ent.get("backup_file")

            inst_path = Path(inst_raw) if inst_raw else None
            orig_path = Path(orig_raw) if orig_raw else None

            # Validate backup file stays inside snapshot directory (reject traversal).
            bkp_path: Path | None = None
            if bkp_name:
                cand = (snap_dir / bkp_name).resolve()
                try:
                    cand.relative_to(snap_resolved)
                except ValueError as err:
                    raise RuntimeError(f"Unsafe backup path in manifest: {bkp_name}") from err
                if not cand.exists():
                    raise FileNotFoundError(f"Backup file missing in snapshot: {bkp_name}")
                bkp_path = cand

            # Step A: If an entry installed/added a file during that batch, move it to safety first.
            if inst_path is not None and inst_path.exists():
                if orig_path is None or not ui.same_path(inst_path, orig_path) or action == "added":
                    saved = _safe_move_to_safety(inst_path)
                    undo_ops.append(("move_back", inst_path, saved))
                    if action == "added":
                        removed_added_count += 1

            # Step B: Restore original file/directory from snapshot (copy so snapshot stays reusable).
            if action in ("replaced", "deleted") and orig_path is not None and bkp_path is not None:
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                if orig_path.exists():
                    saved_orig = _safe_move_to_safety(orig_path)
                    undo_ops.append(("move_back", orig_path, saved_orig))
                else:
                    undo_ops.append(("remove_created", orig_path, None))
                if bkp_path.is_dir():
                    shutil.copytree(str(bkp_path), str(orig_path))
                else:
                    shutil.copy2(str(bkp_path), str(orig_path))
                restored_count += 1
    except BaseException as err:
        failure_msg = (
            "Restore interrupted by user"
            if isinstance(err, KeyboardInterrupt)
            else f"Restore failed: {err}"
        )
        if not isinstance(err, Exception):
            fatal_exc = err

    if failure_msg is not None:
        # Roll back every partial change in reverse order so current state stays intact!
        for op_kind, target, saved in reversed(undo_ops):
            try:
                if op_kind == "remove_created" and target.exists():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink(missing_ok=True)
                elif op_kind == "move_back" and saved is not None and saved.exists():
                    if target.exists():
                        if target.is_dir():
                            shutil.rmtree(target)
                        else:
                            target.unlink(missing_ok=True)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(saved), str(target))
            except OSError as rb_err:
                warnings.append(f"Rollback warning for {target.name}: {rb_err}")
        cleanup_empty_dir(safety_dir)
        if fatal_exc is not None:
            raise fatal_exc
        return False, f"{failure_msg}. Previous state restored.", warnings

    cleanup_empty_dir(safety_dir)
    safety_note = f" (previous state saved to {safety_dir.name})" if safety_dir.exists() else ""
    summary = (
        f"Restored {restored_count} file(s)"
        + (f", removed {removed_added_count} added file(s)" if removed_added_count else "")
        + safety_note
    )
    return True, summary, warnings


def prune_backup_snapshots(
    backup_root: Path, keep_newest: int = 5
) -> tuple[int, int]:
    """Delete older snapshots beyond `keep_newest` (never deleting `pre_restore_*` automatically)."""
    snaps = list_backup_snapshots(backup_root)
    keep = max(0, keep_newest)
    to_remove = snaps[keep:]
    removed = 0
    freed = 0
    for snap in to_remove:
        try:
            sz = snap["size_bytes"]
            shutil.rmtree(snap["path"])
            removed += 1
            freed += sz
        except OSError:
            pass
    return removed, freed


@dataclass
class _SwapRecord:
    dest_path: Path
    old_path: Path | None
    backup_old: Path | None
    backup_dest: Path | None


def _restore_swap(rec: _SwapRecord) -> list[str]:
    """Best-effort rollback of a single atomic swap."""
    errs: list[str] = []
    try:
        if rec.dest_path.exists():
            rec.dest_path.unlink(missing_ok=True)
    except OSError as err:
        errs.append(f"could not remove {rec.dest_path.name}: {err}")

    if rec.backup_dest and rec.backup_dest.exists():
        try:
            shutil.move(str(rec.backup_dest), str(rec.dest_path))
        except OSError as err:
            errs.append(f"could not restore overwritten {rec.dest_path.name}: {err}")

    if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
        try:
            shutil.move(str(rec.backup_old), str(rec.old_path))
        except OSError as err:
            errs.append(f"could not restore original {rec.old_path.name}: {err}")

    return errs


def atomic_replace_with_backup(
    old_path: Path | None,
    temp_path: Path,
    dest_path: Path,
    backup_dir: Path,
    allow_overwrite_dest: bool = False,
) -> _SwapRecord:
    """
    Replace `old_path` with `temp_path` at `dest_path`, backing up replaced file(s)
    without colliding and automatically restoring backups if replacement fails.
    """
    backup_old: Path | None = None
    backup_dest: Path | None = None

    same_target = old_path is not None and ui.same_path(old_path, dest_path)
    if dest_path.exists() and not same_target and not allow_overwrite_dest:
        raise FileExistsError(
            f"Destination '{dest_path.name}' already exists and belongs to another file"
        )

    try:
        if old_path is not None and old_path.exists():
            backup_old = unique_backup_path(backup_dir, old_path.name)
            shutil.move(str(old_path), str(backup_old))

        if dest_path.exists() and not same_target:
            backup_dest = unique_backup_path(backup_dir, dest_path.name)
            shutil.move(str(dest_path), str(backup_dest))

        os.replace(str(temp_path), str(dest_path))
        return _SwapRecord(
            dest_path=dest_path,
            old_path=old_path,
            backup_old=backup_old,
            backup_dest=backup_dest,
        )
    except BaseException:
        temp_path.unlink(missing_ok=True)
        # Restore any files moved out of the way before os.replace failed (incl. Ctrl+C / SystemExit).
        if backup_dest and backup_dest.exists():
            try:
                shutil.move(str(backup_dest), str(dest_path))
            except OSError:
                pass
        if backup_old and backup_old.exists() and old_path is not None:
            try:
                shutil.move(str(backup_old), str(old_path))
            except OSError:
                pass
        raise
