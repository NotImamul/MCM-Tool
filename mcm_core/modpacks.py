"""MCM core module: modpacks."""

from __future__ import annotations

import json
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import http_api
from . import scanner
from . import ui

def _mrpack_loader_key(loader: str | None) -> str:
    return {
        "fabric": "fabric-loader",
        "quilt": "quilt-loader",
        "forge": "forge",
        "neoforge": "neoforge",
    }.get((loader or "fabric").lower(), "fabric-loader")


def _safe_mrpack_relpath(raw_path: str) -> Path | None:
    """Validate a `.mrpack` relative path so imports can never escape the Minecraft directory."""
    if not raw_path or raw_path.startswith(("/", "\\")):
        return None
    norm = raw_path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return Path(*parts)


def export_mrpack(
    settings: config.AppSettings,
    output_path: Path,
    pack_name: str | None = None,
    include_local_overrides: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Export the active instance's mods as a Modrinth `.mrpack` v1 archive (stdlib `zipfile`).
    Returns `(ok, message, summary)`.
    """
    mods_cfg = next(c for c in settings.content_types if c.key == "mods")
    items = scanner.scan_local_items(mods_cfg, compute_hashes=True, compute_cf_fingerprint=False)
    active = [it for it in items if not it.get("disabled") and not it.get("is_dir") and it.get("sha512")]

    hashes = list({it["sha512"] for it in active})
    known_map: dict[str, Any] = {}
    for h_chunk in ui.chunked(hashes, config.MODRINTH_HASH_CHUNK):
        try:
            resp = http_api.http_json(
                "https://api.modrinth.com/v2/version_files",
                method="POST",
                payload={"hashes": h_chunk, "algorithm": "sha512"},
            )
            if isinstance(resp, dict):
                known_map.update(resp)
        except Exception as err:
            return False, f"Modrinth lookup failed during export: {err}", {}

    index_files: list[dict[str, Any]] = []
    override_items: list[dict[str, Any]] = []

    for it in active:
        h = it["sha512"]
        ver_obj = known_map.get(h)
        matched_file: dict[str, Any] | None = None
        if isinstance(ver_obj, dict):
            for f_obj in (ver_obj.get("files") or []):
                if ((f_obj.get("hashes") or {}).get("sha512") or "").lower() == h.lower():
                    matched_file = f_obj
                    break
        if matched_file and matched_file.get("url"):
            sha1 = (matched_file.get("hashes") or {}).get("sha1")
            if not sha1:
                try:
                    sha1 = http_api.compute_file_hash(it["path"], "sha1")
                except OSError:
                    sha1 = ""
            file_sz = matched_file.get("size")
            if not isinstance(file_sz, int):
                try:
                    file_sz = it["path"].stat().st_size
                except OSError:
                    file_sz = 0
            index_files.append(
                {
                    "path": f"mods/{it['filename']}",
                    "hashes": {"sha1": sha1, "sha512": h},
                    "env": {"client": "required", "server": "required"},
                    "downloads": [matched_file["url"]],
                    "fileSize": file_sz,
                }
            )
        else:
            override_items.append(it)

    deps: dict[str, str] = {"minecraft": settings.mc_version}
    if settings.modrinth_loader:
        deps[_mrpack_loader_key(settings.modrinth_loader)] = "*"

    index_data = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": pack_name or f"{settings.minecraft_dir.name}-export",
        "summary": f"Exported by MCM for Minecraft {settings.mc_version}",
        "files": index_files,
        "dependencies": deps,
    }

    output_path = output_path.expanduser()
    if output_path.suffix.lower() != ".mrpack":
        output_path = output_path.with_suffix(".mrpack")

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("modrinth.index.json", json.dumps(index_data, indent=2))
            if include_local_overrides:
                for ov in override_items:
                    zf.write(ov["path"], f"overrides/mods/{ov['filename']}")
    except OSError as err:
        return False, f"Could not write .mrpack file: {err}", {}

    summary = {
        "indexed": len(index_files),
        "overrides_included": len(override_items) if include_local_overrides else 0,
        "unmatched_skipped": 0 if include_local_overrides else len(override_items),
        "path": str(output_path),
    }
    return True, f"Exported {len(index_files)} indexed mod(s) to {output_path}", summary


def _check_mrpack_compatibility(
    index: dict[str, Any], settings: config.AppSettings
) -> list[str]:
    """Compare `.mrpack` `dependencies` (MC version + loader) against the active instance."""
    deps = index.get("dependencies")
    if not isinstance(deps, dict):
        return []
    mismatches: list[str] = []
    req_mc = deps.get("minecraft")
    if req_mc and str(req_mc).strip().lower() != settings.mc_version.lower():
        mismatches.append(f"Minecraft version mismatch: pack requires {req_mc}, instance is {settings.mc_version}")
    loader_keys = {
        "fabric-loader": "fabric",
        "quilt-loader": "quilt",
        "forge": "forge",
        "neoforge": "neoforge",
    }
    pack_loaders = [ldr for k, ldr in loader_keys.items() if k in deps]
    if pack_loaders and settings.modrinth_loader:
        if settings.modrinth_loader.lower() not in pack_loaders:
            mismatches.append(
                f"Loader mismatch: pack requires {'/'.join(pack_loaders)}, instance is {settings.modrinth_loader}"
            )
    return mismatches


def import_mrpack(
    mrpack_path: Path,
    settings: config.AppSettings,
    dry_run: bool = False,
    allow_mismatch: bool = False,
) -> tuple[bool, str]:
    """
    Safely and transactionally import a Modrinth `.mrpack` v1 archive:
      - Checks Minecraft version and loader compatibility against `settings`
      - Rejects path traversal entries in both `files` and `overrides/`
      - Deduplicates override vs. indexed download destinations (override wins)
      - Downloads & hash-verifies every indexed file into unique `.part` files first
      - Commits files + overrides atomically with full rollback on error
      - Writes `mcm_manifest.json` so the entire import can be undone from Backups & Restore
    """
    mrpack_path = mrpack_path.expanduser()
    if not mrpack_path.is_file():
        return False, f"File not found: {mrpack_path}"

    try:
        with zipfile.ZipFile(mrpack_path, "r") as zf:
            if "modrinth.index.json" not in zf.namelist():
                return False, "Invalid .mrpack: missing modrinth.index.json"
            index = json.loads(zf.read("modrinth.index.json").decode("utf-8-sig"))
            if not isinstance(index, dict) or index.get("formatVersion") != 1:
                return False, "Unsupported .mrpack formatVersion (expected 1)"
            raw_files = index.get("files")
            if not isinstance(raw_files, list):
                return False, "Invalid .mrpack: 'files' must be a list"

            mismatches = _check_mrpack_compatibility(index, settings)
            if mismatches and not allow_mismatch and not dry_run:
                return False, "Incompatible .mrpack: " + "; ".join(mismatches)

            override_members: list[tuple[str, Path]] = []
            override_dest_keys: set[str] = set()
            for name in zf.namelist():
                if name.startswith("overrides/") and not name.endswith("/"):
                    rel_raw = name[len("overrides/") :]
                    rel = _safe_mrpack_relpath(rel_raw)
                    if rel is None:
                        return False, f"Unsafe override path in .mrpack: {name}"
                    dest = settings.minecraft_dir / rel
                    override_members.append((name, dest))
                    override_dest_keys.add(os.path.normcase(str(dest.resolve())))

            planned_downloads: list[dict[str, Any]] = []
            for f_ent in raw_files:
                if not isinstance(f_ent, dict):
                    continue
                rel = _safe_mrpack_relpath(str(f_ent.get("path") or ""))
                urls = f_ent.get("downloads") or []
                if rel is None or not urls:
                    return False, f"Invalid or unsafe file entry in .mrpack: {f_ent.get('path')}"
                dest = settings.minecraft_dir / rel
                # Override wins over indexed download when both target the exact same path.
                if os.path.normcase(str(dest.resolve())) in override_dest_keys:
                    continue
                hashes = f_ent.get("hashes") or {}
                hv = hashes.get("sha512") or hashes.get("sha1")
                ha = "sha512" if hashes.get("sha512") else ("sha1" if hashes.get("sha1") else None)
                planned_downloads.append(
                    {
                        "rel": rel,
                        "dest": dest,
                        "url": str(urls[0]),
                        "hash_value": hv,
                        "hash_algo": ha,
                    }
                )

            if dry_run:
                warn_suffix = f" [MISMATCH: {'; '.join(mismatches)}]" if mismatches else ""
                return (
                    True,
                    f"[DRY RUN] {index.get('name', mrpack_path.stem)}: "
                    f"{len(planned_downloads)} download(s), {len(override_members)} override(s){warn_suffix}",
                )

            # Download everything to temp files before touching target paths.
            active_temps: list[Path] = []
            staged: list[tuple[Path, Path]] = []
            temp_lock = threading.Lock()
            progress = ui.DownloadProgressTracker(len(planned_downloads))

            def _dl(ent: dict[str, Any]) -> tuple[Path | None, Path, str | None]:
                dest: Path = ent["dest"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                tp = http_api.make_unique_temp_path(dest.parent, dest.name)
                with temp_lock:
                    active_temps.append(tp)
                try:
                    http_api.download_file(
                        ent["url"],
                        tp,
                        expected_hash=ent["hash_value"],
                        hash_algo=ent["hash_algo"],
                        validate_zip=dest.suffix.lower() in (".zip", ".jar"),
                        progress=progress,
                    )
                    progress.mark_file_done()
                    return tp, dest, None
                except Exception as err:
                    progress.mark_file_done()
                    tp.unlink(missing_ok=True)
                    return None, dest, str(err)

            dl_errors: list[str] = []
            dl_succeeded = False
            try:
                if planned_downloads:
                    with ThreadPoolExecutor(max_workers=min(config.DOWNLOAD_WORKERS, len(planned_downloads))) as pool:
                        for tp, dest, err in pool.map(_dl, planned_downloads):
                            if err or tp is None:
                                dl_errors.append(f"{dest.name}: {err}")
                            else:
                                staged.append((tp, dest))
                if dl_errors:
                    return False, f"Import aborted ({len(dl_errors)} failed): {dl_errors[0]}"

                for member_name, dest in override_members:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tp = http_api.make_unique_temp_path(dest.parent, dest.name)
                    active_temps.append(tp)
                    tp.write_bytes(zf.read(member_name))
                    staged.append((tp, dest))
                dl_succeeded = True
            finally:
                progress.finish()
                if not dl_succeeded:
                    for tp in active_temps:
                        try:
                            tp.unlink(missing_ok=True)
                        except OSError:
                            pass
    except (zipfile.BadZipFile, OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
        return False, f"Could not read .mrpack: {err}"

    # Commit staged files transactionally with backup manifest and rollback!
    backup_dir = backups.create_unique_backup_dir(settings.backup_root, "mrpack_import")
    swaps: list[backups._SwapRecord] = []
    manifest_entries: list[dict[str, Any]] = []
    commit_err: str | None = None
    fatal_exc: BaseException | None = None

    try:
        for tp, dest in staged:
            old_if_exists = dest if dest.exists() else None
            rec = backups.atomic_replace_with_backup(
                old_path=old_if_exists,
                temp_path=tp,
                dest_path=dest,
                backup_dir=backup_dir,
                allow_overwrite_dest=False,
            )
            swaps.append(rec)
            if rec.backup_old and rec.backup_old.exists():
                manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(dest),
                        "installed_path": str(dest),
                        "backup_file": rec.backup_old.name,
                    }
                )
            else:
                manifest_entries.append(
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(dest),
                        "backup_file": None,
                    }
                )
    except BaseException as err:
        commit_err = str(err)
        if not isinstance(err, Exception):
            fatal_exc = err

    if commit_err is not None:
        for rec in reversed(swaps):
            backups._restore_swap(rec)
        for tp, _ in staged:
            tp.unlink(missing_ok=True)
        backups.cleanup_empty_dir(backup_dir)
        if fatal_exc is not None:
            raise fatal_exc
        return False, f"Import failed during swap ({commit_err}). All changes rolled back."

    backups.write_backup_manifest(backup_dir, "modpack", "mrpack_import", settings.minecraft_dir, manifest_entries)
    return True, f"Imported {len(staged)} file(s) from {mrpack_path.name} (undo snapshot: {backup_dir.name})"


def modpack_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive menu for `.mrpack` modpacks, lockfiles, and server pack export."""
    from . import lockfile
    from . import server_export

    print("\n" + ui.c(ui.rule(heavy=True), config.Color.BLUE, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Modpacks & Export")
    print(ui.c("  MODPACKS, LOCKFILE & SERVER EXPORT", config.Color.BLUE, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.BLUE, config.Color.BOLD))
    print(f"  {ui.c('[1]', config.Color.GREEN, config.Color.BOLD)} Export current mods to .mrpack")
    print(f"  {ui.c('[2]', config.Color.BLUE, config.Color.BOLD)} Import .mrpack into this instance")
    print(f"  {ui.c('[3]', config.Color.CYAN, config.Color.BOLD)} Lockfile Manager (mcm.lock.json)")
    print(f"  {ui.c('[4]', config.Color.YELLOW, config.Color.BOLD)} Export Server Pack (excludes client-only mods)")
    print(f"  {ui.c('[b]', config.Color.GRAY, config.Color.BOLD)} Back\n")
    try:
        ch = input(ui.c("  Select (1-4, b): ", config.Color.BOLD)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return
    if ch == "3":
        lockfile.lockfile_menu(settings, states)
        return
    if ch == "4":
        server_export.server_export_menu(settings)
        return
    if ch == "1":
        default_out = settings.minecraft_dir / f"{settings.minecraft_dir.name}.mrpack"
        try:
            raw_out = input(ui.c(f"  Output path [{default_out}]: ", config.Color.BOLD)).strip().strip('"')
            inc = input(ui.c("  Include unmatched local mods inside overrides/? (y/n): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        out_path = Path(raw_out) if raw_out else default_out
        with ui.Spinner("Matching mods on Modrinth and building .mrpack..."):
            ok, msg, summary = export_mrpack(
                settings, out_path, include_local_overrides=inc in ("y", "yes")
            )
        print(ui.c(f"\n  {msg}", config.Color.GREEN if ok else config.Color.RED))
        if ok and summary.get("unmatched_skipped"):
            print(ui.c(f"  Skipped {summary['unmatched_skipped']} unmatched local mod(s).", config.Color.GRAY))
        print()
    elif ch == "2":
        try:
            raw_in = input(ui.c("  Path to .mrpack file: ", config.Color.BOLD)).strip().strip('"')
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not raw_in:
            return
        ok_dry, dry_msg = import_mrpack(Path(raw_in), settings, dry_run=True)
        print(ui.c(f"\n  {dry_msg}", config.Color.CYAN if ok_dry else config.Color.RED))
        if not ok_dry:
            print()
            return
        has_mismatch = "[MISMATCH:" in dry_msg
        try:
            prompt_txt = (
                "  Force import despite mismatch? (y/n): "
                if has_mismatch
                else "  Proceed with import? (y/n): "
            )
            go = input(ui.c(prompt_txt, config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if go not in ("y", "yes"):
            print(ui.c("  Cancelled.\n", config.Color.GRAY))
            return
        ok, msg = import_mrpack(Path(raw_in), settings, dry_run=False, allow_mismatch=has_mismatch)
        print(ui.c(f"\n  {msg}\n", config.Color.GREEN if ok else config.Color.RED))
        if ok:
            for st in states.values():
                st["loaded"] = False
                st["checked"] = False
                st["mr_checked"] = False
                st["cf_checked"] = False
