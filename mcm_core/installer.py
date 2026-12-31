"""MCM core module: installer."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import deps
from . import http_api
from . import platforms
from . import scanner
from . import ui

def install_files_batch(
    batch: list[dict[str, Any]],
    items: list[dict[str, Any]],
    cfg: config.ContentConfig,
    require_all: bool = True,
    cat_state: dict[str, Any] | None = None,
) -> bool:
    """
    Transactionally download and install a batch of files:
      1. Rejects duplicate destination filenames within the same batch
      2. Downloads every file into a guaranteed-unique `.part` temp file
      3. Cleans up all `.part` files on failure or Ctrl+C
      4. If `require_all=True` and any download fails, aborts cleanly without touching disk
      5. Swaps files with collision-safe backups and full batch rollback on commit failure
    Returns True if the batch succeeded.
    """
    if not batch:
        return True

    # Deduplicate by (platform, project_id, filename).
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str | int, str]] = set()
    dest_owners: dict[str, str] = {}
    for spec in batch:
        fname = ui.sanitize_filename(spec["filename"], f"{spec['name']}{cfg.extensions[0]}")
        spec = dict(spec)
        spec["filename"] = fname
        key = (spec["platform"], spec["project_id"], os.path.normcase(fname))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dest_key = os.path.normcase(fname)
        if dest_key in dest_owners:
            print(
                ui.c(
                    f"\n  [!] Filename collision in batch: '{fname}' is claimed by both "
                    f"'{dest_owners[dest_key]}' and '{spec['name']}'. Aborting install.\n",
                    config.Color.RED,
                    config.Color.BOLD,
                )
            )
            return False
        dest_owners[dest_key] = spec["name"]
        # Refuse to overwrite an unrelated existing file before downloading anything.
        dest_path = cfg.directory / fname
        replaces_path: Path | None = spec.get("replaces_path")
        if dest_path.exists() and (replaces_path is None or not ui.same_path(dest_path, replaces_path)):
            print(
                ui.c(
                    f"\n  [!] Filename conflict: '{fname}' already exists in {cfg.directory.name}{os.sep} "
                    f"and does not belong to '{spec['name']}'. Aborting install to protect existing files.\n",
                    config.Color.RED,
                    config.Color.BOLD,
                )
            )
            return False
        deduped.append(spec)

    try:
        cfg.directory.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        print(ui.c(f"\n  [!] Could not create folder {cfg.directory}: {err}\n", config.Color.RED))
        return False

    active_temps: list[Path] = []
    temp_lock = threading.Lock()
    downloaded: list[tuple[dict[str, Any], Path]] = []
    failed: list[tuple[dict[str, Any], str]] = []

    progress = ui.DownloadProgressTracker(len(deduped))

    def download_one(file_spec: dict[str, Any]) -> tuple[dict[str, Any], Path | None, str | None]:
        temp_path = http_api.make_unique_temp_path(cfg.directory, file_spec["filename"])
        with temp_lock:
            active_temps.append(temp_path)
        try:
            http_api.download_file(
                file_spec["download_url"],
                temp_path,
                expected_hash=file_spec.get("hash_value"),
                hash_algo=file_spec.get("hash_algo"),
                validate_zip=file_spec["filename"].lower().endswith((".zip", ".jar")),
                progress=progress,
            )
            progress.mark_file_done()
            return file_spec, temp_path, None
        except Exception as err:
            progress.mark_file_done()
            temp_path.unlink(missing_ok=True)
            return file_spec, None, str(err)

    print()
    workers = min(config.DOWNLOAD_WORKERS, len(deduped))
    chk, cross = ui.g("✓", "+"), ui.g("✗", "x")
    aborted = False
    cleanup_temps = True

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(download_one, spec) for spec in deduped]
            for idx, fut in enumerate(as_completed(futures), start=1):
                spec, temp_path, err = fut.result()
                progress.finish()
                if err or not temp_path:
                    failed.append((spec, err or "Unknown download error"))
                    print(
                        f"  [{idx}/{len(deduped)}] {ui.c(spec['name'], config.Color.BOLD)} "
                        f"{ui.c(f'DOWNLOAD FAILED {cross}', config.Color.RED, config.Color.BOLD)}  "
                        f"{ui.c(err or 'Unknown error', config.Color.GRAY)}"
                    )
                else:
                    downloaded.append((spec, temp_path))
                    print(
                        f"  [{idx}/{len(deduped)}] {ui.c(spec['name'], config.Color.CYAN)}  "
                        f"{ui.c('downloaded & verified', config.Color.GRAY)}"
                    )
        cleanup_temps = (require_all and bool(failed)) or not downloaded
    except KeyboardInterrupt:
        progress.finish()
        aborted = True
        print(ui.c("\n  [!] Download interrupted — cleaning up temporary files...", config.Color.YELLOW))
    except Exception as err:
        progress.finish()
        aborted = True
        print(ui.c(f"\n  [!] Unexpected download error ({err}) — cleaning up temporary files...", config.Color.RED))
    finally:
        progress.finish()
        if cleanup_temps:
            for tp in active_temps:
                try:
                    tp.unlink(missing_ok=True)
                except OSError:
                    pass

    if aborted:
        return False

    if require_all and failed:
        print(
            ui.c(
                f"\n  [!] Transaction aborted: {len(failed)} file(s) failed to download. "
                "Nothing was modified so your Minecraft setup stays intact.\n",
                config.Color.RED,
                config.Color.BOLD,
            )
        )
        return False

    if not downloaded:
        print(ui.c("\n  [!] No files were downloaded.\n", config.Color.RED))
        return False

    # Commit phase with backup + full rollback on error.
    try:
        backup_dir = backups.create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_install_overwrite")
    except OSError as err:
        for _, tp in downloaded:
            tp.unlink(missing_ok=True)
        print(ui.c(f"\n  [!] Could not create backup folder: {err}\n", config.Color.RED))
        return False

    swaps: list[backups._SwapRecord] = []
    committed: list[dict[str, Any]] = []
    commit_error: str | None = None
    commit_fatal_exc: BaseException | None = None

    for spec, temp_path in downloaded:
        dest_path = cfg.directory / spec["filename"]
        old_path: Path | None = spec.get("replaces_path")
        try:
            rec = backups.atomic_replace_with_backup(
                old_path=old_path,
                temp_path=temp_path,
                dest_path=dest_path,
                backup_dir=backup_dir,
                allow_overwrite_dest=False,
            )
            swaps.append(rec)
            committed.append(spec)
        except BaseException as err:
            commit_error = (
                "interrupted by user"
                if isinstance(err, KeyboardInterrupt)
                else f"{spec['name']}: {err}"
            )
            if not isinstance(err, Exception):
                commit_fatal_exc = err
            break

    if commit_error is not None:
        print(ui.c(f"\n  [!] Install failed during file swap ({commit_error}). Rolling back...", config.Color.RED, config.Color.BOLD))
        for rec in reversed(swaps):
            for rb_err in backups._restore_swap(rec):
                print(ui.c(f"      [!] Rollback warning: {rb_err}", config.Color.RED))
        for _, tp in downloaded:
            tp.unlink(missing_ok=True)
        backups.cleanup_empty_dir(backup_dir)
        print(ui.c("      Original files restored.\n", config.Color.YELLOW))
        if commit_fatal_exc is not None:
            raise commit_fatal_exc
        return False

    # Update in-memory list only after every file is committed cleanly.
    for spec in committed:
        dest_path = cfg.directory / spec["filename"]
        old_path = spec.get("replaces_path")
        platform_label = "Modrinth" if spec["platform"] == "modrinth" else "CurseForge"

        new_entry = scanner.build_item_entry(dest_path, cfg, compute_hashes=False)
        if scanner.is_generic_version(new_entry["installed_version"]):
            new_entry["installed_version"] = spec["version_label"]
        new_entry["updated_via"] = f"Installed ({platform_label})"

        if spec["platform"] == "modrinth":
            new_entry["modrinth"] = deps._build_platform_record_from_spec(spec, cfg)
            if spec.get("hash_algo") == "sha512":
                new_entry["sha512"] = spec.get("hash_value")
        else:
            new_entry["curseforge"] = deps._build_platform_record_from_spec(spec, cfg)

        items[:] = [
            m
            for m in items
            if not ui.same_path(m["path"], dest_path)
            and (old_path is None or not ui.same_path(m["path"], old_path))
        ]
        items.append(new_entry)

        compat_note = ""
        if not deps._check_spec_compatibility(spec, cfg):
            compat_note = f" {ui.c('[UNTAGGED/FALLBACK]', config.Color.YELLOW, config.Color.BOLD)}"
        print(
            f"  {chk} {ui.c(spec['name'], config.Color.GREEN, config.Color.BOLD)}  "
            f"{ui.c(f'INSTALLED {chk}', config.Color.GREEN, config.Color.BOLD)}{compat_note}  "
            f"{ui.c('(' + spec['filename'] + ')', config.Color.DIM)}"
        )

    if cat_state is not None and committed:
        installed_platforms = {spec["platform"] for spec in committed}
        if "modrinth" in installed_platforms:
            cat_state["cf_checked"] = False
        if "curseforge" in installed_platforms:
            cat_state["mr_checked"] = False
        for spec in committed:
            if (
                spec.get("is_pinned")
                or spec.get("unstable_fallback")
                or not deps._check_spec_compatibility(spec, cfg)
            ):
                plat_key = "mr_checked" if spec["platform"] == "modrinth" else "cf_checked"
                cat_state[plat_key] = False
        cat_state["checked"] = False

    manifest_entries: list[dict[str, Any]] = []
    for spec, rec in zip(committed, swaps):
        if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
            manifest_entries.append(
                {
                    "action": "replaced",
                    "original_path": str(rec.old_path),
                    "installed_path": str(rec.dest_path),
                    "backup_file": rec.backup_old.name,
                }
            )
        elif rec.backup_dest and rec.backup_dest.exists():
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

    if manifest_entries:
        backups.write_backup_manifest(backup_dir, cfg.key, "install", cfg.directory, manifest_entries)

    backup_used = any(
        (r.backup_old and r.backup_old.exists()) or (r.backup_dest and r.backup_dest.exists())
        for r in swaps
    )
    if backup_used:
        print(ui.c(f"\n  Replaced/overwritten files backed up to: {backup_dir}", config.Color.GRAY))
    elif manifest_entries:
        print(ui.c(f"\n  Undo snapshot recorded at: {backup_dir.name}", config.Color.DIM))
    else:
        backups.cleanup_empty_dir(backup_dir)
    print()
    return True


def install_search_result(
    result: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: config.ContentConfig,
    cat_state: dict[str, Any] | None = None,
    cfg_data: dict[str, Any] | None = None,
) -> None:
    """Preview release info, compatibility, and dependencies before installing."""
    platform = result["platform"]
    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    accent = config.Color.GREEN if platform == "modrinth" else config.Color.MAGENTA
    ignore_ver = bool(result.get("ignore_version"))

    ver_desc = "latest" if ignore_ver else f"MC {cfg.mc_version}"
    extra = " & checking dependencies" if cfg.check_dependencies else ""
    print(
        ui.c(
            f"\n  Fetching {ver_desc} {cfg.singular.lower()} file{extra} "
            f"for {result['name']} on {platform_label}...",
            config.Color.CYAN,
        )
    )

    try:
        file_info = deps.fetch_latest_install_file(
            platform,
            result["id"],
            result["name"],
            result["url"],
            cfg,
            ignore_version=ignore_ver,
            allow_unstable_fallback=True,
        )
    except Exception as err:
        print(ui.c(f"  [!] Failed to fetch release info: {err}\n", config.Color.RED))
        return

    if not file_info:
        print(
            ui.c(
                f"  [!] No downloadable {cfg.singular.lower()} file found for {result['name']}.\n",
                config.Color.RED,
            )
        )
        return

    # Prevent accidental duplicate installs of an already-installed project.
    existing, match_kind = scanner.find_installed_item(
        items,
        platform,
        project_id=result["id"],
        slug=result["slug"],
        title=result["name"],
        allow_fuzzy_pack_stem=(cfg.key != "mods"),
    )
    if existing and match_kind in ("project_id", "id"):
        print(
            ui.c(
                f"\n  [!] {result['name']} appears to ALREADY BE INSTALLED "
                f"({existing['filename']} — {existing['installed_version']}).",
                config.Color.YELLOW,
                config.Color.BOLD,
            )
        )
        file_info["replaces_path"] = existing["path"]
        print(ui.c("      Installing will back up and replace the existing file instead of duplicating it.", config.Color.GRAY))
    elif existing and match_kind == "title":
        print(
            ui.c(
                f"\n  [!] Possible existing match by display name: {existing['filename']} "
                "(not replacing automatically to avoid clobbering a different project).",
                config.Color.YELLOW,
            )
        )
    elif existing and match_kind == "probable_stem":
        print(
            ui.c(
                f"\n  [!] Possible existing match found locally: {existing['filename']}",
                config.Color.YELLOW,
            )
        )

    installed_deps, missing_deps, unavailable_deps = deps.resolve_required_dependencies(
        file_info, items, cfg, cfg_data=cfg_data
    )

    badge = ui.format_release_badge(file_info["release_type"])
    print(
        f"  {cfg.singular:<9}: {ui.c(result['name'], accent, config.Color.BOLD)} "
        f"by {ui.c(result['author'], config.Color.GRAY)}"
    )
    print(f"  Version  : {ui.c(file_info['version_label'], accent)} {badge}")
    if file_info.get("unstable_fallback"):
        print(
            ui.c(
                f"  [!] Note : No '{cfg.release_channel}' build found — showing newest available "
                f"'{file_info['release_type']}' build.",
                config.Color.YELLOW,
            )
        )

    gvs = file_info.get("game_versions") or []
    gv_display = ", ".join(str(v) for v in gvs[:20]) + (f" (+{len(gvs) - 20} more)" if len(gvs) > 20 else "")
    is_compat = deps._check_spec_compatibility(file_info, cfg)
    if gvs:
        print(f"  Tagged MC: {ui.c(gv_display, config.Color.CYAN if is_compat else config.Color.YELLOW)}")
    else:
        print(f"  Tagged MC: {ui.c('(none listed)', config.Color.YELLOW)}")

    if not is_compat:
        print(
            ui.c(
                f"\n  [!] VERSION WARNING: This file is NOT tagged compatible with MC {cfg.mc_version}!"
                + (" Check pack_format compatibility after installing." if cfg.key != "mods" else " It may crash Minecraft."),
                config.Color.YELLOW,
                config.Color.BOLD,
            )
        )

    print(f"  File     : {ui.c(file_info['filename'], config.Color.BOLD)}")
    print(f"  Folder   : {ui.c(str(cfg.directory), config.Color.GRAY)}")
    print(f"  Page     : {ui.c(file_info['page_url'], config.Color.BLUE)}")

    chk = ui.g("✓", "+")
    if cfg.check_dependencies:
        total_deps = len(installed_deps) + len(missing_deps) + len(unavailable_deps)
        if total_deps:
            print(f"\n  {ui.c(f'Dependency Tree ({total_deps} required):', config.Color.BOLD)}")
            dep_tree = file_info.get("dep_tree")
            if isinstance(dep_tree, dict):
                ui.print_dependency_tree(dep_tree, indent="    ")
            for dep in unavailable_deps:
                if dep.get("url"):
                    print(f"      {ui.c(dep['name'] + ':', config.Color.RED)} {ui.c(dep['url'], config.Color.BLUE)}")
        else:
            print(f"  Deps     : {ui.c('None required', config.Color.GRAY)}")

    if not file_info["download_url"]:
        reason = (
            "Direct API download is disabled by the author on CurseForge."
            if platform == "curseforge"
            else "No direct download URL was provided by Modrinth."
        )
        print(ui.c(f"\n  [!] {reason}", config.Color.YELLOW, config.Color.BOLD))
        print(f"      Download manually here: {ui.c(file_info['page_url'], config.Color.BLUE)}\n")
        return

    if unavailable_deps:
        print(
            ui.c(
                "\n  [!] WARNING: One or more required dependencies could NOT be resolved or downloaded.",
                config.Color.RED,
                config.Color.BOLD,
            )
        )
        print(
            ui.c(
                "      Installing without them may prevent Minecraft from launching.",
                config.Color.RED,
            )
        )

    dest_path = cfg.directory / file_info["filename"]
    if dest_path.exists() and not file_info.get("replaces_path"):
        print(
            ui.c(
                f"\n  [!] Filename conflict: {dest_path.name} already exists in {cfg.directory.name}{os.sep} "
                "(install will refuse to overwrite an unrelated file).",
                config.Color.YELLOW,
                config.Color.BOLD,
            )
        )

    verb = "Replace existing with" if file_info.get("replaces_path") else "Install"
    try:
        if unavailable_deps:
            if missing_deps:
                prompt = (
                    f"\n  Force {verb.lower()} {result['name']} + {len(missing_deps)} available dep(s) "
                    f"WITHOUT {len(unavailable_deps)} unavailable dep(s)? (y = force / n = cancel): "
                )
            else:
                prompt = (
                    f"\n  Force {verb.lower()} {result['name']} WITHOUT {len(unavailable_deps)} "
                    f"missing required dep(s)? (y = force / n = cancel): "
                )
        elif missing_deps:
            dep_word = "dependency" if len(missing_deps) == 1 else "dependencies"
            prompt = (
                f"\n  {verb} {result['name']} + {len(missing_deps)} {dep_word}? "
                f"(y = install all / o = {cfg.singular.lower()} only / n = cancel): "
            )
        else:
            prompt = (
                f"\n  {verb} {result['name']} into {cfg.directory.name}{os.sep}? (y/n): "
            )
        confirm = input(ui.c(prompt, config.Color.BOLD)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return

    if confirm in ("y", "yes"):
        install_files_batch(
            [file_info] + missing_deps, items, cfg, require_all=True, cat_state=cat_state
        )
    elif confirm in ("o", "only") and missing_deps and not unavailable_deps:
        install_files_batch([file_info], items, cfg, require_all=True, cat_state=cat_state)
    else:
        print(ui.c("  Cancelled.\n", config.Color.GRAY))


def _sort_search_results(results: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Rank combined Modrinth + CurseForge results by relevance first, then downloads."""
    q_low = query.strip().lower()
    q_norm = ui.normalize_id(query)

    def _score(res: dict[str, Any]) -> tuple[int, int]:
        name_low = res["name"].strip().lower()
        slug_norm = ui.normalize_id(res["slug"])
        if name_low == q_low or slug_norm == q_norm:
            tier = 0
        elif name_low.startswith(q_low) or slug_norm.startswith(q_norm):
            tier = 1
        elif q_low in name_low or q_norm in slug_norm:
            tier = 2
        else:
            tier = 3
        return (tier, -res["downloads"])

    return sorted(results, key=_score)


