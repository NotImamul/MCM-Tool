"""MCM core module: updater."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import deps
from . import http_api
from . import instances
from . import local_ops
from . import platforms
from . import scanner
from . import ui

def parse_update_selection(raw: str, max_num: int) -> list[int] | None:
    """
    Parse selective update input into 1-based indices:
      - `1,3,5` or `1-3`: update only those numbered entries
      - `-2` or `-2,-4`: update ALL entries except the excluded ones
    Returns None if invalid.
    """
    cleaned = raw.strip().lower().replace(",", " ")
    tokens = cleaned.split()
    if not tokens:
        return None
    if all(tok.startswith("-") for tok in tokens):
        excluded: set[int] = set()
        for tok in tokens:
            body = tok[1:]
            num = ui.parse_positive_int(body)
            if num is None or num > max_num:
                return None
            excluded.add(num)
        remaining = [i for i in range(1, max_num + 1) if i not in excluded]
        return remaining if remaining else None
    return local_ops.parse_selection_indices(raw, max_num)


def update_items_from_platform(
    cfg: config.ContentConfig,
    cat_state: dict[str, Any],
    platform: str,
    dry_run: bool = False,
    auto_confirm: bool = False,
    cfg_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Preview, selectively choose, resolve required mod dependencies, and atomically apply
    updates from `platform` ('modrinth' or 'curseforge') with collision protection,
    progress bar, backup manifest, and full rollback.
    Returns a structured summary dict suitable for CLI exit codes and `--json` output.
    """
    scanner.sync_category_items(cfg, cat_state)
    plat_checked_key = "mr_checked" if platform == "modrinth" else "cf_checked"
    if not cat_state.get(plat_checked_key):
        platforms.run_update_check(cfg, cat_state)

    summary: dict[str, Any] = {
        "platform": platform,
        "category": cfg.key,
        "mc_version": cfg.mc_version,
        "release_channel": cfg.release_channel,
        "dry_run": dry_run,
        "status": "no_updates",
        "updated": [],
        "deps_installed": [],
        "planned": [],
        "planned_deps": [],
        "unavailable_deps": [],
        "failed": [],
        "manual": [],
        "skipped_pinned_or_ignored": [],
    }

    items: list[dict[str, Any]] = cat_state["items"]
    if not items:
        return summary

    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    other_platform = "curseforge" if platform == "modrinth" else "modrinth"
    other_label = "CurseForge" if platform == "modrinth" else "Modrinth"
    accent = config.Color.GREEN if platform == "modrinth" else config.Color.MAGENTA
    chk, cross, arrow = ui.g("✓", "+"), ui.g("✗", "x"), ui.g("→", "->")

    all_with_updates = sorted(
        (m for m in items if platforms.has_platform_update(m[platform])),
        key=lambda m: m["name"].lower(),
    )
    pinned_or_ignored: list[tuple[dict[str, Any], str]] = []
    to_update: list[dict[str, Any]] = []
    for m in all_with_updates:
        if instances.is_item_ignored(m, cfg_data):
            pinned_or_ignored.append((m, "ignored"))
        elif instances.get_item_pin(m, platform, cfg_data):
            pinned_or_ignored.append((m, f"pinned to {instances.get_item_pin(m, platform, cfg_data)}"))
        else:
            to_update.append(m)

    already_latest: list[dict[str, Any]] = []
    no_dev_update: list[dict[str, Any]] = []
    other_platform_only: list[dict[str, Any]] = []
    unknown_items: list[dict[str, Any]] = []
    lookup_failed_items: list[dict[str, Any]] = []
    failed_or_manual: list[tuple[dict[str, Any], str, str]] = []
    updated_ok: list[tuple[dict[str, Any], str]] = []

    print("\n" + ui.c(ui.rule(heavy=True), accent, config.Color.BOLD))
    ui.print_breadcrumb("Main", cfg.label, f"Update ({platform_label})")
    title_suffix = " [DRY RUN]" if dry_run else ""
    print(
        ui.c(
            f"  UPDATING {cfg.label.upper()} WITH {platform_label.upper()} "
            f"(MC {cfg.mc_version} • {cfg.release_channel}){title_suffix}",
            accent,
            config.Color.BOLD,
        )
    )
    print(ui.c(ui.rule(heavy=True), accent, config.Color.BOLD))

    if pinned_or_ignored:
        summary["skipped_pinned_or_ignored"] = [
            {"name": m["name"], "reason": why} for m, why in pinned_or_ignored
        ]
        print(ui.c(f"\n  Skipped {len(pinned_or_ignored)} pinned/ignored item(s):", config.Color.MAGENTA))
        for m, why in pinned_or_ignored:
            print(f"    {ui.g('◆', '*')} {m['name']}  {ui.c('(' + why + ')', config.Color.GRAY)}")

    downloadable_queue: list[tuple[dict[str, Any], str, str]] = []
    default_ext = cfg.extensions[0]

    for item in to_update:
        info = item[platform]
        dl_url = info.get("download_url")
        raw_dl_name = info.get("download_filename") or f"{item['name']}{default_ext}"
        dl_filename = ui.sanitize_filename(raw_dl_name, f"{item['name']}{default_ext}")
        if not dl_url:
            badge = ui.format_release_badge(info["release_type"])
            reason = (
                "Third-party downloads disabled by author on CurseForge"
                if platform == "curseforge"
                else "No direct download URL provided by Modrinth"
            )
            print(
                f"  [!] {ui.c(item['name'], config.Color.BOLD)} "
                f"{ui.c('-> ' + info['latest_version'], accent)} {badge} ... "
                f"{ui.c('MANUAL DOWNLOAD REQUIRED', config.Color.YELLOW, config.Color.BOLD)}"
            )
            failed_or_manual.append((item, reason, info["url"]))
        else:
            downloadable_queue.append((item, dl_url, dl_filename))

    if downloadable_queue:
        # Check filename collisions BEFORE touching any file on disk.
        claimed_targets: dict[str, dict[str, Any]] = {}
        collision_free_queue: list[tuple[dict[str, Any], str, str]] = []
        existing_by_path = {
            os.path.normcase(str(it["path"].resolve())): it for it in items
        }

        for item, dl_url, dl_filename in downloadable_queue:
            dest_path = cfg.directory / dl_filename
            dest_key = os.path.normcase(str(dest_path.resolve()))
            old_key = os.path.normcase(str(item["path"].resolve()))

            # Collision with another file already in the folder that isn't this item.
            if dest_path.exists() and dest_key != old_key:
                owner = existing_by_path.get(dest_key)
                owner_name = owner["name"] if owner else dest_path.name
                failed_or_manual.append(
                    (
                        item,
                        f"Filename conflict: '{dl_filename}' already belongs to '{owner_name}'",
                        item[platform]["url"],
                    )
                )
                continue

            if dest_key in claimed_targets:
                failed_or_manual.append(
                    (
                        item,
                        f"Batch filename conflict with '{claimed_targets[dest_key]['name']}' ({dl_filename})",
                        item[platform]["url"],
                    )
                )
                continue

            claimed_targets[dest_key] = item
            collision_free_queue.append((item, dl_url, dl_filename))

        downloadable_queue = collision_free_queue

    if downloadable_queue:
        def _plan_deps_for_queue(
            queue: list[tuple[dict[str, Any], str, str]],
        ) -> tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[int, list[dict[str, Any]]],
            dict[int, list[dict[str, Any]]],
        ]:
            u_deps_out: list[dict[str, Any]] = []
            u_unavail_out: list[dict[str, Any]] = []
            blockers_out: dict[int, list[dict[str, Any]]] = {}
            by_item_out: dict[int, list[dict[str, Any]]] = {}

            if not cfg.check_dependencies:
                return u_deps_out, u_unavail_out, blockers_out, by_item_out

            planned_versions: dict[str | int, dict[str, Any]] = {}
            for q_item, _, _ in queue:
                q_info = q_item[platform]
                q_pid = q_info["project_id" if platform == "modrinth" else "mod_id"]
                planned_versions[q_pid] = {
                    "version_id": q_info.get("version_id"),
                    "file_id": q_info.get("file_id"),
                    "name": q_item["name"],
                    "version_label": q_info["latest_version"],
                    "url": q_info["url"],
                    "raw_deps": list(q_info.get("raw_deps") or []),
                }
            chosen_dep_by_key: dict[tuple[str, str | int], dict[str, Any]] = {}
            seen_unavail_keys: set[tuple[str, str]] = set()

            for q_item, _, _ in queue:
                q_info = q_item[platform]
                root_spec = {
                    "platform": platform,
                    "project_id": q_info["project_id" if platform == "modrinth" else "mod_id"],
                    "version_id": q_info.get("version_id"),
                    "page_url": q_info["url"],
                    "raw_deps": q_info.get("raw_deps") or [],
                }
                if not root_spec["raw_deps"]:
                    continue
                _, m_deps, u_deps = deps.resolve_required_dependencies(
                    root_spec,
                    items,
                    cfg,
                    planned_versions=planned_versions,
                    cfg_data=cfg_data,
                )
                item_conflicts: list[dict[str, Any]] = []
                item_deps: list[dict[str, Any]] = []
                for d in m_deps:
                    dk = (d["platform"], d["project_id"])
                    existing_dep = chosen_dep_by_key.get(dk)
                    if existing_dep is None:
                        chosen_dep_by_key[dk] = d
                        u_deps_out.append(d)
                        item_deps.append(d)
                    else:
                        ex_vid = existing_dep.get("version_id")
                        new_vid = d.get("version_id")
                        if ex_vid and new_vid and str(ex_vid) != str(new_vid):
                            item_conflicts.append(
                                {
                                    "name": d["name"],
                                    "reason": f"Conflicting dependency versions across updates ({ex_vid} vs {new_vid})",
                                    "url": d.get("page_url", ""),
                                }
                            )
                        else:
                            item_deps.append(existing_dep)
                by_item_out[id(q_item)] = item_deps
                all_u_deps = list(u_deps) + item_conflicts
                if all_u_deps:
                    blockers_out[id(q_item)] = all_u_deps
                    for u in all_u_deps:
                        uk = (u["name"], u["reason"])
                        if uk not in seen_unavail_keys:
                            seen_unavail_keys.add(uk)
                            u_unavail_out.append(u)
            return u_deps_out, u_unavail_out, blockers_out, by_item_out

        # Resolve required dependencies for all planned updates.
        if cfg.check_dependencies:
            print(ui.c("\n  Checking required dependencies for updates...", config.Color.CYAN))
        update_deps, update_unavail_deps, dep_blockers, deps_by_item = _plan_deps_for_queue(
            downloadable_queue
        )

        # Record preview details in structured summary.
        summary["planned"] = [
            {
                "name": it["name"],
                "from_version": it["installed_version"],
                "to_version": it[platform]["latest_version"],
                "filename": dl_fn,
                "blocked": id(it) in dep_blockers,
            }
            for it, _, dl_fn in downloadable_queue
        ]
        summary["planned_deps"] = [
            {"name": d["name"], "version": d["version_label"], "filename": d["filename"]}
            for d in update_deps
        ]
        summary["unavailable_deps"] = list(update_unavail_deps)

        # Always preview & confirm the batch before modifying any file.
        print(f"\n  {ui.c(f'Planned Updates ({len(downloadable_queue)}):', config.Color.BOLD)}")
        for idx_u, (item, _, dl_filename) in enumerate(downloadable_queue, start=1):
            info = item[platform]
            badge = ui.format_release_badge(info["release_type"])
            blocker = ui.c(" [MISSING DEP]", config.Color.RED, config.Color.BOLD) if id(item) in dep_blockers else ""
            print(
                f"    {ui.c(f'[{idx_u:>2}]', config.Color.BOLD)} {arrow} {ui.c(item['name'], accent, config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)} -> {ui.c(info['latest_version'], accent)} "
                f"{badge}{blocker}  {ui.c('(' + dl_filename + ')', config.Color.DIM)}"
            )

        if update_deps:
            print(f"\n  {ui.c(f'New / Upgraded Dependencies ({len(update_deps)}):', config.Color.BOLD)}")
            for dep in update_deps:
                db = ui.format_release_badge(dep["release_type"])
                print(
                    f"    + {ui.c(dep['name'], config.Color.GREEN, config.Color.BOLD)}  "
                    f"{ui.c(dep['version_label'], config.Color.GREEN)} {db}"
                )

        if update_unavail_deps:
            print(f"\n  {ui.c(f'Unavailable Required Dependencies ({len(update_unavail_deps)}):', config.Color.RED, config.Color.BOLD)}")
            for u in update_unavail_deps:
                print(f"    ! {ui.c(u['name'], config.Color.RED, config.Color.BOLD)}  {ui.c(u['reason'], config.Color.GRAY)}")
                if u.get("url"):
                    print(f"        {ui.c(u['url'], config.Color.BLUE)}")

        if dry_run:
            summary["status"] = "dry_run"
            print(ui.c("\n  [DRY RUN] Preview only — no files were downloaded or modified.\n", config.Color.CYAN, config.Color.BOLD))
            return summary

        selected_subset: list[int] | None = None
        if auto_confirm:
            confirm = "y"
        else:
            try:
                if update_unavail_deps:
                    prompt = (
                        "\n  Proceed? (y = safe only / 1,3 or -2 = select/skip / f = force all / d = dry-run / n = cancel): "
                    )
                elif update_deps:
                    prompt = (
                        f"\n  Apply {len(downloadable_queue)} update(s) + {len(update_deps)} dep(s)? "
                        "(y = all / 1,3 or -2 = select/skip / o = updates only / d = dry-run / n = cancel): "
                    )
                else:
                    prompt = (
                        f"\n  Apply {len(downloadable_queue)} update(s)? "
                        "(y = all / 1,3 or -2 = select/skip / d = dry-run / n = cancel): "
                    )
                confirm = input(ui.c(prompt, config.Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                summary["status"] = "cancelled"
                return summary

        if confirm in ("d", "dry", "dry-run"):
            summary["status"] = "dry_run"
            print(ui.c("\n  [DRY RUN] No files were changed.\n", config.Color.CYAN, config.Color.BOLD))
            return summary

        if confirm not in ("y", "yes", "o", "only", "f", "force"):
            selected_subset = parse_update_selection(confirm, len(downloadable_queue))
            if not selected_subset:
                summary["status"] = "cancelled"
                print(ui.c("  Cancelled. No files were changed.\n", config.Color.GRAY))
                return summary
            chosen_indices = set(selected_subset)
            downloadable_queue = [
                t for idx_u, t in enumerate(downloadable_queue, start=1) if idx_u in chosen_indices
            ]
            # Re-resolve dependencies strictly against the SELECTED subset so deselected
            # projects are never falsely assumed to be updating alongside selected mods!
            prev_dep_keys = {(d["platform"], d["project_id"]) for d in update_deps}
            if cfg.check_dependencies:
                print(ui.c("\n  Re-checking dependencies for selected subset...", config.Color.CYAN))
            update_deps, update_unavail_deps, dep_blockers, deps_by_item = _plan_deps_for_queue(
                downloadable_queue
            )
            summary["planned"] = [
                {
                    "name": it["name"],
                    "from_version": it["installed_version"],
                    "to_version": it[platform]["latest_version"],
                    "filename": dl_fn,
                    "blocked": id(it) in dep_blockers,
                }
                for it, _, dl_fn in downloadable_queue
            ]
            summary["planned_deps"] = [
                {"name": d["name"], "version": d["version_label"], "filename": d["filename"]}
                for d in update_deps
            ]
            summary["unavailable_deps"] = list(update_unavail_deps)
            new_dep_keys = {(d["platform"], d["project_id"]) for d in update_deps} - prev_dep_keys
            if new_dep_keys or update_unavail_deps:
                if new_dep_keys:
                    print(ui.c("  Additional dependencies now needed for your selection:", config.Color.YELLOW, config.Color.BOLD))
                    for d in update_deps:
                        if (d["platform"], d["project_id"]) in new_dep_keys:
                            print(f"    + {d['name']} {d['version_label']}")
                if update_unavail_deps:
                    print(ui.c("  Unavailable dependencies for your selection:", config.Color.RED, config.Color.BOLD))
                    for u in update_unavail_deps:
                        print(f"    ! {u['name']}: {u['reason']}")
                try:
                    reconfirm = input(
                        ui.c(
                            "  Continue with selected subset? (y = safe only / f = force / n = cancel): ",
                            config.Color.BOLD,
                        )
                    ).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    summary["status"] = "cancelled"
                    return summary
                if reconfirm not in ("y", "yes", "f", "force"):
                    summary["status"] = "cancelled"
                    print(ui.c("  Cancelled. No files were changed.\n", config.Color.GRAY))
                    return summary
                confirm = reconfirm
            else:
                confirm = "y"

        install_deps_too = bool(update_deps) and confirm in ("y", "yes", "f", "force")
        if update_unavail_deps and confirm in ("y", "yes"):
            id_field = "project_id" if platform == "modrinth" else "mod_id"
            removed_ids: set[int] = set(dep_blockers.keys())
            removed_pids: set[str | int] = {
                it[platform][id_field]
                for it, _, _ in downloadable_queue
                if id(it) in removed_ids
            }
            # Also skip any update whose required deps include a skipped planned update.
            while True:
                newly_removed = False
                for it, _, _ in downloadable_queue:
                    if id(it) in removed_ids:
                        continue
                    req_pids = {
                        d.get("project_id")
                        for d in (it[platform].get("raw_deps") or [])
                        if d.get("project_id") is not None
                    }
                    if req_pids & removed_pids:
                        removed_ids.add(id(it))
                        removed_pids.add(it[platform][id_field])
                        newly_removed = True
                if not newly_removed:
                    break

            for it, _, _ in downloadable_queue:
                if id(it) in removed_ids:
                    reason = (
                        "Skipped due to unavailable required dependency"
                        if id(it) in dep_blockers
                        else "Skipped because a required planned dependency was skipped"
                    )
                    failed_or_manual.append((it, reason, it[platform]["url"]))

            downloadable_queue = [
                t for t in downloadable_queue if id(t[0]) not in removed_ids
            ]
            if not downloadable_queue:
                summary["status"] = "failed"
                summary["failed"] = [
                    {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
                ]
                print(ui.c("\n  No updates remaining after skipping blocked items.\n", config.Color.YELLOW))
                return summary

            # Keep only dependencies actually needed by the remaining updates.
            kept_dep_keys: set[tuple[str, str | int]] = set()
            filtered_deps: list[dict[str, Any]] = []
            for it, _, _ in downloadable_queue:
                for d in deps_by_item.get(id(it), []):
                    dk = (d["platform"], d["project_id"])
                    if dk not in kept_dep_keys:
                        kept_dep_keys.add(dk)
                        filtered_deps.append(d)
            update_deps = filtered_deps
            install_deps_too = bool(update_deps)

        # Build one unified transaction covering BOTH required dependencies AND updates.
        tx_entries: list[dict[str, Any]] = []
        tx_dest_owners: dict[str, str] = {}
        update_old_paths = {
            os.path.normcase(str(it["path"].resolve())): it["name"]
            for it, _, _ in downloadable_queue
        }

        if install_deps_too and update_deps:
            seen_dep_tx: set[tuple[str, str | int, str]] = set()
            for dep in update_deps:
                dep_fname = ui.sanitize_filename(dep["filename"], f"{dep['name']}{default_ext}")
                dep_copy = dict(dep)
                dep_copy["filename"] = dep_fname
                dk = (dep_copy["platform"], dep_copy["project_id"], os.path.normcase(dep_fname))
                if dk in seen_dep_tx:
                    continue
                seen_dep_tx.add(dk)
                dest_path = cfg.directory / dep_fname
                dest_key = os.path.normcase(str(dest_path.resolve()))
                replaces_path: Path | None = dep_copy.get("replaces_path")
                if dest_key in tx_dest_owners:
                    print(
                        ui.c(
                            f"\n  [!] Filename collision in update transaction: '{dep_fname}' "
                            f"is claimed by both '{tx_dest_owners[dest_key]}' and '{dep_copy['name']}'. "
                            "Aborting without changes.\n",
                            config.Color.RED,
                            config.Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "filename collision", "url": dep_copy.get("page_url", "")})
                    return summary
                if dest_key in update_old_paths and (
                    replaces_path is None
                    or os.path.normcase(str(replaces_path.resolve())) != dest_key
                ):
                    print(
                        ui.c(
                            f"\n  [!] Dependency '{dep_copy['name']}' ({dep_fname}) conflicts with "
                            f"updating '{update_old_paths[dest_key]}'. Aborting without changes.\n",
                            config.Color.RED,
                            config.Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "conflicts with planned update path", "url": dep_copy.get("page_url", "")})
                    return summary
                if dest_path.exists() and (
                    replaces_path is None or not ui.same_path(dest_path, replaces_path)
                ):
                    print(
                        ui.c(
                            f"\n  [!] Dependency '{dep_copy['name']}' ({dep_fname}) conflicts with "
                            f"an existing file in {cfg.directory.name}{os.sep}. Aborting without changes.\n",
                            config.Color.RED,
                            config.Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "conflicts with existing file", "url": dep_copy.get("page_url", "")})
                    return summary
                tx_dest_owners[dest_key] = dep_copy["name"]
                tx_entries.append(
                    {
                        "kind": "dep",
                        "spec": dep_copy,
                        "dl_url": dep_copy["download_url"],
                        "dl_filename": dep_fname,
                        "hash_value": dep_copy.get("hash_value"),
                        "hash_algo": dep_copy.get("hash_algo"),
                        "old_path": replaces_path,
                        "allow_overwrite_dest": False,
                        "name": dep_copy["name"],
                        "version_label": dep_copy["version_label"],
                        "release_type": dep_copy["release_type"],
                        "url": dep_copy.get("page_url", ""),
                    }
                )

        for item, dl_url, dl_filename in downloadable_queue:
            info = item[platform]
            dest_path = cfg.directory / dl_filename
            dest_key = os.path.normcase(str(dest_path.resolve()))
            if dest_key in tx_dest_owners:
                print(
                    ui.c(
                        f"\n  [!] Filename collision in update transaction: '{dl_filename}' "
                        f"is claimed by both '{tx_dest_owners[dest_key]}' and '{item['name']}'. "
                        "Aborting without changes.\n",
                        config.Color.RED,
                        config.Color.BOLD,
                    )
                )
                summary["status"] = "failed"
                summary["failed"].append({"name": item["name"], "reason": "filename collision", "url": info["url"]})
                return summary
            tx_dest_owners[dest_key] = item["name"]
            tx_entries.append(
                {
                    "kind": "update",
                    "item": item,
                    "dl_url": dl_url,
                    "dl_filename": dl_filename,
                    "hash_value": info.get("hash_value"),
                    "hash_algo": info.get("hash_algo"),
                    "old_path": item["path"],
                    "allow_overwrite_dest": False,
                    "name": item["name"],
                    "version_label": info["latest_version"],
                    "release_type": info["release_type"],
                    "url": info["url"],
                }
            )

        # Step 1: Ensure directories exist safely.
        try:
            cfg.directory.mkdir(parents=True, exist_ok=True)
            backup_dir = backups.create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_{platform}")
        except OSError as err:
            print(ui.c(f"\n  [!] Could not prepare update/backup directories: {err}\n", config.Color.RED))
            summary["status"] = "failed"
            summary["failed"].append({"name": cfg.label, "reason": str(err), "url": ""})
            return summary

        print(ui.c(f"\n  Old files will be backed up to: {backup_dir}\n", config.Color.GRAY))

        # Step 2: Download ALL dependencies + updates concurrently BEFORE touching disk.
        active_temps: list[Path] = []
        temp_lock = threading.Lock()
        aborted = False
        cleanup_temps = True

        progress = ui.DownloadProgressTracker(len(tx_entries))

        def download_task(
            entry: dict[str, Any],
        ) -> tuple[dict[str, Any], Path | None, Path, str | None]:
            dl_filename = entry["dl_filename"]
            dest_path = cfg.directory / dl_filename
            temp_path = http_api.make_unique_temp_path(cfg.directory, dl_filename)
            with temp_lock:
                active_temps.append(temp_path)
            try:
                http_api.download_file(
                    entry["dl_url"],
                    temp_path,
                    expected_hash=entry.get("hash_value"),
                    hash_algo=entry.get("hash_algo"),
                    validate_zip=dl_filename.lower().endswith((".zip", ".jar")),
                    progress=progress,
                )
                progress.mark_file_done()
                return entry, temp_path, dest_path, None
            except Exception as err:
                progress.mark_file_done()
                temp_path.unlink(missing_ok=True)
                return entry, None, dest_path, str(err)

        workers = min(config.DOWNLOAD_WORKERS, len(tx_entries))
        downloaded_entries: list[tuple[dict[str, Any], Path, Path]] = []
        download_failures: list[tuple[dict[str, Any], str]] = []

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(download_task, entry) for entry in tx_entries]
                for idx, fut in enumerate(as_completed(futures), start=1):
                    entry, temp_path, dest_path, err = fut.result()
                    progress.finish()
                    badge = ui.format_release_badge(entry["release_type"])
                    tag = "DEP " if entry["kind"] == "dep" else ""
                    if err or not temp_path:
                        print(
                            f"  [{idx}/{len(tx_entries)}] {tag}{ui.c(entry['name'], config.Color.BOLD)} "
                            f"{ui.c('-> ' + entry['version_label'], accent)} {badge} ... "
                            f"{ui.c(f'FAILED {cross}', config.Color.RED, config.Color.BOLD)}  {ui.c(err or '', config.Color.GRAY)}"
                        )
                        download_failures.append((entry, err or "Download failed"))
                    else:
                        downloaded_entries.append((entry, temp_path, dest_path))
                        print(
                            f"  [{idx}/{len(tx_entries)}] {tag}{ui.c(entry['name'], config.Color.CYAN)}  "
                            f"{ui.c('downloaded & verified', config.Color.GRAY)}"
                        )
            cleanup_temps = bool(download_failures) or not downloaded_entries
        except KeyboardInterrupt:
            progress.finish()
            aborted = True
            print(ui.c("\n  [!] Update interrupted — cleaning up temporary files...", config.Color.YELLOW))
        except Exception as err:
            progress.finish()
            aborted = True
            print(ui.c(f"\n  [!] Unexpected update error ({err}) — cleaning up temporary files...", config.Color.RED))
        finally:
            progress.finish()
            if cleanup_temps:
                for tp in active_temps:
                    try:
                        tp.unlink(missing_ok=True)
                    except OSError:
                        pass

        if aborted:
            backups.cleanup_empty_dir(backup_dir)
            summary["status"] = "failed"
            summary["failed"].append({"name": cfg.label, "reason": "Update interrupted or errored", "url": ""})
            return summary

        if download_failures:
            for entry, reason in download_failures:
                target_obj = (
                    entry["item"]
                    if entry["kind"] == "update"
                    else {"name": f"{entry['name']} (dependency)"}
                )
                failed_or_manual.append((target_obj, reason, entry["url"]))
            print(
                ui.c(
                    f"\n  [!] Transaction aborted: {len(download_failures)} file(s) failed to download. "
                    "Nothing was modified so your Minecraft setup stays consistent.\n",
                    config.Color.RED,
                    config.Color.BOLD,
                )
            )
            backups.cleanup_empty_dir(backup_dir)
            summary["status"] = "failed"
            summary["failed"] = [
                {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
            ]
            return summary

        # Step 3: Commit ALL dependencies + updates atomically with shared rollback.
        swaps: list[backups._SwapRecord] = []
        commit_error: str | None = None
        commit_failed_entry: dict[str, Any] | None = None
        commit_fatal_exc: BaseException | None = None

        for entry, temp_path, dest_path in downloaded_entries:
            try:
                rec = backups.atomic_replace_with_backup(
                    old_path=entry["old_path"],
                    temp_path=temp_path,
                    dest_path=dest_path,
                    backup_dir=backup_dir,
                    allow_overwrite_dest=entry["allow_overwrite_dest"],
                )
                swaps.append(rec)
            except BaseException as fs_err:
                commit_error = (
                    "interrupted by user"
                    if isinstance(fs_err, KeyboardInterrupt)
                    else str(fs_err)
                )
                commit_failed_entry = entry
                if not isinstance(fs_err, Exception):
                    commit_fatal_exc = fs_err
                break

        if commit_error is not None:
            print(
                ui.c(
                    f"\n  [!] Update failed during file swap ({commit_failed_entry['name'] if commit_failed_entry else 'unknown'}: "
                    f"{commit_error}). Rolling back all changes...",
                    config.Color.RED,
                    config.Color.BOLD,
                )
            )
            for rec in reversed(swaps):
                for rb_err in backups._restore_swap(rec):
                    print(ui.c(f"      [!] Rollback warning: {rb_err}", config.Color.RED))
            for _, tp, _ in downloaded_entries:
                tp.unlink(missing_ok=True)
            backups.cleanup_empty_dir(backup_dir)
            if commit_failed_entry is not None and commit_fatal_exc is None:
                target_obj = (
                    commit_failed_entry["item"]
                    if commit_failed_entry["kind"] == "update"
                    else {"name": f"{commit_failed_entry['name']} (dependency)"}
                )
                failed_or_manual.append((target_obj, commit_error, commit_failed_entry["url"]))
            print(ui.c("      All original files restored.\n", config.Color.YELLOW))
            if commit_fatal_exc is not None:
                raise commit_fatal_exc
            summary["status"] = "failed"
            summary["failed"] = [
                {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
            ]
            return summary

        # Step 4: Mutate in-memory state ONLY after every swap succeeded.
        other_checked_key = "cf_checked" if platform == "modrinth" else "mr_checked"
        for entry, _, dest_path in downloaded_entries:
            badge = ui.format_release_badge(entry["release_type"])
            if entry["kind"] == "dep":
                spec = entry["spec"]
                old_path = entry["old_path"]
                dep_plat_label = "Modrinth" if spec["platform"] == "modrinth" else "CurseForge"
                new_entry = scanner.build_item_entry(dest_path, cfg, compute_hashes=False)
                if scanner.is_generic_version(new_entry["installed_version"]):
                    new_entry["installed_version"] = spec["version_label"]
                new_entry["updated_via"] = f"Installed ({dep_plat_label})"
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
                summary["deps_installed"].append(
                    {"name": spec["name"], "filename": spec["filename"], "version": spec["version_label"]}
                )
                print(
                    f"  {chk} {ui.c(spec['name'], config.Color.GREEN, config.Color.BOLD)}  "
                    f"{ui.c(f'DEP INSTALLED {chk}', config.Color.GREEN, config.Color.BOLD)}  "
                    f"{ui.c('(' + spec['filename'] + ')', config.Color.DIM)}"
                )
            else:
                item = entry["item"]
                info = item[platform]
                meta = scanner.read_item_metadata(dest_path, cfg)
                new_ver = meta["version"]
                if scanner.is_generic_version(new_ver):
                    new_ver = info["latest_version"]

                # Rebuild clean platform metadata (never leave stale hashes/links or fake the other platform!).
                fresh_spec = {
                    "platform": platform,
                    "project_id": info["project_id" if platform == "modrinth" else "mod_id"],
                    "version_id": info.get("version_id"),
                    "file_id": info.get("file_id"),
                    "version_label": info["latest_version"],
                    "release_type": info["release_type"],
                    "game_versions": info.get("game_versions") or [cfg.mc_version],
                    "page_url": info["url"],
                    "hash_value": info.get("hash_value"),
                    "hash_algo": info.get("hash_algo"),
                    "raw_deps": info.get("raw_deps") or [],
                }

                item["path"] = dest_path
                item["filename"] = dest_path.name
                item["name"] = meta["name"]
                item["item_id"] = meta["item_id"]
                item["provides"] = meta["provides"]
                item["mod_entries"] = meta["mod_entries"]
                item["mod_loaders"] = meta.get("mod_loaders", [])
                item["pack_formats"] = meta["pack_formats"]
                item["meta_error"] = meta["meta_error"]
                item["scan_error"] = None
                item["file_sig"] = scanner._file_signature(dest_path)
                item["installed_version"] = new_ver
                item["sha512"] = info.get("hash_value") if info.get("hash_algo") == "sha512" else None
                item["cf_fingerprint"] = None
                item["updated_via"] = platform_label
                item[platform] = deps._build_platform_record_from_spec(fresh_spec, cfg)
                # Clear the other platform's record because the file on disk has changed.
                item[other_platform] = None

                print(
                    f"  {chk} {ui.c(item['name'], config.Color.BOLD)} "
                    f"{ui.c('-> ' + info['latest_version'], accent)} {badge} ... "
                    f"{ui.c(f'UPDATED {chk}', config.Color.GREEN, config.Color.BOLD)}"
                )
                updated_ok.append((item, info["latest_version"]))

        # Write backup manifest recording both replaced and newly added files for full Undo!
        tx_manifest_entries: list[dict[str, Any]] = []
        for (entry, _, _), rec in zip(downloaded_entries, swaps):
            if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
                tx_manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(rec.old_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_old.name,
                    }
                )
            elif rec.backup_dest and rec.backup_dest.exists():
                tx_manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(rec.dest_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_dest.name,
                    }
                )
            else:
                tx_manifest_entries.append(
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(rec.dest_path),
                        "backup_file": None,
                    }
                )
        backups.write_backup_manifest(
            backup_dir, cfg.key, f"update_{platform}", cfg.directory, tx_manifest_entries
        )

        # Files on disk changed, so force a re-check before updating via the other platform.
        cat_state[other_checked_key] = False
        if any(
            entry["kind"] == "dep"
            and (
                entry["spec"].get("is_pinned")
                or entry["spec"].get("unstable_fallback")
                or not deps._check_spec_compatibility(entry["spec"], cfg)
            )
            for entry, _, _ in downloaded_entries
        ):
            cat_state[plat_checked_key] = False
        cat_state["checked"] = False

        backups.cleanup_empty_dir(backup_dir)
    else:
        print(
            ui.c(
                f"  No downloadable {cfg.mc_version} {cfg.label.lower()} updates found on {platform_label}.",
                config.Color.YELLOW,
            )
        )

    # Classify all remaining items accurately (other-platform updates checked FIRST!).
    updated_ids = {id(m) for m, _ in updated_ok}
    failed_ids = {id(m) for m, _, _ in failed_or_manual}

    for item in sorted(items, key=lambda m: m["name"].lower()):
        if id(item) in updated_ids or id(item) in failed_ids or item.get("is_dir"):
            continue

        plat_info = item[platform]
        other_info = item[other_platform]

        if platforms.has_platform_update(other_info):
            other_platform_only.append(item)
        elif (plat_info and plat_info["status"] == "up_to_date") or (
            other_info and other_info["status"] == "up_to_date"
        ):
            already_latest.append(item)
        elif not plat_info and not other_info:
            if item.get("scan_error") or cat_state.get("mr_error") or cat_state.get("cf_error"):
                lookup_failed_items.append(item)
            else:
                unknown_items.append(item)
        else:
            no_dev_update.append(item)

    ui.print_section_header(
        f"UPDATED {cfg.label.upper()} VIA {platform_label.upper()}",
        len(updated_ok),
        config.Color.GREEN,
        f"Saved to {cfg.directory.name}{os.sep}",
    )
    if not updated_ok:
        print(ui.c("  (none)", config.Color.GRAY))
    else:
        for item, new_ver in sorted(updated_ok, key=lambda x: x[0]["name"].lower()):
            print(
                f"  {chk} {ui.c(item['name'], config.Color.GREEN, config.Color.BOLD)}  "
                f"{ui.c('-> ' + new_ver, config.Color.GRAY)}  {ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
            )

    if failed_or_manual:
        ui.print_section_header(
            "SKIPPED / MANUAL / CONFLICT",
            len(failed_or_manual),
            config.Color.YELLOW,
            "Review these items manually",
        )
        for item, reason, url in failed_or_manual:
            print(f"  ! {ui.c(item['name'], config.Color.YELLOW, config.Color.BOLD)}  {ui.c(reason, config.Color.GRAY)}")
            print(f"      {ui.c(url, config.Color.BLUE)}")

    if other_platform_only:
        ui.print_section_header(
            f"AVAILABLE ON {other_label.upper()} (FROM LAST CHECK)",
            len(other_platform_only),
            config.Color.YELLOW,
            f"Run the {other_label} update option (re-check if files changed)",
        )
        for item in other_platform_only:
            other_info = item[other_platform]
            print(
                f"  {arrow} {ui.c(item['name'], config.Color.YELLOW, config.Color.BOLD)}  "
                f"{ui.c(other_info['latest_version'], config.Color.GRAY)}  "
                f"{ui.c(other_info['url'], config.Color.BLUE)}"
            )

    if no_dev_update:
        ui.print_section_header(
            f"NO {cfg.mc_version} UPDATES RELEASED YET ({cfg.release_channel.upper()})",
            len(no_dev_update),
            config.Color.RED,
            f"Identified {cfg.label.lower()} waiting for a developer release",
        )
        for item in no_dev_update:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            note = ui.c(links[0], config.Color.GRAY) if links else ""
            print(
                f"  {cross} {ui.c(item['name'], config.Color.RED, config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)}  {note}"
            )

    if lookup_failed_items:
        ui.print_section_header(
            "COULD NOT VERIFY (API / READ ERROR)",
            len(lookup_failed_items),
            config.Color.RED,
            "Re-run Check for Updates to retry",
        )
        for item in lookup_failed_items:
            print(f"  ! {ui.c(item['name'], config.Color.RED)}  {ui.c('(' + item['filename'] + ')', config.Color.DIM)}")

    if unknown_items:
        ui.print_section_header(
            "UNKNOWN / LOCAL FILES (NOT ON CHECKED PLATFORMS)",
            len(unknown_items),
            config.Color.GRAY,
            "Not identified as waiting for a developer update",
        )
        for item in unknown_items:
            print(f"  ? {ui.c(item['name'], config.Color.GRAY)}  {ui.c('(' + item['filename'] + ')', config.Color.DIM)}")

    if already_latest:
        ui.print_section_header(
            f"ALREADY UP TO DATE FOR {cfg.mc_version}",
            len(already_latest),
            config.Color.CYAN,
            "No update needed",
        )
        for item in already_latest:
            tag = (
                ui.c(f" [updated via {item['updated_via']}]", config.Color.DIM)
                if item["updated_via"]
                else ""
            )
            print(
                f"  {chk} {ui.c(item['name'], config.Color.CYAN, config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)}{tag}"
            )

    print()
    summary["updated"] = [
        {"name": it["name"], "filename": it["filename"], "version": new_v}
        for it, new_v in updated_ok
    ]
    summary["failed"] = [
        {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
    ]
    if updated_ok and failed_or_manual:
        summary["status"] = "partial_failure"
    elif updated_ok:
        summary["status"] = "ok"
    elif failed_or_manual:
        summary["status"] = "failed"
    else:
        summary["status"] = "no_updates"
    return summary
