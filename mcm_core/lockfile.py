"""MCM core module: Reproducible Lockfiles (`mcm.lock.json`)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import http_api
from . import scanner
from . import ui

LOCKFILE_SCHEMA_VERSION = 1


def default_lockfile_path(settings: config.AppSettings) -> Path:
    return settings.minecraft_dir / config.LOCKFILE_FILENAME


def _resolve_modrinth_metadata_by_hash(hashes: list[str]) -> tuple[dict[str, Any], list[str]]:
    known_map: dict[str, Any] = {}
    warnings: list[str] = []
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
            warnings.append(f"Modrinth lockfile metadata lookup failed: {err}")
    return known_map, warnings


def _resolve_cf_metadata_by_fp(fingerprints: list[int], api_key: str) -> tuple[dict[int, dict[str, Any]], list[str]]:
    fp_map: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    if not api_key or not fingerprints:
        return fp_map, warnings
    headers = {"x-api-key": api_key}
    for fp_chunk in ui.chunked(fingerprints, config.CF_FINGERPRINT_CHUNK):
        try:
            resp = http_api.http_json(
                "https://api.curseforge.com/v1/fingerprints/432",
                method="POST",
                payload={"fingerprints": fp_chunk},
                headers=headers,
            )
            for match in (resp.get("data") or {}).get("exactMatches") or []:
                f_obj = match.get("file") or {}
                fp = f_obj.get("fileFingerprint")
                if fp is not None and fp not in fp_map:
                    fp_map[fp] = f_obj
        except Exception as err:
            warnings.append(f"CurseForge lockfile metadata lookup failed: {err}")
    return fp_map, warnings


def export_lockfile(
    settings: config.AppSettings,
    output_path: Path | None = None,
    *,
    categories: list[str] | None = None,
    lookup_platforms: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Snapshot installed content into `mcm.lock.json` with exact hashes, platform IDs,
    version IDs, filenames, download URLs, and dependency edges.
    """
    target = (output_path or default_lockfile_path(settings)).expanduser()
    wanted = set(categories or ["mods", "resourcepacks", "shaderpacks"])
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []

    for cfg in settings.content_types:
        if cfg.key not in wanted:
            continue
        items = scanner.scan_local_items(
            cfg,
            compute_hashes=True,
            compute_cf_fingerprint=bool(lookup_platforms and config.CURSEFORGE_API_KEY),
        )
        file_items = [it for it in items if not it.get("is_dir") and it.get("sha512")]
        mr_map: dict[str, Any] = {}
        cf_map: dict[int, dict[str, Any]] = {}
        if lookup_platforms and file_items:
            mr_hashes = list({it["sha512"] for it in file_items if not it.get("disabled")})
            if mr_hashes:
                mr_map, w1 = _resolve_modrinth_metadata_by_hash(mr_hashes)
                warnings.extend(w1)
            cf_fps = list({it["cf_fingerprint"] for it in file_items if not it.get("disabled") and it.get("cf_fingerprint") is not None})
            if cf_fps and config.CURSEFORGE_API_KEY:
                cf_map, w2 = _resolve_cf_metadata_by_fp(cf_fps, config.CURSEFORGE_API_KEY)
                warnings.extend(w2)

        for it in file_items:
            h = str(it["sha512"]).lower()
            try:
                sha1 = http_api.compute_file_hash(it["path"], "sha1")
                size = it["path"].stat().st_size
            except OSError:
                sha1 = ""
                size = 0

            entry: dict[str, Any] = {
                "category": cfg.key,
                "name": it.get("name") or it["filename"],
                "filename": it["filename"],
                "disabled": bool(it.get("disabled")),
                "version": it.get("installed_version") or "unknown",
                "size": size,
                "sha512": h,
                "sha1": sha1,
                "platform": None,
                "project_id": None,
                "version_id": None,
                "download_url": None,
                "dependencies": [],
            }

            mr_ver = mr_map.get(h)
            if isinstance(mr_ver, dict):
                entry["platform"] = "modrinth"
                entry["project_id"] = mr_ver.get("project_id")
                entry["version_id"] = mr_ver.get("id")
                for f_obj in (mr_ver.get("files") or []):
                    fh = ((f_obj.get("hashes") or {}).get("sha512") or "").lower()
                    if fh == h:
                        entry["download_url"] = f_obj.get("url")
                        break
                deps = []
                for d in mr_ver.get("dependencies") or []:
                    if isinstance(d, dict) and d.get("dependency_type") == "required":
                        deps.append(
                            {
                                "project_id": d.get("project_id"),
                                "version_id": d.get("version_id"),
                            }
                        )
                entry["dependencies"] = deps
            elif it.get("cf_fingerprint") in cf_map:
                cf_file = cf_map[it["cf_fingerprint"]]
                entry["platform"] = "curseforge"
                entry["project_id"] = cf_file.get("modId")
                entry["version_id"] = cf_file.get("id")
                entry["download_url"] = cf_file.get("downloadUrl")
                deps = []
                for d in cf_file.get("dependencies") or []:
                    if isinstance(d, dict) and d.get("relationType") == 3:
                        deps.append({"project_id": d.get("modId"), "version_id": None})
                entry["dependencies"] = deps

            entries.append(entry)

    lock_data = {
        "schemaVersion": LOCKFILE_SCHEMA_VERSION,
        "generatedBy": f"MCM {config.MCM_VERSION}",
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "minecraft": settings.mc_version,
        "loader": settings.modrinth_loader,
        "channel": settings.release_channel,
        "categories": sorted(wanted),
        "entries": sorted(entries, key=lambda e: (e["category"], e["filename"].lower())),
    }

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(lock_data, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as err:
        return False, f"Failed to write lockfile {target}: {err}", {}

    matched_remote = sum(1 for e in entries if e["download_url"])
    return True, f"Wrote lockfile with {len(entries)} item(s) ({matched_remote} downloadable) to {target}", {
        "path": str(target),
        "total": len(entries),
        "downloadable": matched_remote,
        "local_only": len(entries) - matched_remote,
        "warnings": warnings,
    }


def load_lockfile(lock_path: Path) -> dict[str, Any]:
    """Read and validate an `mcm.lock.json` file."""
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("Invalid lockfile format (missing 'entries' list).")
    return data


def check_lockfile(
    settings: config.AppSettings,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Compare the active instance against `mcm.lock.json`."""
    target = (lock_path or default_lockfile_path(settings)).expanduser()
    lock_data = load_lockfile(target)
    entries = lock_data["entries"]
    lock_cats = set(lock_data.get("categories") or {e.get("category") for e in entries if e.get("category")})
    if not lock_cats:
        lock_cats = {"mods"}

    local_by_cat_name: dict[tuple[str, str], dict[str, Any]] = {}
    local_by_cat_hash: dict[tuple[str, str], dict[str, Any]] = {}
    for cfg in settings.content_types:
        if cfg.key not in lock_cats:
            continue
        for it in scanner.scan_local_items(cfg, compute_hashes=True, compute_cf_fingerprint=False):
            if it.get("is_dir") or not it.get("sha512"):
                continue
            local_by_cat_name[(cfg.key, it["filename"].lower())] = it
            local_by_cat_hash[(cfg.key, str(it["sha512"]).lower())] = it

    matching: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    matched_local_paths: set[Path] = set()

    for entry in entries:
        cat = str(entry.get("category") or "mods")
        fname = str(entry.get("filename") or "")
        expected_h = str(entry.get("sha512") or "").lower()
        if not fname or not expected_h:
            continue

        by_hash = local_by_cat_hash.get((cat, expected_h))
        if by_hash is not None:
            matched_local_paths.add(by_hash["path"])
            matching.append({"entry": entry, "local_filename": by_hash["filename"]})
            continue

        by_name = local_by_cat_name.get((cat, fname.lower()))
        if by_name is not None:
            matched_local_paths.add(by_name["path"])
            modified.append({"entry": entry, "actual_sha512": by_name["sha512"]})
        else:
            missing.append({"entry": entry})

    extra: list[dict[str, Any]] = []
    for (cat, _fname), it in local_by_cat_name.items():
        if it["path"] not in matched_local_paths:
            extra.append(
                {
                    "category": cat,
                    "filename": it["filename"],
                    "sha512": it.get("sha512"),
                }
            )

    mc_mismatch = (
        bool(lock_data.get("minecraft"))
        and str(lock_data["minecraft"]).lower() != settings.mc_version.lower()
    )
    loader_mismatch = (
        bool(lock_data.get("loader"))
        and bool(settings.modrinth_loader)
        and str(lock_data["loader"]).lower() != settings.modrinth_loader.lower()
    )

    return {
        "path": str(target),
        "minecraft": lock_data.get("minecraft"),
        "loader": lock_data.get("loader"),
        "mc_mismatch": mc_mismatch,
        "loader_mismatch": loader_mismatch,
        "matching": matching,
        "missing": missing,
        "modified": modified,
        "extra": extra,
        "in_sync": not missing and not modified and not extra and not mc_mismatch and not loader_mismatch,
    }


def apply_lockfile(
    settings: config.AppSettings,
    lock_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Restore missing/modified lockfile entries by downloading from recorded URLs
    with strict SHA-512 verification and atomic backup/rollback.
    """
    status = check_lockfile(settings, lock_path=lock_path)
    to_restore = [m["entry"] for m in status["missing"]] + [m["entry"] for m in status["modified"]]
    if not to_restore:
        return True, "Instance already matches all lockfile hashes.", {"restored": 0, "skipped": 0}

    cfg_map = {c.key: c for c in settings.content_types}
    downloadable: list[tuple[config.ContentConfig, dict[str, Any]]] = []
    undownloadable: list[dict[str, Any]] = []
    for entry in to_restore:
        cfg = cfg_map.get(str(entry.get("category") or "mods"))
        if cfg and entry.get("download_url") and entry.get("sha512"):
            downloadable.append((cfg, entry))
        else:
            undownloadable.append(entry)

    if dry_run:
        return (
            True,
            f"Dry run: {len(downloadable)} item(s) would be downloaded, {len(undownloadable)} lack download URLs.",
            {
                "dry_run": True,
                "would_restore": [e["filename"] for _, e in downloadable],
                "missing_url": [e["filename"] for e in undownloadable],
            },
        )

    if not downloadable:
        return False, "No missing/modified lockfile entries have downloadable URLs.", {
            "restored": 0,
            "missing_url": [e["filename"] for e in undownloadable],
        }

    # Stage all downloads first so partial failures leave the instance untouched.
    staged: list[tuple[config.ContentConfig, dict[str, Any], Path, Path]] = []
    try:
        for cfg, entry in downloadable:
            cfg.directory.mkdir(parents=True, exist_ok=True)
            safe_name = ui.sanitize_filename(str(entry["filename"]), "item.jar")
            dest = cfg.directory / safe_name
            temp_path = http_api.make_unique_temp_path(cfg.directory, safe_name)
            http_api.download_file(
                str(entry["download_url"]),
                temp_path,
                expected_hash=str(entry["sha512"]),
                hash_algo="sha512",
                validate_zip=True,
            )
            staged.append((cfg, entry, temp_path, dest))
    except Exception as err:
        for _, _, tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        return False, f"Lockfile apply aborted before modifying files: {err}", {"restored": 0}

    backup_dir = backups.create_unique_backup_dir(settings.backup_root, "lockfile_apply")
    swaps: list[backups._SwapRecord] = []
    manifest_entries: list[dict[str, Any]] = []
    try:
        for cfg, entry, tmp, dest in staged:
            old_path = dest if dest.exists() else None
            rec = backups.atomic_replace_with_backup(
                old_path,
                tmp,
                dest,
                backup_dir,
                allow_overwrite_dest=True,
            )
            swaps.append(rec)
            if rec.backup_old and old_path is not None:
                manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(old_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_old.name,
                    }
                )
            elif rec.backup_dest:
                manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(rec.dest_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_dest.name,
                    }
                )
            else:
                manifest_entries.append(
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(rec.dest_path),
                        "backup_file": None,
                    }
                )
    except BaseException as err:
        for rec in reversed(swaps):
            backups._restore_swap(rec)
        for _, _, tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        backups.cleanup_empty_dir(backup_dir)
        if isinstance(err, KeyboardInterrupt):
            raise
        return False, f"Lockfile apply rolled back after error: {err}", {"restored": 0}

    backups.write_backup_manifest(backup_dir, "lockfile", "lockfile_apply", settings.minecraft_dir, manifest_entries)
    msg = f"Restored {len(swaps)} file(s) from lockfile."
    if undownloadable:
        msg += f" ({len(undownloadable)} item(s) lacked download URLs.)"
    return True, msg, {
        "restored": len(swaps),
        "missing_url": [e["filename"] for e in undownloadable],
        "backup_dir": str(backup_dir),
    }