def run_catalog_search(
    query: str,
    cfg: config.ContentConfig,
    ignore_version: bool = False,
    page: int = 0,
    search_mr: bool = True,
    search_cf: bool = True,
) -> tuple[list[dict[str, Any]], int, int]:
    """
    Query Modrinth and CurseForge catalogs concurrently for one category and page.
    Returns `(combined_sorted_results, modrinth_count, curseforge_count)`.
    """
    mr_results: list[dict[str, Any]] = []
    cf_results: list[dict[str, Any]] = []
    offset = page * config.SEARCH_PAGE_SIZE

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mr = (
            pool.submit(deps.search_modrinth_catalog, query, cfg, config.SEARCH_PAGE_SIZE, offset, ignore_version)
            if search_mr
            else None
        )
        fut_cf = (
            pool.submit(
                deps.search_curseforge_catalog,
                query,
                cfg,
                config.CURSEFORGE_API_KEY,
                config.SEARCH_PAGE_SIZE,
                offset,
                ignore_version,
            )
            if (search_cf and config.CURSEFORGE_API_KEY)
            else None
        )

        if fut_mr:
            try:
                mr_results = fut_mr.result()
            except Exception as err:
                print(ui.c(f"  [!] Modrinth search failed: {err}", config.Color.RED))

        if fut_cf:
            try:
                cf_results = fut_cf.result()
            except Exception as err:
                print(ui.c(f"  [!] CurseForge search failed: {err}", config.Color.RED))
        elif search_cf and not config.CURSEFORGE_API_KEY:
            print(
                ui.c(
                    "  [!] Skipping CurseForge search (no API key — get one at https://console.curseforge.com/).",
                    config.Color.YELLOW,
                )
            )

    combined = _sort_search_results(mr_results + cf_results, query)
    return combined, len(mr_results), len(cf_results)


