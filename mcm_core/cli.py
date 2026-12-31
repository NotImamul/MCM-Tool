"""MCM core module: cli."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import diff
from . import doctor
from . import installer
from . import instances
from . import local_ops
from . import lockfile
from . import logs
from . import migrate
from . import modpacks
from . import platforms
from . import scanner
from . import server_export
from . import ui
from . import updater

def backups_and_restore_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """List, inspect, restore (full batch or selected files), and prune `MCM_BACKUPS/`."""
    while True:
        snaps = backups.list_backup_snapshots(settings.backup_root)
        print("\n" + ui.c(ui.rule(heavy=True), config.Color.YELLOW, config.Color.BOLD))
        ui.print_breadcrumb("Main", "Backups & Restore")
        print(ui.c(f"  BACKUPS & RESTORE ({len(snaps)} snapshot(s) in {settings.backup_root.name}{os.sep})", config.Color.YELLOW, config.Color.BOLD))
        print(ui.c(ui.rule(heavy=True), config.Color.YELLOW, config.Color.BOLD))
        if not snaps:
            print(ui.c("  No backup snapshots yet.\n", config.Color.GRAY))
            return

        rows = []
        for idx, s in enumerate(snaps, start=1):
            ts = (s["created_at"][:19].replace("T", " ")) if s["created_at"] else "legacy"
            rows.append([str(idx), ts, s["operation"], str(len(s["entries"])), ui.format_bytes(s["size_bytes"])])
        ui.print_boxed_table(["#", "Date (UTC)", "Operation", "Files", "Size"], rows, config.Color.YELLOW)
        print(f"  {ui.c('[#]', config.Color.BOLD)} Inspect & restore snapshot   {ui.c('[p]', config.Color.RED, config.Color.BOLD)} Prune old snapshots   {ui.c('[b]', config.Color.GRAY, config.Color.BOLD)} Back\n")

        try:
            pick = input(ui.c("  Select option: ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "p":
            try:
                raw_k = input(ui.c("  Keep newest how many snapshots? [5]: ", config.Color.BOLD)).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            keep_n = ui.parse_positive_int(raw_k) if raw_k else 5
            if keep_n is None:
                print(ui.c("  Invalid number.\n", config.Color.YELLOW))
                continue
            rem, freed = backups.prune_backup_snapshots(settings.backup_root, keep_newest=keep_n)
            print(ui.c(f"  Removed {rem} snapshot(s), freed {ui.format_bytes(freed)}.\n", config.Color.GREEN))
            continue

        num = ui.parse_positive_int(pick)
        if num is None or num > len(snaps):
            print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
            continue

        snap = snaps[num - 1]
        ui.print_section_header(snap["name"], len(snap["entries"]), config.Color.YELLOW, snap["operation"])
        ent_rows = []
        for i_e, ent in enumerate(snap["entries"], start=1):
            disp = Path(ent.get("original_path") or ent.get("installed_path") or ent.get("backup_file") or "?").name
            ent_rows.append([str(i_e), ent.get("action", "replaced"), disp])
        ui.print_boxed_table(["#", "Action", "File"], ent_rows, config.Color.YELLOW)
        try:
            ans = input(ui.c("  Restore (a = entire batch / 1,3 = selected files / n = cancel): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if ans == "a":
            ok, msg, warns = backups.restore_backup_snapshot(snap, settings.backup_root)
        elif ans in ("n", "no", "", "b"):
            continue
        else:
            sel = local_ops.parse_selection_indices(ans, len(snap["entries"]))
            if not sel:
                print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
                continue
            ok, msg, warns = backups.restore_backup_snapshot(snap, settings.backup_root, entry_indices=sel)

        print(ui.c(f"\n  {msg}", config.Color.GREEN if ok else config.Color.RED))
        for w in warns:
            print(ui.c(f"  [!] {w}", config.Color.YELLOW))
        if ok:
            for st in states.values():
                st["checked"] = False
                st["mr_checked"] = False
                st["cf_checked"] = False
        print()


def _format_instance_summary(mc_path: Path) -> str:
    """Return a short `MC / Loader` summary peeked safely from `mcm_config.json`."""
    if not mc_path.is_dir():
        return "missing"
    cfg = instances.load_instance_config(mc_path)
    ver = str(cfg.get("mc_version") or "").strip()
    ldr = str(cfg.get("modrinth_loader") or "").strip().capitalize()
    if ver and ldr:
        return f"{ver} / {ldr}"
    if ver:
        return ver
    if ldr:
        return ldr
    return "-"


def switch_instance_menu(settings: config.AppSettings) -> config.AppSettings | None:
    """Full interactive Instance Manager: switch, create, clone, rename, bookmark, and delete."""
    current = settings
    changed = False

    while True:
        inst_list = instances.discover_minecraft_instances()
        missing = instances.list_missing_saved_instances()
        combined = inst_list + [dict(m, _missing="1") for m in missing]

        print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        ui.print_breadcrumb("Main", "Instances")
        print(ui.c("  INSTANCE / PROFILE MANAGER", config.Color.CYAN, config.Color.BOLD))
        print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))

        rows = []
        for idx, inst in enumerate(combined, start=1):
            is_curr = ui.same_path(Path(inst["path"]), current.minecraft_dir)
            is_miss = inst.get("_missing") == "1"
            tag = " [CURRENT]" if is_curr else (" [MISSING]" if is_miss else "")
            meta_txt = "missing folder" if is_miss else _format_instance_summary(Path(inst["path"]))
            rows.append([str(idx), inst["source"], inst["name"] + tag, meta_txt, inst["path"]])
        if rows:
            ui.print_boxed_table(["#", "Source", "Instance", "MC / Loader", "Path"], rows, config.Color.CYAN)
        else:
            print(ui.c("  No instances detected yet. Press [n] to create one!\n", config.Color.YELLOW))

        print(
            f"  {ui.c('[#]', config.Color.CYAN, config.Color.BOLD)} Switch   "
            f"{ui.c('[n]', config.Color.GREEN, config.Color.BOLD)} New   "
            f"{ui.c('[c]', config.Color.BLUE, config.Color.BOLD)} Clone   "
            f"{ui.c('[e]', config.Color.YELLOW, config.Color.BOLD)} Rename   "
            f"{ui.c('[d]', config.Color.RED, config.Color.BOLD)} Delete   "
            f"{ui.c('[v]', config.Color.CYAN, config.Color.BOLD)} Diff   "
            f"{ui.c('[a]', config.Color.MAGENTA, config.Color.BOLD)} Add Path   "
            f"{ui.c('[b]', config.Color.GRAY, config.Color.BOLD)} Back\n"
        )
        try:
            pick = input(ui.c("  Select instance # (or n/c/e/d/v/a/b): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return current if changed else None
        if not pick or pick in ("b", "back"):
            print()
            return current if changed else None
        if pick == "v":
            diff.diff_instances_menu(current)
            continue

        # --- CREATE NEW INSTANCE ---
        if pick == "n":
            try:
                raw_name = input(ui.c("  New instance name: ", config.Color.BOLD)).strip()
                if not raw_name:
                    print(ui.c("  Cancelled (empty name).\n", config.Color.GRAY))
                    continue
                default_dest = instances._default_instances_root() / instances._slugify_instance_name(raw_name)
                raw_dir = input(
                    ui.c(f"  Folder path (Enter = {default_dest}): ", config.Color.BOLD)
                ).strip().strip('"').strip("'")
                ver = instances.prompt_for_mc_version()
                ldr, _cf_id = instances.prompt_for_loader(allow_skip=True)
                ch = instances.prompt_for_release_channel("release")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            ok, msg, entry = instances.create_instance(
                raw_name,
                mc_version=ver,
                loader=ldr,
                release_channel=ch,
                target_dir=Path(raw_dir) if raw_dir else None,
            )
            print(ui.c(f"  {ui.g('✓', '+') if ok else '[!]'} {msg}", config.Color.GREEN if ok else config.Color.RED))
            if ok and entry:
                try:
                    go = input(ui.c("  Switch to this new instance now? (y/n): ", config.Color.BOLD)).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    continue
                if go in ("y", "yes", ""):
                    current = instances.resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                    current.instance_name = entry["name"]
                    return current
            continue

        # --- CLONE EXISTING INSTANCE ---
        if pick == "c":
            if not inst_list:
                print(ui.c("  No existing instances to clone.\n", config.Color.YELLOW))
                continue
            try:
                raw_idx = input(ui.c("  Source instance # to clone: ", config.Color.BOLD)).strip()
                s_num = ui.parse_positive_int(raw_idx)
                if s_num is None or s_num > len(inst_list):
                    print(ui.c("  Invalid source instance #.\n", config.Color.YELLOW))
                    continue
                src_inst = inst_list[s_num - 1]
                new_name = input(ui.c(f"  Name for clone of '{src_inst['name']}': ", config.Color.BOLD)).strip()
                if not new_name:
                    print(ui.c("  Cancelled.\n", config.Color.GRAY))
                    continue
                inc_saves_raw = input(ui.c("  Include worlds (saves/)? (y/N): ", config.Color.BOLD)).strip().lower()
                inc_saves = inc_saves_raw in ("y", "yes")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            ok, msg, entry = instances.clone_instance(
                Path(src_inst["path"]),
                new_name,
                include_saves=inc_saves,
            )
            print(ui.c(f"  {ui.g('✓', '+') if ok else '[!]'} {msg}", config.Color.GREEN if ok else config.Color.RED))
            if ok and entry:
                try:
                    go = input(ui.c("  Switch to the cloned instance now? (y/n): ", config.Color.BOLD)).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    continue
                if go in ("y", "yes"):
                    current = instances.resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                    current.instance_name = entry["name"]
                    return current
            continue

        # --- RENAME INSTANCE ---
        if pick == "e":
            if not combined:
                print(ui.c("  No instances to rename.\n", config.Color.YELLOW))
                continue
            try:
                raw_idx = input(ui.c("  Instance # to rename: ", config.Color.BOLD)).strip()
                r_num = ui.parse_positive_int(raw_idx)
                if r_num is None or r_num > len(combined):
                    print(ui.c("  Invalid instance #.\n", config.Color.YELLOW))
                    continue
                target_inst = combined[r_num - 1]
                new_name = input(ui.c(f"  New name for '{target_inst['name']}': ", config.Color.BOLD)).strip()
                if not new_name:
                    print(ui.c("  Cancelled.\n", config.Color.GRAY))
                    continue
                ren_folder = False
                if (
                    target_inst["source"] in ("MCM", "Saved")
                    and target_inst.get("_missing") != "1"
                    and not instances.is_protected_instance_path(Path(target_inst["path"]))
                ):
                    rf_raw = input(ui.c("  Also rename folder on disk? (y/N): ", config.Color.BOLD)).strip().lower()
                    ren_folder = rf_raw in ("y", "yes")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            old_path = Path(target_inst["path"])
            was_current = ui.same_path(old_path, current.minecraft_dir)
            ok, msg, entry = instances.rename_instance(old_path, new_name, rename_folder=ren_folder)
            print(ui.c(f"  {ui.g('✓', '+') if ok else '[!]'} {msg}", config.Color.GREEN if ok else config.Color.RED))
            if ok and entry and was_current:
                new_path = Path(entry["path"])
                if not ui.same_path(new_path, current.minecraft_dir):
                    current = instances.resolve_startup_settings(minecraft_dir_override=new_path)
                current.instance_name = entry["name"]
                changed = True
            continue

        # --- DELETE / REMOVE INSTANCE ---
        if pick == "d":
            if not combined:
                print(ui.c("  No instances to delete or remove.\n", config.Color.YELLOW))
                continue
            try:
                raw_idx = input(ui.c("  Instance # to delete/remove: ", config.Color.BOLD)).strip()
                d_num = ui.parse_positive_int(raw_idx)
                if d_num is None or d_num > len(combined):
                    print(ui.c("  Invalid instance #.\n", config.Color.YELLOW))
                    continue
                target_inst = combined[d_num - 1]
                t_path = Path(target_inst["path"])
                is_miss = target_inst.get("_missing") == "1"
                print(f"\n  Target: {ui.c(target_inst['name'], config.Color.BOLD)}  ({target_inst['source']})  {t_path}")
                if is_miss:
                    mode = "r"
                else:
                    if target_inst["source"] not in ("MCM", "Saved"):
                        print(
                            ui.c(
                                f"  [!] Warning: This is a {target_inst['source']}-managed folder. "
                                "Deleting files removes it from that launcher too!",
                                config.Color.YELLOW,
                            )
                        )
                    print(
                        f"  {ui.c('[1]', config.Color.YELLOW, config.Color.BOLD)} Remove bookmark only (keep all files)\n"
                        f"  {ui.c('[2]', config.Color.RED, config.Color.BOLD)} Permanently delete folder from disk"
                    )
                    mode_pick = input(ui.c("  Choose (1/2, Enter = cancel): ", config.Color.BOLD)).strip()
                    if mode_pick == "1":
                        mode = "r"
                    elif mode_pick == "2":
                        mode = "p"
                    else:
                        print(ui.c("  Cancelled.\n", config.Color.GRAY))
                        continue

                delete_files = False
                if mode == "p":
                    if instances.is_protected_instance_path(t_path):
                        print(ui.c(f"  [!] Refusing to delete protected folder: {t_path}\n", config.Color.RED))
                        continue
                    confirm = input(
                        ui.c("  Type DELETE (all caps) to permanently erase this folder: ", config.Color.RED, config.Color.BOLD)
                    ).strip()
                    if confirm != "DELETE":
                        print(ui.c("  Cancelled — nothing was deleted.\n", config.Color.GRAY))
                        continue
                    delete_files = True
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            was_current = ui.same_path(t_path, current.minecraft_dir)
            ok, msg = instances.delete_instance(t_path, delete_files=delete_files)
            print(ui.c(f"  {ui.g('✓', '+') if ok else '[!]'} {msg}", config.Color.GREEN if ok else config.Color.RED))
            if ok and delete_files and was_current:
                remaining = instances.discover_minecraft_instances()
                fallback = Path(remaining[0]["path"]) if remaining else instances.detect_minecraft_dir()
                current = instances.resolve_startup_settings(minecraft_dir_override=fallback, noninteractive=True)
                if remaining:
                    current.instance_name = remaining[0]["name"]
                print(ui.c(f"  Switched active session to: {current.minecraft_dir}", config.Color.YELLOW))
                changed = True
            continue

        # --- ADD EXISTING CUSTOM PATH ---
        if pick == "a":
            try:
                raw_path = input(ui.c("  Existing .minecraft/instance path: ", config.Color.BOLD)).strip().strip('"').strip("'")
                if not raw_path:
                    print(ui.c("  Cancelled.\n", config.Color.GRAY))
                    continue
                target = Path(raw_path).expanduser()
                raw_name = input(ui.c(f"  Profile name (Enter = {target.name}): ", config.Color.BOLD)).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                continue
            ok, msg, entry = instances.add_saved_instance(raw_name or target.name, target, source="Saved")
            print(ui.c(f"  {ui.g('✓', '+') if ok else '[!]'} {msg}", config.Color.GREEN if ok else config.Color.RED))
            if ok and entry:
                current = instances.resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                current.instance_name = entry["name"]
                return current
            continue

        # --- SWITCH TO EXISTING INSTANCE # ---
        num = ui.parse_positive_int(pick)
        if num is None or num > len(combined):
            print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
            continue
        chosen = combined[num - 1]
        if chosen.get("_missing") == "1":
            print(ui.c(f"  [!] Folder missing on disk: {chosen['path']} (press [d] to remove bookmark).\n", config.Color.RED))
            continue
        current = instances.resolve_startup_settings(minecraft_dir_override=Path(chosen["path"]))
        current.instance_name = chosen["name"]
        return current


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcm.py",
        description="Minecraft Content Manager (Modrinth + CurseForge CLI)",
    )
    sub = parser.add_subparsers(dest="command")

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dir", dest="mc_dir", default=None, help="Path to .minecraft/instance folder")
        p.add_argument("--mc", dest="mc_version", default=None, help="Target Minecraft version")
        p.add_argument("--loader", dest="loader", default=None, help="Mod loader (fabric/neoforge/forge/quilt)")
        p.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_scan = sub.add_parser("scan", help="Scan & check installed content for updates")
    _add_common(p_scan)
    p_scan.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")

    p_upd = sub.add_parser("update", help="Update installed content from Modrinth or CurseForge")
    _add_common(p_upd)
    p_upd.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")
    p_upd.add_argument("--platform", choices=["modrinth", "curseforge"], default="modrinth")
    p_upd.add_argument("--all", dest="update_all", action="store_true", help="Confirm all safe updates non-interactively")
    p_upd.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview updates without modifying files")

    p_search = sub.add_parser("search", help="Search Modrinth & CurseForge catalogs")
    _add_common(p_search)
    p_search.add_argument("query", help="Search term")
    p_search.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")

    p_doc = sub.add_parser("doctor", help="Run instance health diagnostics")
    _add_common(p_doc)
    p_doc.add_argument("--logs", dest="analyze_logs", action="store_true", help="Also analyze latest.log and crash reports")

    p_logs = sub.add_parser("logs", help="Analyze latest.log, crash reports, and JVM crash logs")
    _add_common(p_logs)
    p_logs.add_argument("--file", dest="log_file", default=None, help="Explicit log/crash report path")

    p_mig = sub.add_parser("migrate", help="Check if installed content is ready for a target Minecraft version")
    _add_common(p_mig)
    p_mig.add_argument("target_mc", help="Target Minecraft version (e.g. 1.21.8)")
    p_mig.add_argument("--channel", dest="channel", default=None, help="Release channel (release/beta/alpha/latest)")
    p_mig.add_argument("--all-categories", dest="all_categories", action="store_true", help="Check mods, resourcepacks, datapacks, and shaderpacks")

    p_diff = sub.add_parser("diff", help="Compare two Minecraft instances side-by-side")
    p_diff.add_argument("instance_a", help="First instance name or path")
    p_diff.add_argument("instance_b", help="Second instance name or path")
    p_diff.add_argument("--categories", default="mods,resourcepacks,shaderpacks", help="Comma-separated categories (or 'all')")
    p_diff.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_lock = sub.add_parser("lock", help="Manage reproducible mcm.lock.json lockfiles")
    lock_sub = p_lock.add_subparsers(dest="lock_action", required=True)
    p_le = lock_sub.add_parser("export", help="Write mcm.lock.json for this instance")
    _add_common(p_le)
    p_le.add_argument("--file", dest="lock_file", default=None, help="Output lockfile path")
    p_le.add_argument("--no-lookup", dest="no_lookup", action="store_true", help="Skip online Modrinth/CurseForge URL lookup")
    p_lc = lock_sub.add_parser("check", help="Verify instance hashes against mcm.lock.json")
    _add_common(p_lc)
    p_lc.add_argument("--file", dest="lock_file", default=None, help="Lockfile path")
    p_la = lock_sub.add_parser("apply", help="Restore missing/modified files from mcm.lock.json")
    _add_common(p_la)
    p_la.add_argument("--file", dest="lock_file", default=None, help="Lockfile path")
    p_la.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview changes without downloading")

    p_bkp = sub.add_parser("backup", help="Manage MCM_BACKUPS snapshots")
    bkp_sub = p_bkp.add_subparsers(dest="backup_action", required=True)
    p_bl = bkp_sub.add_parser("list", help="List snapshots")
    _add_common(p_bl)
    p_br = bkp_sub.add_parser("restore", help="Restore a snapshot by name")
    _add_common(p_br)
    p_br.add_argument("snapshot", help="Snapshot folder name")
    p_bp = bkp_sub.add_parser("prune", help="Delete older snapshots")
    _add_common(p_bp)
    p_bp.add_argument("--keep", type=int, default=5, help="Number of newest snapshots to keep")

    p_exp = sub.add_parser("export", help="Export mods to a Modrinth .mrpack archive or server pack")
    _add_common(p_exp)
    p_exp.add_argument("output", help="Output .mrpack, .zip, or folder path")
    p_exp.add_argument("--include-local", action="store_true", help="Include unmatched JARs in overrides/ (.mrpack)")
    p_exp.add_argument("--server", dest="server_pack", action="store_true", help="Export a server pack (excludes client-only mods)")
    p_exp.add_argument("--no-review", dest="no_review", action="store_true", help="With --server, skip mods whose server side is unknown")

    p_imp = sub.add_parser("import", help="Import a Modrinth .mrpack archive")
    _add_common(p_imp)
    p_imp.add_argument("input", help="Input .mrpack path")
    p_imp.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview without modifying files")
    p_imp.add_argument("--force", dest="force", action="store_true", help="Allow MC version/loader mismatch")

    p_inst = sub.add_parser("instances", help="List, create, clone, rename, bookmark, or delete instances")
    p_inst.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    inst_sub = p_inst.add_subparsers(dest="instances_action", required=False)

    p_il = inst_sub.add_parser("list", help="List detected & saved Minecraft instances")
    p_il.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ic = inst_sub.add_parser("create", help="Create a new MCM-managed instance")
    p_ic.add_argument("name", help="Display name for the new instance")
    p_ic.add_argument("--path", dest="inst_path", default=None, help="Custom folder path (default: ~/.mcm/instances/<slug>)")
    p_ic.add_argument("--mc", dest="mc_version", default=None, help="Target Minecraft version (e.g. 1.21.4)")
    p_ic.add_argument("--loader", dest="loader", default=None, help="Mod loader (fabric/neoforge/forge/quilt)")
    p_ic.add_argument("--channel", dest="channel", default="release", help="Release channel (release/beta/alpha/latest)")
    p_ic.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ir = inst_sub.add_parser("rename", help="Rename an instance profile (and optionally its folder)")
    p_ir.add_argument("target", help="Existing instance name or path")
    p_ir.add_argument("new_name", help="New display name")
    p_ir.add_argument("--rename-folder", action="store_true", help="Also rename the folder on disk (MCM/Saved only)")
    p_ir.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_icl = inst_sub.add_parser("clone", help="Clone an existing instance into a new MCM instance")
    p_icl.add_argument("target", help="Source instance name or path")
    p_icl.add_argument("new_name", help="Name for the cloned instance")
    p_icl.add_argument("--path", dest="inst_path", default=None, help="Custom destination folder")
    p_icl.add_argument("--include-saves", action="store_true", help="Copy saves/ worlds into the clone")
    p_icl.add_argument("--include-backups", action="store_true", help="Copy MCM_BACKUPS/ into the clone")
    p_icl.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_id = inst_sub.add_parser("delete", help="Remove an instance bookmark or delete its folder")
    p_id.add_argument("target", help="Instance name or path")
    p_id.add_argument("--delete-files", action="store_true", help="Permanently delete the folder from disk")
    p_id.add_argument("--yes", action="store_true", help="Confirm permanent deletion in non-interactive mode")
    p_id.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ia = inst_sub.add_parser("add", help="Bookmark an existing Minecraft instance folder")
    p_ia.add_argument("inst_path", help="Path to existing .minecraft/instance directory")
    p_ia.add_argument("--name", dest="name", default=None, help="Profile display name")
    p_ia.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")
    return parser


def run_cli_command(args: argparse.Namespace) -> int:
    """Execute a direct CLI subcommand and return a POSIX exit code."""
    cmd = args.command
    if cmd == "diff":
        as_json = bool(getattr(args, "as_json", False))
        fa = instances.resolve_instance_target(args.instance_a)
        fb = instances.resolve_instance_target(args.instance_b)
        path_a = Path(fa["path"]) if fa else Path(args.instance_a).expanduser()
        path_b = Path(fb["path"]) if fb else Path(args.instance_b).expanduser()
        if not path_a.is_dir():
            msg = f"Instance A folder not found: {path_a}"
            print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stdout if as_json else sys.stderr)
            return 1
        if not path_b.is_dir():
            msg = f"Instance B folder not found: {path_b}"
            print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stdout if as_json else sys.stderr)
            return 1
        cats = [c.strip().lower() for c in str(args.categories).split(",") if c.strip()]
        res = diff.diff_instances(path_a, path_b, categories=cats)
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            diff.print_instance_diff(res)
        return 0

    if cmd == "instances":
        act = getattr(args, "instances_action", None) or "list"
        as_json = bool(getattr(args, "as_json", False))

        if act == "list":
            insts = instances.discover_minecraft_instances()
            missing = instances.list_missing_saved_instances()
            if as_json:
                print(json.dumps(insts, indent=2))
            elif not insts and not missing:
                print("No Minecraft instances detected.")
            else:
                if insts:
                    ui.print_boxed_table(
                        ["Source", "Name", "MC / Loader", "Path"],
                        [[i["source"], i["name"], _format_instance_summary(Path(i["path"])), i["path"]] for i in insts],
                        config.Color.CYAN,
                    )
                if missing:
                    print(ui.c("  Missing saved bookmarks (use `instances delete <name>` to clean up):", config.Color.YELLOW))
                    for m in missing:
                        print(f"    - {m['name']} ({m['path']})")
            return 0

        if act == "create":
            ok, msg, entry = instances.create_instance(
                args.name,
                mc_version=args.mc_version,
                loader=args.loader,
                release_channel=args.channel,
                target_dir=Path(args.inst_path) if args.inst_path else None,
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "add":
            target = Path(args.inst_path).expanduser()
            ok, msg, entry = instances.add_saved_instance(args.name or target.name, target, source="Saved")
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "rename":
            found = instances.resolve_instance_target(args.target)
            if not found:
                msg = f"Instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg, entry = instances.rename_instance(
                Path(found["path"]),
                args.new_name,
                rename_folder=bool(args.rename_folder),
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "clone":
            found = instances.resolve_instance_target(args.target)
            if not found:
                msg = f"Source instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg, entry = instances.clone_instance(
                Path(found["path"]),
                args.new_name,
                target_dir=Path(args.inst_path) if args.inst_path else None,
                include_saves=bool(args.include_saves),
                include_backups=bool(args.include_backups),
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "delete":
            found = instances.resolve_instance_target(args.target)
            if not found:
                msg = f"Instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            if args.delete_files and not args.yes:
                msg = "Refusing to permanently delete instance files without --yes."
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg = instances.delete_instance(Path(found["path"]), delete_files=bool(args.delete_files))
            print(json.dumps({"ok": ok, "message": msg}, indent=2) if as_json else msg)
            return 0 if ok else 1

        return 1

    try:
        settings = instances.resolve_startup_settings(
            minecraft_dir_override=Path(args.mc_dir) if getattr(args, "mc_dir", None) else None,
            mc_version_override=getattr(args, "mc_version", None),
            loader_override=getattr(args, "loader", None),
            noninteractive=True,
        )
    except ValueError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1

    if cmd == "doctor":
        rep = doctor.run_doctor(settings)
        log_rep = logs.analyze_logs(settings.minecraft_dir) if getattr(args, "analyze_logs", False) else None
        if log_rep is not None:
            rep["logs"] = log_rep
        if args.as_json:
            print(json.dumps(rep, indent=2))
        else:
            print(f"Checked {rep['total_checked']} item(s): {rep['errors']} error(s), {rep['warnings']} warning(s).")
            for iss in rep["issues"]:
                print(f"  [{iss['severity'].upper()}] {iss['category']}/{iss['item']}: {iss['message']}")
            if log_rep is not None:
                logs.print_log_report(log_rep)
        log_errs = log_rep["error_count"] if log_rep is not None else 0
        return 1 if (rep["errors"] or log_errs) else 0

    if cmd == "logs":
        exp_file = Path(args.log_file).expanduser() if getattr(args, "log_file", None) else None
        if exp_file is not None and not exp_file.is_file():
            msg = f"Log file not found: {exp_file}"
            print(json.dumps({"ok": False, "message": msg}, indent=2) if args.as_json else msg, file=sys.stdout if args.as_json else sys.stderr)
            return 1
        log_rep = logs.analyze_logs(settings.minecraft_dir, explicit_file=exp_file)
        if args.as_json:
            print(json.dumps(log_rep, indent=2))
        else:
            logs.print_log_report(log_rep)
        return 1 if log_rep["error_count"] else 0

    if cmd == "migrate":
        cats = ["all"] if getattr(args, "all_categories", False) else ["mods"]
        try:
            mig_rep = migrate.check_migration(
                settings,
                args.target_mc,
                loader_override=getattr(args, "loader", None),
                channel=getattr(args, "channel", None),
                categories=cats,
            )
        except ValueError as err:
            print(json.dumps({"ok": False, "message": str(err)}, indent=2) if args.as_json else f"Error: {err}", file=sys.stdout if args.as_json else sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(mig_rep, indent=2))
        else:
            migrate.print_migration_report(mig_rep)
        return 1 if mig_rep["verdict"] in ("blocked", "incomplete_check") else 0

    if cmd == "lock":
        lock_path = Path(args.lock_file).expanduser() if getattr(args, "lock_file", None) else None
        if args.lock_action == "export":
            ok, msg, info = lockfile.export_lockfile(
                settings,
                output_path=lock_path,
                lookup_platforms=not bool(getattr(args, "no_lookup", False)),
            )
            print(json.dumps({"ok": ok, "message": msg, **info}, indent=2) if args.as_json else msg)
            return 0 if ok else 1
        if args.lock_action == "check":
            try:
                status = lockfile.check_lockfile(settings, lock_path=lock_path)
            except (OSError, ValueError, json.JSONDecodeError) as err:
                msg = f"Failed to read lockfile: {err}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if args.as_json else msg, file=sys.stdout if args.as_json else sys.stderr)
                return 1
            if args.as_json:
                print(json.dumps(status, indent=2))
            else:
                lockfile.print_lock_check(status)
            return 0 if status["in_sync"] else 1
        if args.lock_action == "apply":
            try:
                ok, msg, info = lockfile.apply_lockfile(
                    settings,
                    lock_path=lock_path,
                    dry_run=bool(getattr(args, "dry_run", False)),
                )
            except (OSError, ValueError, json.JSONDecodeError) as err:
                ok, msg, info = False, f"Failed to apply lockfile: {err}", {}
            print(json.dumps({"ok": ok, "message": msg, **info}, indent=2) if args.as_json else msg)
            return 0 if ok else 1
        return 1

    if cmd == "backup":
        if args.backup_action == "list":
            snaps = backups.list_backup_snapshots(settings.backup_root)
            if args.as_json:
                print(json.dumps([{k: (str(v) if isinstance(v, Path) else v) for k, v in s.items() if k != "_mtime"} for s in snaps], indent=2))
            else:
                for s in snaps:
                    print(f"{s['name']}  ({len(s['entries'])} entries, {ui.format_bytes(s['size_bytes'])})")
            return 0
        if args.backup_action == "prune":
            if args.keep < 0:
                print("--keep must be 0 or greater.", file=sys.stderr)
                return 1
            rem, freed = backups.prune_backup_snapshots(settings.backup_root, keep_newest=args.keep)
            print(f"Pruned {rem} snapshot(s), freed {ui.format_bytes(freed)}.")
            return 0
        if args.backup_action == "restore":
            snaps = backups.list_backup_snapshots(settings.backup_root)
            match = next((s for s in snaps if s["name"] == args.snapshot), None)
            if not match:
                print(f"Snapshot not found: {args.snapshot}", file=sys.stderr)
                return 1
            ok, msg, warns = backups.restore_backup_snapshot(match, settings.backup_root)
            print(msg)
            for w in warns:
                print(f"  [!] {w}")
            return 0 if ok else 1

    if cmd == "export":
        if getattr(args, "server_pack", False):
            ok, msg, summary = server_export.export_server_pack(
                settings,
                Path(args.output),
                include_review=not bool(getattr(args, "no_review", False)),
            )
            print(json.dumps({"ok": ok, "message": msg, **summary}, indent=2) if args.as_json else msg)
            return 0 if ok else 1
        ok, msg, summary = modpacks.export_mrpack(
            settings, Path(args.output), include_local_overrides=args.include_local
        )
        print(json.dumps(summary, indent=2) if (args.as_json and ok) else msg)
        return 0 if ok else 1

    if cmd == "import":
        ok, msg = modpacks.import_mrpack(
            Path(args.input),
            settings,
            dry_run=args.dry_run,
            allow_mismatch=bool(getattr(args, "force", False)),
        )
        print(msg)
        return 0 if ok else 1

    cat_cfg = next(c for c in settings.content_types if c.key == args.category)
    cat_state = _new_category_state()

    if cmd == "search":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                results, _, _ = installer.run_catalog_search(args.query, cat_cfg, page=0)
            print(json.dumps(results, indent=2))
        else:
            results, _, _ = installer.run_catalog_search(args.query, cat_cfg, page=0)
            for idx, r in enumerate(results, start=1):
                print(f"[{idx}] [{r['platform']}] {r['name']} by {r['author']} ({r['url']})")
        return 0

    if cmd == "scan":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                items = scanner.scan_local_items(cat_cfg, compute_hashes=True, compute_cf_fingerprint=bool(config.CURSEFORGE_API_KEY))
                mr_ok, mr_w, mr_res = platforms.check_modrinth(items, cat_cfg)
                cf_ok, cf_w, cf_res = (
                    platforms.check_curseforge(items, cat_cfg, config.CURSEFORGE_API_KEY)
                    if config.CURSEFORGE_API_KEY
                    else (True, [], {})
                )
            payload = []
            for it in items:
                it["modrinth"] = mr_res.get(id(it))
                it["curseforge"] = cf_res.get(id(it))
                payload.append(
                    {
                        "name": it["name"],
                        "filename": it["filename"],
                        "version": it["installed_version"],
                        "disabled": bool(it.get("disabled")),
                        "status": platforms.get_item_bucket(it, {"mr_error": "; ".join(mr_w) if not mr_ok else None, "cf_error": "; ".join(cf_w) if not cf_ok else None}),
                        "modrinth": it["modrinth"],
                        "curseforge": it["curseforge"],
                    }
                )
            print(json.dumps(payload, indent=2))
        else:
            platforms.run_update_check(cat_cfg, cat_state)
        return 0

    if cmd == "update":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                upd_summary = updater.update_items_from_platform(
                    cat_cfg,
                    cat_state,
                    args.platform,
                    dry_run=args.dry_run,
                    auto_confirm=bool(args.update_all and not args.dry_run),
                    cfg_data=settings.config_data,
                )
            print(json.dumps(upd_summary, indent=2))
        else:
            upd_summary = updater.update_items_from_platform(
                cat_cfg,
                cat_state,
                args.platform,
                dry_run=args.dry_run,
                auto_confirm=bool(args.update_all and not args.dry_run),
                cfg_data=settings.config_data,
            )
        return 1 if upd_summary["status"] in ("failed", "partial_failure") else 0

    return 1


def settings_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive settings menu to switch MC version, loader, channel, or launch prompt."""
    while True:
        loader_disp = settings.modrinth_loader or "Packs Only (skipped)"
        prompt_flag = settings.config_data.get("prompt_on_launch", True) is not False
        print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        ui.print_breadcrumb("Main", "Settings")
        print(ui.c(f"  SETTINGS  ({settings.minecraft_dir / config.MCM_CONFIG_FILENAME})", config.Color.CYAN, config.Color.BOLD))
        print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        print(f"  {ui.c('[1]', config.Color.GREEN, config.Color.BOLD)} Minecraft Version    : {ui.c(settings.mc_version, config.Color.BOLD)}")
        print(f"  {ui.c('[2]', config.Color.YELLOW, config.Color.BOLD)} Mod Loader           : {ui.c(loader_disp, config.Color.BOLD)}")
        print(f"  {ui.c('[3]', config.Color.MAGENTA, config.Color.BOLD)} Release Channel      : {ui.c(settings.release_channel, config.Color.BOLD)}")
        print(
            f"  {ui.c('[4]', config.Color.BLUE, config.Color.BOLD)} Ask on Each Launch   : "
            f"{ui.c('ON' if prompt_flag else 'OFF', config.Color.GREEN if prompt_flag else config.Color.GRAY, config.Color.BOLD)}"
        )
        print(f"  {ui.c('[5]', config.Color.RED, config.Color.BOLD)} Reset Saved Defaults (keeps pins & ignores)")
        print(f"  {ui.c('[b]', config.Color.GRAY, config.Color.BOLD)} Back\n")

        try:
            pick = input(ui.c("  Select (1-5, b): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "1":
            new_ver = instances.prompt_for_mc_version(settings.mc_version)
            instances.apply_settings_change(settings, states, mc_version=new_ver)
            print(ui.c(f"  Updated Minecraft version to {settings.mc_version}.\n", config.Color.GREEN))
        elif pick == "2":
            new_ldr, new_cf = instances.prompt_for_loader(allow_skip=True)
            instances.apply_settings_change(
                settings, states, modrinth_loader=new_ldr, curseforge_loader_id=new_cf, update_loader=True
            )
            print(ui.c(f"  Updated mod loader to {settings.modrinth_loader or 'Packs Only'}.\n", config.Color.GREEN))
        elif pick == "3":
            new_ch = instances.prompt_for_release_channel(settings.release_channel)
            instances.apply_settings_change(settings, states, release_channel=new_ch)
            print(ui.c(f"  Updated release channel to {settings.release_channel}.\n", config.Color.GREEN))
        elif pick == "4":
            instances.apply_settings_change(settings, prompt_on_launch=not prompt_flag)
            state_txt = "ON" if not prompt_flag else "OFF"
            print(ui.c(f"  Launch quick-switcher is now {state_txt}.\n", config.Color.GREEN))
        elif pick == "5":
            try:
                go = input(
                    ui.c("  Reset saved version/loader/channel defaults? (y/n): ", config.Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if go in ("y", "yes"):
                settings.config_data["mc_version"] = None
                settings.config_data["modrinth_loader"] = None
                settings.config_data["curseforge_loader_id"] = None
                settings.config_data["release_channel"] = "release"
                settings.config_data["datapacks_dir"] = None
                settings.config_data["prompt_on_launch"] = True
                try:
                    instances.save_instance_config(settings.minecraft_dir, settings.config_data)
                    print(ui.c("  Saved defaults reset. Next launch will ask for fresh setup.\n", config.Color.YELLOW))
                except OSError as err:
                    print(ui.c(f"  [!] Failed to save {config.MCM_CONFIG_FILENAME}: {err}\n", config.Color.RED))
        else:
            print(ui.c("  Invalid choice. Enter 1-5 or b.\n", config.Color.YELLOW))


def ensure_category_loaded(cfg: config.ContentConfig, cat_state: dict[str, Any]) -> None:
    """Lazily read lightweight metadata and sync changes when a category menu opens."""
    scanner.sync_category_items(cfg, cat_state)


def choose_datapack_target(
    settings: config.AppSettings, current_cfg: config.ContentConfig
) -> tuple[config.ContentConfig, bool]:
    """Let the user choose a world's `datapacks/` folder or a global pack folder."""
    targets = instances.discover_datapack_targets(settings.minecraft_dir)
    settings.datapack_targets = targets
    if not targets:
        print(
            ui.c(
                f"\n  [!] No worlds found under {settings.minecraft_dir / 'saves'}. "
                f"Using {current_cfg.directory}.\n"
                "      (Vanilla Minecraft loads datapacks per world under saves/<WorldName>/datapacks.)\n",
                config.Color.YELLOW,
            )
        )
        return current_cfg, False

    print("\n" + ui.c(ui.rule(heavy=False), config.Color.CYAN))
    print(ui.c("  SELECT DATA PACK FOLDER / WORLD", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=False), config.Color.CYAN))
    for idx, (label, path) in enumerate(targets, start=1):
        active = "  " + ui.c("[CURRENT]", config.Color.GREEN, config.Color.BOLD) if ui.same_path(path, current_cfg.directory) else ""
        print(
            f"  {ui.c(f'[{idx:>2}]', config.Color.CYAN, config.Color.BOLD)} {label}{active}  "
            f"{ui.c(str(path), config.Color.DIM)}"
        )
    print(f"  {ui.c('[ 0]', config.Color.GRAY, config.Color.BOLD)} Keep current ({current_cfg.directory})")
    print()

    while True:
        try:
            pick = input(ui.c(f"  Choose target (0-{len(targets)}): ", config.Color.BOLD)).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return current_cfg, False
        if not pick or pick == "0":
            return current_cfg, False
        num = ui.parse_positive_int(pick)
        if num is not None and 1 <= num <= len(targets):
            chosen_path = targets[num - 1][1]
            if ui.same_path(chosen_path, current_cfg.directory):
                return current_cfg, False
            return replace(current_cfg, directory=chosen_path), True
        print(ui.c(f"  Invalid choice. Enter 0-{len(targets)}.", config.Color.YELLOW))


def _format_update_badge(items: list[dict[str, Any]], platform: str, checked: bool) -> str:
    """Format accurate menu badge separating auto-downloadable from manual updates."""
    if platform == "curseforge" and not config.CURSEFORGE_API_KEY:
        return ui.c("API key not set", config.Color.RED)
    if not checked:
        return ui.c("checks updates first", config.Color.GRAY)

    total = sum(1 for m in items if platforms.has_platform_update(m[platform]))
    auto = sum(1 for m in items if platforms.has_auto_update(m[platform]))
    manual = total - auto
    color = config.Color.GREEN if platform == "modrinth" else config.Color.MAGENTA

    if total == 0:
        return ui.c("0 available", config.Color.GRAY)
    if manual > 0 and auto > 0:
        return ui.c(f"{auto} auto, {manual} manual", color, config.Color.BOLD)
    if manual > 0:
        return ui.c(f"{manual} manual only", config.Color.YELLOW, config.Color.BOLD)
    return ui.c(f"{auto} available", color, config.Color.BOLD)


def run_category_menu(cfg: config.ContentConfig, cat_state: dict[str, Any], settings: config.AppSettings) -> config.ContentConfig:
    """Display the dedicated workspace menu for a single content category."""
    ensure_category_loaded(cfg, cat_state)

    while True:
        scanner.sync_category_items(cfg, cat_state)
        items: list[dict[str, Any]] = cat_state["items"]
        checked: bool = bool(cat_state["checked"])
        mr_badge = _format_update_badge(items, "modrinth", bool(cat_state.get("mr_checked")))
        cf_badge = _format_update_badge(items, "curseforge", bool(cat_state.get("cf_checked")))
        check_badge = (
            ui.c("re-scan & refresh", config.Color.GRAY)
            if checked
            else ui.c("Modrinth + CurseForge" if config.CURSEFORGE_API_KEY else "Modrinth", config.Color.YELLOW)
        )

        sep = ui.g("•", "|")
        folder_label = (
            f"{cfg.directory.parent.name}{os.sep}{cfg.directory.name}{os.sep}"
            if cfg.key == "datapacks" and cfg.directory.name.lower() == "datapacks"
            else f"{cfg.directory.name}{os.sep}"
        )

        print(ui.c(ui.rule(heavy=False), cfg.accent_color))
        ui.print_breadcrumb("Main", cfg.label)
        print(
            ui.c(
                f"  {cfg.label.upper()} MANAGER  (MC {cfg.mc_version} {sep} {folder_label} {sep} {cfg.release_channel})",
                cfg.accent_color,
                config.Color.BOLD,
            )
        )
        print(ui.c(ui.rule(heavy=False), cfg.accent_color))
        print(
            f"  {ui.c('[1]', config.Color.YELLOW, config.Color.BOLD)} "
            f"Check for {ui.c('Updates', config.Color.YELLOW, config.Color.BOLD)}                  ({check_badge})"
        )
        print(
            f"  {ui.c('[2]', config.Color.GREEN, config.Color.BOLD)} "
            f"Update with {ui.c('Modrinth', config.Color.GREEN, config.Color.BOLD)}               ({mr_badge})"
        )
        print(
            f"  {ui.c('[3]', config.Color.MAGENTA, config.Color.BOLD)} "
            f"Update with {ui.c('CurseForge', config.Color.MAGENTA, config.Color.BOLD)}             ({cf_badge})"
        )
        print(
            f"  {ui.c('[4]', config.Color.CYAN, config.Color.BOLD)} "
            f"Search Local {ui.c(f'{cfg.label:<22}', config.Color.CYAN, config.Color.BOLD)} ({ui.c(f'{len(items)} installed', config.Color.GRAY)})"
        )
        print(
            f"  {ui.c('[5]', config.Color.BLUE, config.Color.BOLD)} "
            f"Download New {ui.c(f'{cfg.label:<22}', config.Color.BLUE, config.Color.BOLD)} ({ui.c(f'{cfg.label} only {sep} {cfg.mc_version}', config.Color.GRAY)})"
        )
        print(
            f"  {ui.c('[6]', config.Color.RED, config.Color.BOLD)} "
            f"Delete Local {ui.c(f'{cfg.label:<22}', config.Color.RED, config.Color.BOLD)} ({ui.c(f'{len(items)} installed', config.Color.GRAY)})"
        )
        print(
            f"  {ui.c('[t]', config.Color.YELLOW, config.Color.BOLD)} Enable / Disable   "
            f"{ui.c('[p]', config.Color.MAGENTA, config.Color.BOLD)} Pin / Ignore   "
            f"{ui.c('[r]', config.Color.CYAN, config.Color.BOLD)} Refresh"
        )
        if cfg.key == "datapacks":
            print(
                f"  {ui.c('[w]', config.Color.CYAN, config.Color.BOLD)} Switch World / Data Pack Folder"
            )
        print(f"  {ui.c('[b]', config.Color.GRAY, config.Color.BOLD)} Back to Main Menu   {ui.c('[q]', config.Color.RED, config.Color.BOLD)} Quit")
        print()

        try:
            valid = "1-6, t, p, r, w, b, q" if cfg.key == "datapacks" else "1-6, t, p, r, b, q"
            choice = input(ui.c(f"  Select an option ({valid}): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return cfg

        if choice in ("1", "r"):
            platforms.run_update_check(cfg, cat_state)
        elif choice == "2":
            updater.update_items_from_platform(cfg, cat_state, "modrinth", cfg_data=settings.config_data)
        elif choice == "3":
            if not config.CURSEFORGE_API_KEY:
                print(
                    ui.c(
                        "\n  [!] CurseForge API key is missing. Get a free key at "
                        "https://console.curseforge.com/ and add it to CURSEFORGE_API_KEY.\n",
                        config.Color.RED,
                        config.Color.BOLD,
                    )
                )
                continue
            updater.update_items_from_platform(cfg, cat_state, "curseforge", cfg_data=settings.config_data)
        elif choice == "4":
            local_ops.search_installed_items(cfg, cat_state, settings=settings)
        elif choice == "5":
            installer.search_and_install_category(cfg, cat_state, cfg_data=settings.config_data)
        elif choice == "6":
            local_ops.delete_installed_items(cfg, cat_state)
        elif choice == "t":
            local_ops.toggle_installed_items_menu(cfg, cat_state, settings)
        elif choice == "p":
            local_ops.pin_or_ignore_menu(cfg, cat_state, settings)
        elif choice == "w" and cfg.key == "datapacks":
            new_cfg, changed = choose_datapack_target(settings, cfg)
            if changed:
                cfg = new_cfg
                settings.config_data["datapacks_dir"] = str(cfg.directory)
                try:
                    instances.save_instance_config(settings.minecraft_dir, settings.config_data)
                except OSError:
                    pass
                cat_state.update(
                    items=[],
                    loaded=False,
                    checked=False,
                    mr_checked=False,
                    cf_checked=False,
                    mr_error=None,
                    cf_error=None,
                )
                ensure_category_loaded(cfg, cat_state)
                print(ui.c(f"\n  Switched Data Packs folder to: {cfg.directory}\n", config.Color.GREEN))
        elif choice in ("7", "b", "back"):
            print()
            return cfg
        elif choice in ("q", "quit"):
            print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
            sys.exit(0)
        else:
            print(ui.c(f"\n  Invalid choice. Please enter {valid}.\n", config.Color.YELLOW))


def _new_category_state() -> dict[str, Any]:
    return {
        "items": [],
        "loaded": False,
        "checked": False,
        "mr_checked": False,
        "cf_checked": False,
        "mr_error": None,
        "cf_error": None,
    }


def run_main_menu(settings: config.AppSettings) -> None:
    """Top-level hub for selecting between Mods, Resource Packs, Data Packs, and Shaders."""
    states: dict[str, dict[str, Any]] = {
        cfg.key: _new_category_state() for cfg in settings.content_types
    }
    sep = ui.g("•", "|")

    while True:
        mods_cfg = next(c for c in settings.content_types if c.key == "mods")
        mods_st = states["mods"]
        mod_count = len(mods_st["items"]) if mods_st["loaded"] else scanner.count_local_files(mods_cfg)
        upd_count = sum(
            1
            for st in states.values()
            if st["loaded"]
            for m in st["items"]
            if platforms.has_platform_update(m["modrinth"]) or platforms.has_platform_update(m["curseforge"])
        )
        ui.print_main_banner(settings, mod_count=mod_count, update_count=upd_count)
        print(ui.c(f"  Root: {settings.minecraft_dir}   Backups: {settings.backup_root.name}{os.sep}", config.Color.GRAY))
        print()

        for idx, cfg in enumerate(settings.content_types, start=1):
            st = states[cfg.key]
            if st["loaded"]:
                scanner.sync_category_items(cfg, st)
                count = len(st["items"])
            else:
                count = scanner.count_local_files(cfg)

            if st["checked"]:
                auto_upd = sum(
                    1
                    for m in st["items"]
                    if platforms.has_auto_update(m["modrinth"]) or platforms.has_auto_update(m["curseforge"])
                )
                manual_upd = sum(
                    1
                    for m in st["items"]
                    if (platforms.has_platform_update(m["modrinth"]) or platforms.has_platform_update(m["curseforge"]))
                    and not (platforms.has_auto_update(m["modrinth"]) or platforms.has_auto_update(m["curseforge"]))
                )
                if auto_upd and manual_upd:
                    extra = f"  {sep}  {ui.c(f'{auto_upd} auto, {manual_upd} manual', config.Color.GREEN, config.Color.BOLD)}"
                elif auto_upd:
                    extra = f"  {sep}  {ui.c(f'{auto_upd} update(s)', config.Color.GREEN, config.Color.BOLD)}"
                elif manual_upd:
                    extra = f"  {sep}  {ui.c(f'{manual_upd} manual', config.Color.YELLOW, config.Color.BOLD)}"
                else:
                    extra = f"  {sep}  {ui.c('checked', config.Color.CYAN)}"
            elif st.get("mr_error") or st.get("cf_error"):
                extra = f"  {sep}  {ui.c('check error', config.Color.RED)}"
            else:
                extra = ""

            folder_str = (
                f"{cfg.directory.parent.name}{os.sep}{cfg.directory.name}{os.sep}"
                if cfg.key == "datapacks" and cfg.directory.name.lower() == "datapacks"
                else f"{cfg.directory.name}{os.sep}"
            )
            if cfg.directory.exists() and cfg.directory.is_dir():
                folder_note = ui.c(folder_str, config.Color.DIM)
            elif cfg.directory.exists():
                folder_note = ui.c(f"{folder_str} (not a dir!)", config.Color.RED)
            else:
                folder_note = ui.c(f"{folder_str} (new)", config.Color.YELLOW)

            print(
                f"  {ui.c(f'[{idx}]', cfg.accent_color, config.Color.BOLD)} "
                f"{ui.c(f'{cfg.label:<15}', cfg.accent_color, config.Color.BOLD)} "
                f"({ui.c(f'{count:>2} local', config.Color.GRAY)})  {folder_note}{extra}"
            )

        print()
        print(
            f"  {ui.c('[b]', config.Color.YELLOW, config.Color.BOLD)} Backups & Restore   "
            f"{ui.c('[d]', config.Color.CYAN, config.Color.BOLD)} Doctor   "
            f"{ui.c('[l]', config.Color.RED, config.Color.BOLD)} Logs   "
            f"{ui.c('[u]', config.Color.GREEN, config.Color.BOLD)} Migrate"
        )
        print(
            f"  {ui.c('[i]', config.Color.BLUE, config.Color.BOLD)} Instances   "
            f"{ui.c('[m]', config.Color.MAGENTA, config.Color.BOLD)} Modpacks / Lock / Server   "
            f"{ui.c('[s]', config.Color.GREEN, config.Color.BOLD)} Settings   "
            f"{ui.c('[q]', config.Color.RED, config.Color.BOLD)} Quit"
        )
        print()

        try:
            choice = input(ui.c("  Select (1-4, b, d, l, u, i, m, s, q): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
            return

        if choice in ("1", "2", "3", "4"):
            idx = int(choice) - 1
            cfg = settings.content_types[idx]

            # If user skipped loader at startup and now enters Mods, prompt once.
            if cfg.key == "mods" and settings.modrinth_loader is None:
                loader, cf_id = instances.prompt_for_loader(allow_skip=False)
                settings.modrinth_loader = loader
                settings.curseforge_loader_id = cf_id
                settings.config_data["modrinth_loader"] = loader
                settings.config_data["curseforge_loader_id"] = cf_id
                try:
                    instances.save_instance_config(settings.minecraft_dir, settings.config_data)
                except OSError:
                    pass
                cfg = instances.build_mods_config(
                    settings.minecraft_dir,
                    settings.backup_root,
                    settings.mc_version,
                    loader,
                    cf_id,
                    settings.release_channel,
                )
                settings.content_types[idx] = cfg
                states[cfg.key] = _new_category_state()

            # Let users choose a world when entering Data Packs with multiple discovered targets.
            if cfg.key == "datapacks" and not config.CUSTOM_DATAPACKS_DIR:
                targets = instances.discover_datapack_targets(settings.minecraft_dir)
                if len(targets) > 1 and not states[cfg.key]["loaded"]:
                    new_cfg, changed = choose_datapack_target(settings, cfg)
                    if changed:
                        cfg = new_cfg
                        settings.content_types[idx] = cfg

            print()
            updated_cfg = run_category_menu(cfg, states[cfg.key], settings)
            settings.content_types[idx] = updated_cfg
        elif choice == "b":
            backups_and_restore_menu(settings, states)
        elif choice == "d":
            doctor.doctor_menu(settings, states)
        elif choice == "l":
            logs.logs_menu(settings, states, ensure_loaded_fn=ensure_category_loaded)
        elif choice == "u":
            migrate.migrate_menu(settings, states)
        elif choice == "i":
            prev_dir = settings.minecraft_dir
            new_settings = switch_instance_menu(settings)
            if new_settings is not None:
                settings = new_settings
                if not ui.same_path(prev_dir, settings.minecraft_dir):
                    states = {cfg.key: _new_category_state() for cfg in settings.content_types}
                print(
                    ui.c(
                        f"\n  Active instance: {settings.instance_name or settings.minecraft_dir.name} "
                        f"({settings.minecraft_dir})\n",
                        config.Color.GREEN,
                        config.Color.BOLD,
                    )
                )
        elif choice == "m":
            modpacks.modpack_menu(settings, states)
        elif choice == "s":
            settings_menu(settings, states)
        elif choice in ("q", "quit"):
            print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
            return
        else:
            print(ui.c("\n  Invalid choice. Please enter 1-4, b, d, i, m, s, or q.", config.Color.YELLOW))