def print_lock_check(status: dict[str, Any]) -> None:
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Modpacks", "Lockfile Check")
    print(ui.c("  LOCKFILE CHECK", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    print(ui.c(f"  Lockfile: {status['path']}", config.Color.GRAY))
    if status["mc_mismatch"]:
        print(ui.c(f"  [!] Minecraft version differs from lockfile ({status.get('minecraft')}).", config.Color.YELLOW))
    if status["loader_mismatch"]:
        print(ui.c(f"  [!] Loader differs from lockfile ({status.get('loader')}).", config.Color.YELLOW))

    print(
        "  "
        + ui.c(f"{ui.g('●', '*')} Matching: {len(status['matching'])}", config.Color.GREEN, config.Color.BOLD)
        + "   "
        + ui.c(f"{ui.g('✖', 'x')} Missing: {len(status['missing'])}", config.Color.RED if status["missing"] else config.Color.GRAY)
        + "   "
        + ui.c(f"{ui.g('▲', '!')} Modified: {len(status['modified'])}", config.Color.YELLOW if status["modified"] else config.Color.GRAY)
        + "   "
        + ui.c(f"+ Extra: {len(status['extra'])}", config.Color.CYAN if status["extra"] else config.Color.GRAY)
    )
    for m in status["missing"]:
        print(ui.c(f"    - Missing : {m['entry']['filename']}", config.Color.RED))
    for m in status["modified"]:
        print(ui.c(f"    ~ Modified: {m['entry']['filename']}", config.Color.YELLOW))
    for e in status["extra"]:
        print(ui.c(f"    + Extra   : {e['filename']}", config.Color.CYAN))
    if status["in_sync"]:
        print(ui.c(f"\n  {ui.g('✓', '+')} Instance matches lockfile 1:1.", config.Color.GREEN, config.Color.BOLD))


def lockfile_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive Lockfile menu (`export`, `check`, `apply`)."""
    while True:
        default_path = default_lockfile_path(settings)
        print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        ui.print_breadcrumb("Main", "Modpacks", "Lockfile")
        print(ui.c("  LOCKFILE MANAGER (mcm.lock.json)", config.Color.CYAN, config.Color.BOLD))
        print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        print(ui.c(f"  Path: {default_path}  ({'exists' if default_path.is_file() else 'not created yet'})", config.Color.GRAY))
        print()
        print(ui.c("  [1] Export / Update mcm.lock.json", config.Color.GREEN, config.Color.BOLD))
        print(ui.c("  [2] Check instance against mcm.lock.json", config.Color.CYAN, config.Color.BOLD))
        print(ui.c("  [3] Apply mcm.lock.json (restore missing/modified)", config.Color.YELLOW, config.Color.BOLD))
        print(ui.c("  [b] Back", config.Color.GRAY))
        choice = input(ui.c("\n  Choice: ", config.Color.CYAN)).strip().lower()
        if choice in ("b", "back", "q"):
            return
        if choice == "1":
            with ui.Spinner("Building lockfile..."):
                ok, msg, info = export_lockfile(settings)
            print(ui.c(f"\n  {msg}", config.Color.GREEN if ok else config.Color.RED))
            for w in info.get("warnings") or []:
                print(ui.c(f"  [!] {w}", config.Color.YELLOW))
            input(ui.c("  Press Enter to continue... ", config.Color.GRAY))
        elif choice == "2":
            if not default_path.is_file():
                print(ui.c("\n  No mcm.lock.json found yet. Run [1] first.", config.Color.YELLOW))
                input(ui.c("  Press Enter to continue... ", config.Color.GRAY))
                continue
            status = check_lockfile(settings, default_path)
            print_lock_check(status)
            input(ui.c("\n  Press Enter to continue... ", config.Color.GRAY))
        elif choice == "3":
            if not default_path.is_file():
                print(ui.c("\n  No mcm.lock.json found yet. Run [1] first.", config.Color.YELLOW))
                input(ui.c("  Press Enter to continue... ", config.Color.GRAY))
                continue
            ok, preview, _ = apply_lockfile(settings, default_path, dry_run=True)
            print(ui.c(f"\n  {preview}", config.Color.CYAN if ok else config.Color.RED))
            confirm = input(ui.c("  Proceed with restore? (y/N): ", config.Color.YELLOW)).strip().lower()
            if confirm != "y":
                continue
            with ui.Spinner("Restoring files from lockfile..."):
                ok2, msg2, _ = apply_lockfile(settings, default_path, dry_run=False)
            print(ui.c(f"  {msg2}", config.Color.GREEN if ok2 else config.Color.RED))
            if ok2:
                for st in states.values():
                    st["loaded"] = False
                    st["checked"] = False
            input(ui.c("  Press Enter to continue... ", config.Color.GRAY))