def search_and_install_category(
    cfg: config.ContentConfig,
    cat_state: dict[str, Any],
    cfg_data: dict[str, Any] | None = None,
) -> None:
    """Interactive paginated catalog search & transactional downloader locked to `cfg`."""
    scanner.sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]
    scope_desc = (
        f"MC {cfg.mc_version} {ui.g('•', '|')} {cfg.modrinth_loaders[0].upper()}"
        if cfg.key == "mods"
        else f"MC {cfg.mc_version}"
    )

    print("\n" + ui.c(ui.rule(heavy=True), config.Color.BLUE, config.Color.BOLD))
    print(ui.c(f"  SEARCH & DOWNLOAD NEW {cfg.label.upper()} ({scope_desc})", config.Color.BLUE, config.Color.BOLD))
    print(ui.c(f"  Install folder: {cfg.directory}", config.Color.GRAY))
    print(ui.c(ui.rule(heavy=True), config.Color.BLUE, config.Color.BOLD))

    while True:
        try:
            query = input(
                ui.c(
                    f"  Enter {cfg.singular.lower()} name to search Modrinth & CurseForge (Enter to go back): ",
                    config.Color.BOLD,
                )
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not query:
            print()
            return

        page = 0
        used_fallback = False

        while True:
            print(
                ui.c(
                    f"\n  Searching {cfg.label} (page {page + 1}) for \"{query}\"...",
                    config.Color.CYAN,
                )
            )
            results, mr_count, cf_count = run_catalog_search(
                query, cfg, ignore_version=used_fallback, page=page
            )

            # Offer version fallback per platform if EITHER active catalog returned zero results on page 1.
            if page == 0 and not used_fallback and cfg.allow_version_fallback:
                mr_empty = mr_count == 0
                cf_empty = bool(config.CURSEFORGE_API_KEY) and cf_count == 0
                if mr_empty and cf_empty:
                    print(
                        ui.c(
                            f"  No {cfg.label.lower()} tagged for MC {cfg.mc_version} matched \"{query}\".",
                            config.Color.YELLOW,
                        )
                    )
                    try:
                        fb = input(
                            ui.c("  Search across ALL Minecraft versions instead? (y/n): ", config.Color.BOLD)
                        ).strip().lower()
                    except (KeyboardInterrupt, EOFError):
                        print()
                        return
                    if fb in ("y", "yes"):
                        used_fallback = True
                        results, mr_count, cf_count = run_catalog_search(
                            query, cfg, ignore_version=True, page=0
                        )
                elif mr_empty or cf_empty:
                    empty_name = "Modrinth" if mr_empty else "CurseForge"
                    try:
                        fb = input(
                            ui.c(
                                f"  {empty_name} had no MC {cfg.mc_version} matches. "
                                f"Also search {empty_name} across all versions? (y/n): ",
                                config.Color.BOLD,
                            )
                        ).strip().lower()
                    except (KeyboardInterrupt, EOFError):
                        print()
                        return
                    if fb in ("y", "yes"):
                        extra_res, ex_mr, ex_cf = run_catalog_search(
                            query,
                            cfg,
                            ignore_version=True,
                            page=0,
                            search_mr=mr_empty,
                            search_cf=cf_empty,
                        )
                        seen = {(r["platform"], r["id"]) for r in results}
                        for er in extra_res:
                            if (er["platform"], er["id"]) not in seen:
                                results.append(er)
                                seen.add((er["platform"], er["id"]))
                        results = _sort_search_results(results, query)
                        mr_count += ex_mr
                        cf_count += ex_cf

            if not results:
                if page > 0:
                    print(ui.c("  No more results on this page.\n", config.Color.YELLOW))
                    page -= 1
                    continue
                print(ui.c(f"  No {cfg.label.lower()} found matching \"{query}\".\n", config.Color.YELLOW))
                break

            sep = ui.g("•", "|")
            ver_tag = "all MC versions" if used_fallback else f"MC {cfg.mc_version}"
            ui.print_section_header(
                f"{cfg.label.upper()} RESULTS FOR \"{query}\" (Page {page + 1})",
                len(results),
                config.Color.BLUE,
                f"{cfg.label} only {sep} {ver_tag}",
            )

            for idx, res in enumerate(results, start=1):
                is_mr = res["platform"] == "modrinth"
                plat_badge = (
                    ui.c("[Modrinth]", config.Color.GREEN, config.Color.BOLD)
                    if is_mr
                    else ui.c("[CurseForge]", config.Color.MAGENTA, config.Color.BOLD)
                )
                matched, match_kind = scanner.find_installed_item(
                    items,
                    res["platform"],
                    project_id=res["id"],
                    slug=res["slug"],
                    title=res["name"],
                    allow_fuzzy_pack_stem=(cfg.key != "mods"),
                )
                if matched and match_kind == "probable_stem":
                    inst_badge = f" {ui.c('[MAYBE INSTALLED]', config.Color.YELLOW, config.Color.BOLD)}"
                elif matched:
                    inst_badge = f" {ui.c('[INSTALLED]', config.Color.CYAN, config.Color.BOLD)}"
                else:
                    inst_badge = ""
                fb_badge = (
                    f" {ui.c('[ALL VER]', config.Color.YELLOW)}" if res.get("ignore_version") else ""
                )
                dl_str = ui.format_downloads(res["downloads"])

                author_meta = f"by {res['author']} {sep} {dl_str} downloads"
                print(
                    f"  {ui.c(f'[{idx:>2}]', config.Color.BOLD)} {plat_badge} "
                    f"{ui.c(res['name'], config.Color.BOLD)}{inst_badge}{fb_badge}  "
                    f"{ui.c(author_meta, config.Color.GRAY)}"
                )
                if res["summary"]:
                    print(f"       {ui.c(ui.truncate(res['summary'], max(40, ui.term_width() - 10)), config.Color.DIM)}")

            has_next = mr_count == config.SEARCH_PAGE_SIZE or cf_count == config.SEARCH_PAGE_SIZE
            nav_hints = ["'i #' info/changelog", "'v #' versions"]
            if has_next:
                nav_hints.append("'n' next")
            if page > 0:
                nav_hints.append("'p' prev")
            nav_hints.extend(["'s' search again", "'b' back"])
            print()

            stay_on_page = True
            while stay_on_page:
                try:
                    pick = input(
                        ui.c(
                            f"  Pick (1-{len(results)}) install, {', '.join(nav_hints)}: ",
                            config.Color.BOLD,
                        )
                    ).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    return

                if not pick or pick in ("b", "back"):
                    print()
                    return
                if pick in ("q", "quit"):
                    print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
                    sys.exit(0)
                if pick == "s":
                    print()
                    stay_on_page = False
                    page = -1
                    break
                if pick == "n" and has_next:
                    page += 1
                    stay_on_page = False
                    break
                if pick == "p" and page > 0:
                    page -= 1
                    stay_on_page = False
                    break
                if pick.startswith("i ") or pick.startswith("info "):
                    num_i = ui.parse_positive_int(pick.split(None, 1)[1].strip())
                    if num_i is not None and 1 <= num_i <= len(results):
                        show_project_details_card(results[num_i - 1], cfg)
                    else:
                        print(ui.c(f"  Enter e.g. 'i 1' (1-{len(results)}).", config.Color.YELLOW))
                    continue
                if pick.startswith("v ") or pick.startswith("ver "):
                    num_v = ui.parse_positive_int(pick.split(None, 1)[1].strip())
                    if num_v is not None and 1 <= num_v <= len(results):
                        sel = results[num_v - 1]
                        existing, mk = scanner.find_installed_item(
                            items, sel["platform"], project_id=sel["id"], slug=sel["slug"], title=sel["name"]
                        )
                        replaces = existing if (existing and mk in ("project_id", "id")) else None
                        choose_version_and_install(
                            sel["platform"],
                            sel["id"],
                            sel["name"],
                            sel["url"],
                            items,
                            cfg,
                            cat_state=cat_state,
                            replaces_item=replaces,
                            cfg_data=cfg_data,
                        )
                    else:
                        print(ui.c(f"  Enter e.g. 'v 1' (1-{len(results)}).", config.Color.YELLOW))
                    continue

                num = ui.parse_positive_int(pick)
                if num is not None and 1 <= num <= len(results):
                    install_search_result(
                        results[num - 1], items, cfg, cat_state=cat_state, cfg_data=cfg_data
                    )
                else:
                    print(
                        ui.c(
                            f"  Invalid selection. Enter 1-{len(results)}, 'i #', 'v #', 's', or 'b'.",
                            config.Color.YELLOW,
                        )
                    )

            if page < 0:
                break


def _strip_html_basic(text: str) -> str:
    """Strip simple HTML tags from CurseForge changelogs safely without dependencies."""
    cleaned = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return cleaned.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')


def fetch_project_details(result: dict[str, Any], cfg: config.ContentConfig) -> dict[str, Any]:
    """Fetch extended metadata (license, sides, categories, changelog snippet) for a search result."""
    platform = result["platform"]
    pid = result["id"]
    details: dict[str, Any] = {
        "name": result["name"],
        "author": result.get("author", "unknown"),
        "platform": platform,
        "summary": result.get("summary", ""),
        "downloads": result.get("downloads", 0),
        "url": result.get("url", ""),
        "license": "unknown",
        "client_side": "unknown",
        "server_side": "unknown",
        "categories": [],
        "game_versions": [],
        "changelog": "",
        "latest_version": "",
    }
    if platform == "modrinth":
        proj = http_api.http_json(f"https://api.modrinth.com/v2/project/{pid}")
        if isinstance(proj, dict):
            details["summary"] = proj.get("description") or details["summary"]
            lic = proj.get("license")
            if isinstance(lic, dict):
                details["license"] = lic.get("id") or lic.get("name") or "unknown"
            elif isinstance(lic, str):
                details["license"] = lic
            details["client_side"] = str(proj.get("client_side") or "unknown")
            details["server_side"] = str(proj.get("server_side") or "unknown")
            details["categories"] = list(proj.get("categories") or [])[:8]
            details["game_versions"] = list(proj.get("game_versions") or [])[-10:]
            details["downloads"] = int(proj.get("downloads") or details["downloads"])
        try:
            params = urllib.parse.urlencode({"loaders": json.dumps(list(cfg.modrinth_loaders))})
            vers = http_api.http_json(f"https://api.modrinth.com/v2/project/{pid}/version?{params}")
            if isinstance(vers, list) and vers:
                best = vers[0]
                details["latest_version"] = str(best.get("version_number") or "")
                details["changelog"] = str(best.get("changelog") or "").strip()
        except Exception:
            pass
    elif config.CURSEFORGE_API_KEY:
        headers = {"x-api-key": config.CURSEFORGE_API_KEY}
        resp = http_api.http_json(f"https://api.curseforge.com/v1/mods/{pid}", headers=headers)
        mod = resp.get("data") if isinstance(resp, dict) else None
        if isinstance(mod, dict):
            details["summary"] = mod.get("summary") or details["summary"]
            details["downloads"] = int(mod.get("downloadCount") or details["downloads"])
            cats = mod.get("categories") or []
            details["categories"] = [str(ct.get("name")) for ct in cats if isinstance(ct, dict) and ct.get("name")][:8]
            latest_files = mod.get("latestFiles") or []
            if latest_files and isinstance(latest_files[0], dict):
                lf = latest_files[0]
                details["latest_version"] = str(lf.get("displayName") or lf.get("fileName") or "")
                details["game_versions"] = list(lf.get("gameVersions") or [])[:10]
                fid = lf.get("id")
                if fid:
                    try:
                        cl_resp = http_api.http_json(
                            f"https://api.curseforge.com/v1/mods/{pid}/files/{fid}/changelog",
                            headers=headers,
                        )
                        if isinstance(cl_resp, dict) and cl_resp.get("data"):
                            details["changelog"] = _strip_html_basic(str(cl_resp["data"])).strip()
                    except Exception:
                        pass
    return details


def show_project_details_card(result: dict[str, Any], cfg: config.ContentConfig) -> None:
    """Display a formatted details & changelog card for a catalog search entry."""
    try:
        with ui.Spinner(f"Fetching details for {result['name']}..."):
            info = fetch_project_details(result, cfg)
    except Exception as err:
        print(ui.c(f"\n  [!] Could not load project details: {err}\n", config.Color.RED))
        return

    accent = config.Color.GREEN if info["platform"] == "modrinth" else config.Color.MAGENTA
    print("\n" + ui.c(ui.rule(heavy=False), accent))
    print(ui.c(f"  {info['name']}  ({info['platform'].capitalize()})", accent, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=False), accent))
    print(f"  Author    : {info['author']}")
    print(f"  Downloads : {ui.format_downloads(int(info['downloads']))}")
    if info["license"] != "unknown":
        print(f"  License   : {info['license']}")
    if info["client_side"] != "unknown" or info["server_side"] != "unknown":
        print(f"  Support   : client={info['client_side']}  server={info['server_side']}")
    if info["categories"]:
        print(f"  Tags      : {', '.join(info['categories'])}")
    if info["game_versions"]:
        print(f"  MC Ver    : {', '.join(str(v) for v in info['game_versions'][:10])}")
    print(f"  Page      : {ui.c(info['url'], config.Color.BLUE)}")
    if info["summary"]:
        print(f"\n  {ui.truncate(info['summary'], max(60, ui.term_width() * 2))}")
    if info["changelog"]:
        print(ui.c(f"\n  Latest Changelog ({info['latest_version'] or 'latest'}):", config.Color.BOLD))
        cl_lines = [ln.strip() for ln in info["changelog"].splitlines() if ln.strip()][:8]
        for ln in cl_lines:
            print(f"    {ui.c(ui.truncate(ln, max(40, ui.term_width() - 8)), config.Color.GRAY)}")
    print()


def fetch_project_versions(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    cfg: config.ContentConfig,
    include_all_versions: bool = False,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Fetch up to `limit` selectable install specs (latest first) for version picking/downgrade."""
    specs: list[dict[str, Any]] = []
    default_ext = cfg.extensions[0]

    if platform == "modrinth":
        params_d: dict[str, str] = {"loaders": json.dumps(list(cfg.modrinth_loaders))}
        if not include_all_versions:
            params_d["game_versions"] = json.dumps([cfg.mc_version])
        vers = http_api.http_json(
            f"https://api.modrinth.com/v2/project/{project_id}/version?{urllib.parse.urlencode(params_d)}"
        )
        raw_list = vers if isinstance(vers, list) else []
        raw_list = sorted(raw_list, key=lambda v: v.get("date_published") or "", reverse=True)
        for v_obj in raw_list[:limit]:
            spec = deps._build_modrinth_install_spec(v_obj, project_id, item_name, cfg)
            if spec:
                spec["date_published"] = str(v_obj.get("date_published") or "")[:10]
                specs.append(spec)
    elif config.CURSEFORGE_API_KEY:
        cf_params: dict[str, Any] = {"pageSize": max(20, limit)}
        if not include_all_versions:
            cf_params["gameVersion"] = cfg.mc_version
        if cfg.curseforge_loader_id is not None:
            cf_params["modLoaderType"] = cfg.curseforge_loader_id
        resp = http_api.http_json(
            f"https://api.curseforge.com/v1/mods/{project_id}/files?{urllib.parse.urlencode(cf_params)}",
            headers={"x-api-key": config.CURSEFORGE_API_KEY},
        )
        raw_files = resp.get("data") or []
        if not include_all_versions:
            raw_files = [f for f in raw_files if platforms._is_cf_file_compatible(f, cfg)]
        raw_files = sorted(raw_files, key=lambda f: f.get("fileDate") or "", reverse=True)
        for f_obj in raw_files[:limit]:
            hv, ha = platforms._extract_cf_hash(f_obj)
            raw_name = f_obj.get("fileName") or f"{item_name}{default_ext}"
            specs.append(
                {
                    "platform": "curseforge",
                    "project_id": project_id,
                    "version_id": None,
                    "file_id": f_obj.get("id"),
                    "name": item_name,
                    "version_label": f_obj.get("displayName") or f_obj.get("fileName", "unknown"),
                    "release_type": config.CF_RELEASE_TYPES.get(f_obj.get("releaseType") or 1, "release"),
                    "game_versions": list(f_obj.get("gameVersions") or []),
                    "loaders": None,
                    "filename": ui.sanitize_filename(raw_name, f"{item_name}{default_ext}"),
                    "download_url": f_obj.get("downloadUrl"),
                    "page_url": f"{base_url}/files/{f_obj['id']}",
                    "hash_value": hv,
                    "hash_algo": ha,
                    "raw_deps": platforms._extract_cf_deps(f_obj, cfg),
                    "date_published": str(f_obj.get("fileDate") or "")[:10],
                    "unstable_fallback": False,
                }
            )
    return specs


def choose_version_and_install(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    items: list[dict[str, Any]],
    cfg: config.ContentConfig,
    cat_state: dict[str, Any] | None = None,
    replaces_item: dict[str, Any] | None = None,
    cfg_data: dict[str, Any] | None = None,
) -> None:
    """Display recent versions for a project and transactionally install or downgrade the chosen one."""
    show_all = False
    while True:
        try:
            with ui.Spinner(f"Loading versions for {item_name}..."):
                specs = fetch_project_versions(
                    platform, project_id, item_name, base_url, cfg, include_all_versions=show_all
                )
        except Exception as err:
            print(ui.c(f"\n  [!] Could not fetch versions: {err}\n", config.Color.RED))
            return

        if not specs and not show_all:
            print(ui.c(f"\n  No versions tagged for MC {cfg.mc_version}.", config.Color.YELLOW))
            try:
                ans = input(ui.c("  Show versions for ALL MC versions instead? (y/n): ", config.Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if ans in ("y", "yes"):
                show_all = True
                continue
            return
        if not specs:
            print(ui.c("\n  No versions found.\n", config.Color.YELLOW))
            return

        current_vid = deps._get_installed_version_id(replaces_item.get(platform)) if replaces_item else None
        current_fid = deps._get_installed_file_id(replaces_item.get(platform)) if replaces_item else None

        scope = "all MC versions" if show_all else f"MC {cfg.mc_version}"
        ui.print_section_header(f"VERSIONS FOR {item_name.upper()}", len(specs), config.Color.BLUE, scope)
        rows: list[list[str]] = []
        for idx, sp in enumerate(specs, start=1):
            is_curr = bool(
                (current_vid and sp.get("version_id") == current_vid)
                or (current_fid and sp.get("file_id") == current_fid)
            )
            ver_txt = sp["version_label"] + (" [CURRENT]" if is_curr else "")
            gvs = ", ".join(str(v) for v in (sp.get("game_versions") or [])[:4])
            rows.append([str(idx), ver_txt, sp["release_type"], sp.get("date_published", ""), gvs])
        ui.print_boxed_table(["#", "Version", "Channel", "Date", "MC Versions"], rows, config.Color.BLUE)

        hint = "'a' toggle all MC" if not show_all else "'f' filter MC"
        try:
            pick = input(ui.c(f"  Pick (1-{len(specs)}) to install, {hint}, 'b' back: ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "a" and not show_all:
            show_all = True
            continue
        if pick == "f" and show_all:
            show_all = False
            continue

        num = ui.parse_positive_int(pick)
        if num is None or num > len(specs):
            print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
            continue

        chosen = dict(specs[num - 1])
        if not chosen.get("download_url"):
            print(ui.c(f"\n  [!] Manual download required: {chosen['page_url']}\n", config.Color.YELLOW))
            continue
        if replaces_item is not None:
            chosen["replaces_path"] = replaces_item["path"]
        # Mark pinned so own-platform checked flag is refreshed after downgrading/pinning.
        chosen["is_pinned"] = True

        _, missing_deps, unavail_deps = deps.resolve_required_dependencies(
            chosen, items, cfg, cfg_data=cfg_data
        )
        if isinstance(chosen.get("dep_tree"), dict) and (missing_deps or unavail_deps):
            print(ui.c("\n  Dependency Tree:", config.Color.BOLD))
            ui.print_dependency_tree(chosen["dep_tree"], indent="    ")

        if unavail_deps:
            print(
                ui.c(
                    f"\n  [!] {len(unavail_deps)} required dependency(s) could not be resolved or are blocked by pin/ignore.",
                    config.Color.RED,
                    config.Color.BOLD,
                )
            )
            try:
                force = input(
                    ui.c("  Force install anyway? (y = force / n = cancel): ", config.Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if force not in ("y", "yes"):
                print(ui.c("  Cancelled.\n", config.Color.GRAY))
                continue

        batch = [chosen] + missing_deps
        if install_files_batch(batch, items, cfg, require_all=True, cat_state=cat_state):
            return
