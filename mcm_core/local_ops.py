"""MCM core module: local_ops."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import backups
from . import config
from . import deps
from . import installer
from . import instances
from . import platforms
from . import scanner
from . import ui

def filter_local_items(items: list[dict[str, Any]], raw_query: str) -> list[dict[str, Any]]:
    """Filter local items by display name, mod ID(s), filename, or version ('all' returns all)."""
    q = raw_query.lower()
    if q == "all":
        return sorted(items, key=lambda m: m["name"].lower())

    def _matches(m: dict[str, Any]) -> bool:
        if (
            q in m["name"].lower()
            or q in m["item_id"].lower()
            or q in m["filename"].lower()
            or q in m["installed_version"].lower()
        ):
            return True
        if m.get("pack_formats") and q in str(m["pack_formats"]).lower():
            return True
        return any(
            q in me.get("id", "").lower() or q in me.get("name", "").lower()
            for me in (m.get("mod_entries") or [])
        )

    return sorted((m for m in items if _matches(m)), key=lambda m: m["name"].lower())


def _status_dot_and_label(
    item: dict[str, Any],
    cfg: config.ContentConfig,
    cat_state: dict[str, Any],
    is_checked: bool,
    cfg_data: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return `(glyph, label, color)` for an item's live status in tables/search."""
    if item.get("disabled"):
        return ui.g("⊘", "-"), "DISABLED", config.Color.GRAY
    if instances.is_item_ignored(item, cfg_data):
        return ui.g("⊘", "-"), "IGNORED", config.Color.GRAY
    if instances.get_item_pin(item, "modrinth", cfg_data) or instances.get_item_pin(item, "curseforge", cfg_data):
        return ui.g("◆", "P"), "PINNED", config.Color.MAGENTA
    if item.get("is_dir"):
        return "/", "FOLDER PACK", config.Color.GRAY
    if not is_checked and not item["modrinth"] and not item["curseforge"]:
        return "?", "NOT CHECKED", config.Color.GRAY
    bucket = platforms.get_item_bucket(item, cat_state)
    mapping = {
        "update_available": (ui.g("▲", "^"), "UPDATE AVAIL", config.Color.GREEN),
        "compatible_needs_update": (ui.g("▲", "^"), "COMPAT+UPD", config.Color.YELLOW),
        "up_to_date": (ui.g("●", "*"), "UP TO DATE", config.Color.CYAN),
        "no_update": (ui.g("✖", "x"), f"NO {cfg.mc_version}", config.Color.RED),
        "lookup_failed": ("!", "CHECK ERR", config.Color.RED),
        "disabled": (ui.g("⊘", "-"), "DISABLED", config.Color.GRAY),
        "local_folder": ("/", "FOLDER PACK", config.Color.GRAY),
        "unknown": ("?", "LOCAL/OTHER", config.Color.GRAY),
    }
    return mapping.get(bucket, ("?", "LOCAL/OTHER", config.Color.GRAY))


def search_installed_items(
    cfg: config.ContentConfig,
    cat_state: dict[str, Any],
    settings: config.AppSettings | None = None,
) -> None:
    """Interactive search across files/folders currently installed in `cfg.directory`."""
    scanner.sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]
    is_checked: bool = bool(cat_state.get("checked") or cat_state.get("mr_checked") or cat_state.get("cf_checked"))
    cfg_data = settings.config_data if settings else None

    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", cfg.label, "Search Local")
    print(
        ui.c(
            f"  SEARCH LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            config.Color.CYAN,
            config.Color.BOLD,
        )
    )
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))

    if not items:
        print(ui.c(f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} yet.\n", config.Color.YELLOW))
        return

    while True:
        try:
            raw_query = input(
                ui.c(
                    "  Search name/id/file/version ('all' = table, 'b' back, 'q' quit): ",
                    config.Color.BOLD,
                )
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not raw_query or raw_query.lower() in ("b", "back"):
            print()
            return
        if raw_query.lower() in ("q", "quit"):
            print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
            sys.exit(0)

        matches = filter_local_items(items, raw_query)
        ui.print_section_header(
            f"{cfg.label.upper()} MATCHES FOR \"{raw_query}\"",
            len(matches),
            config.Color.CYAN,
            f"Folder: {cfg.directory.name}{os.sep}",
        )

        if not matches:
            print(ui.c(f"  No installed {cfg.label.lower()} matched that search.\n", config.Color.YELLOW))
            continue

        if raw_query.lower() == "all":
            rows: list[list[str]] = []
            for idx, item in enumerate(matches, start=1):
                dot_ch, st_label, color = _status_dot_and_label(
                    item, cfg, cat_state, is_checked, cfg_data
                )
                rows.append(
                    [
                        str(idx),
                        ui.c(f"{dot_ch} {st_label}", color, config.Color.BOLD),
                        item["name"],
                        item["installed_version"],
                    ]
                )
            ui.print_boxed_table(["#", "Status", "Name", "Version"], rows, config.Color.CYAN)
            print(
                ui.c(
                    "  Tip: Type a mod number to pick/downgrade its version, or press Enter to search again.",
                    config.Color.DIM,
                )
            )
            try:
                sub = input(ui.c("  Inspect/version # (Enter to continue): ", config.Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            num = ui.parse_positive_int(sub)
            if num is not None and 1 <= num <= len(matches):
                chosen = matches[num - 1]
                mr_pid = (chosen.get("modrinth") or {}).get("project_id")
                cf_pid = (chosen.get("curseforge") or {}).get("mod_id")
                if mr_pid:
                    installer.choose_version_and_install(
                        "modrinth",
                        mr_pid,
                        chosen["name"],
                        chosen["modrinth"].get("url", ""),
                        items,
                        cfg,
                        cat_state=cat_state,
                        replaces_item=chosen,
                        cfg_data=cfg_data,
                    )
                elif cf_pid:
                    installer.choose_version_and_install(
                        "curseforge",
                        cf_pid,
                        chosen["name"],
                        chosen["curseforge"].get("url", ""),
                        items,
                        cfg,
                        cat_state=cat_state,
                        replaces_item=chosen,
                        cfg_data=cfg_data,
                    )
                else:
                    print(ui.c("  [!] Run Check for Updates first to link this file to Modrinth/CurseForge.\n", config.Color.YELLOW))
            print()
            continue

        for item in matches:
            dot_ch, badge_text, color = _status_dot_and_label(
                item, cfg, cat_state, is_checked, cfg_data
            )
            print(
                f"  {ui.c(dot_ch, color, config.Color.BOLD)} {ui.c(item['name'], color, config.Color.BOLD)}  "
                f"{ui.c(f'[{badge_text}]', color, config.Color.BOLD)}{platforms._format_item_extra_tags(item)}"
            )

            id_part = f"{ui.c('ID:', config.Color.DIM)} {item['item_id']}  |  " if cfg.key == "mods" else ""
            print(
                f"      {id_part}"
                f"{ui.c('Version:', config.Color.DIM)} {item['installed_version']}  |  "
                f"{ui.c('File:', config.Color.DIM)} {item['filename']}"
            )

            if len(item.get("mod_entries") or []) > 1:
                sub_ids = ", ".join(m["id"] for m in item["mod_entries"])
                print(f"      {ui.c('Sub-mods:', config.Color.DIM)} {sub_ids}")

            for label, key in (("Modrinth  ", "modrinth"), ("CurseForge", "curseforge")):
                info = item[key]
                if not info:
                    continue
                if platforms.has_platform_update(info):
                    rel = ui.format_release_badge(info["release_type"])
                    print(
                        f"      {ui.c(label, config.Color.BOLD)}: "
                        f"{ui.c(info['latest_version'], color)} {rel}  "
                        f"{ui.c(info['url'], config.Color.BLUE)}"
                    )
                elif info.get("url"):
                    print(f"      {ui.c(label, config.Color.DIM)}: {ui.c(info['url'], config.Color.GRAY)}")

        print()


def parse_selection_indices(raw: str, max_num: int) -> list[int] | None:
    """
    Parse user number selections into deduplicated 1-based indices.
    Supports single items ('2'), lists ('1,3,5' or '1 3 5'), and ranges ('2-4').
    Safely rejects Unicode digits and oversized numbers.
    """
    tokens = raw.replace(",", " ").split()
    if not tokens:
        return None

    indices: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if "-" in token:
            parts = token.split("-")
            if len(parts) != 2:
                return None
            start = ui.parse_positive_int(parts[0])
            end = ui.parse_positive_int(parts[1])
            if start is None or end is None or start > end or end > max_num:
                return None
            for num in range(start, end + 1):
                if num not in seen:
                    seen.add(num)
                    indices.append(num)
        else:
            num = ui.parse_positive_int(token)
            if num is None or num > max_num:
                return None
            if num not in seen:
                seen.add(num)
                indices.append(num)

    return indices


def delete_installed_items(cfg: config.ContentConfig, cat_state: dict[str, Any]) -> None:
    """
    Interactively filter and delete one or more local files/folders inside `cfg.directory`.
    Offers Safe Delete (move to collision-safe MCM_BACKUPS folder) or Permanent Delete.
    """
    scanner.sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]

    print("\n" + ui.c(ui.rule(heavy=True), config.Color.RED, config.Color.BOLD))
    print(
        ui.c(
            f"  DELETE LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            config.Color.RED,
            config.Color.BOLD,
        )
    )
    print(ui.c(ui.rule(heavy=True), config.Color.RED, config.Color.BOLD))

    if not items:
        print(
            ui.c(
                f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} to delete.\n",
                config.Color.YELLOW,
            )
        )
        return

    chk, cross = ui.g("✓", "+"), ui.g("✗", "x")
    while True:
        if not items:
            print(
                ui.c(
                    f"  All {cfg.label.lower()} in {cfg.directory.name}{os.sep} have been removed.\n",
                    config.Color.YELLOW,
                )
            )
            return

        try:
            raw_query = input(
                ui.c("  Filter name/id/file/version ('all' to list all, Enter to go back): ", config.Color.BOLD)
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not raw_query:
            print()
            return

        matches = filter_local_items(items, raw_query)
        ui.print_section_header(
            f"{cfg.label.upper()} MATCHES FOR \"{raw_query}\"",
            len(matches),
            config.Color.RED,
            f"Folder: {cfg.directory.name}{os.sep}",
        )

        if not matches:
            print(ui.c(f"  No installed {cfg.label.lower()} matched that filter.\n", config.Color.YELLOW))
            continue

        for idx, item in enumerate(matches, start=1):
            print(
                f"  {ui.c(f'[{idx:>2}]', config.Color.RED, config.Color.BOLD)} "
                f"{ui.c(item['name'], config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)}  "
                f"{ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
            )

        print()
        try:
            pick = input(
                ui.c(
                    "  Enter number(s) to delete (e.g. 1 or 1,3,5 or 2-4), 's' to search again, Enter to go back: ",
                    config.Color.BOLD,
                )
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not pick:
            print()
            return
        if pick == "s":
            print()
            continue

        indices = parse_selection_indices(pick, len(matches))
        if not indices:
            print(
                ui.c(
                    f"  Invalid selection. Use numbers 1-{len(matches)}, comma-separated or ranges.\n",
                    config.Color.YELLOW,
                )
            )
            continue

        selected = [matches[i - 1] for i in indices]

        print(ui.c(f"\n  Selected {len(selected)} item(s) for deletion:", config.Color.RED, config.Color.BOLD))
        for item in selected:
            print(
                f"    {cross} {ui.c(item['name'], config.Color.RED, config.Color.BOLD)}  "
                f"{ui.c('(' + item['filename'] + ')', config.Color.GRAY)}"
            )

        print(
            f"\n  {ui.c('[b]', config.Color.YELLOW, config.Color.BOLD)} Safe delete (move to {cfg.backup_root.name}{os.sep})"
            f"   |   {ui.c('[p]', config.Color.RED, config.Color.BOLD)} Permanent delete"
            f"   |   {ui.c('[n]', config.Color.GRAY, config.Color.BOLD)} Cancel"
        )

        try:
            mode = input(ui.c("  Choose delete mode (b/p/n): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if mode not in ("b", "p"):
            print(ui.c("  Cancelled.\n", config.Color.GRAY))
            continue

        backup_dir: Path | None = None
        if mode == "b":
            try:
                backup_dir = backups.create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_deleted")
            except OSError as err:
                print(ui.c(f"  [!] Could not create backup folder: {err}\n", config.Color.RED))
                continue

        deleted_ids: set[int] = set()
        deleted_manifest_entries: list[dict[str, Any]] = []
        print()
        for item in selected:
            target_path: Path = item["path"]
            if not target_path.exists():
                print(
                    f"  ! {ui.c(item['filename'], config.Color.YELLOW)}  "
                    f"{ui.c('already missing on disk (removed from list)', config.Color.GRAY)}"
                )
                deleted_ids.add(id(item))
                continue

            try:
                if mode == "b" and backup_dir is not None:
                    dest = backups.unique_backup_path(backup_dir, target_path.name)
                    shutil.move(str(target_path), str(dest))
                    deleted_manifest_entries.append(
                        {
                            "action": "deleted",
                            "original_path": str(target_path),
                            "installed_path": None,
                            "backup_file": dest.name,
                        }
                    )
                    print(
                        f"  {chk} {ui.c(item['name'], config.Color.YELLOW, config.Color.BOLD)}  "
                        f"{ui.c('MOVED TO BACKUP', config.Color.YELLOW)}  "
                        f"{ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
                    )
                else:
                    if target_path.is_dir():
                        shutil.rmtree(target_path)
                    else:
                        target_path.unlink()
                    print(
                        f"  {chk} {ui.c(item['name'], config.Color.RED, config.Color.BOLD)}  "
                        f"{ui.c('PERMANENTLY DELETED', config.Color.RED)}  "
                        f"{ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
                    )
                deleted_ids.add(id(item))
            except OSError as err:
                print(
                    f"  {cross} {ui.c(item['name'], config.Color.RED, config.Color.BOLD)}  "
                    f"{ui.c(f'Could not delete ({err}) — close Minecraft if it is running', config.Color.RED)}"
                )

        if deleted_ids:
            items[:] = [it for it in items if id(it) not in deleted_ids]

        if backup_dir and backup_dir.exists():
            if deleted_manifest_entries:
                backups.write_backup_manifest(
                    backup_dir, cfg.key, "delete", cfg.directory, deleted_manifest_entries
                )
                print(ui.c(f"\n  Backed up deleted item(s) to: {backup_dir}", config.Color.GRAY))
            elif any(backup_dir.iterdir()):
                print(ui.c(f"\n  Backed up deleted item(s) to: {backup_dir}", config.Color.GRAY))
            else:
                backups.cleanup_empty_dir(backup_dir)

        print()


def update_options_txt_resourcepacks(minecraft_dir: Path, pack_name: str, enable: bool) -> bool:
    """Safely add or remove `file/<pack_name>` in `<minecraft_dir>/options.txt` if present."""
    opts_path = minecraft_dir / "options.txt"
    if not opts_path.is_file():
        return False
    try:
        lines = opts_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False

    target_entry = f"file/{pack_name}"
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith("resourcePacks:"):
            raw_json = line[len("resourcePacks:") :].strip()
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError:
                new_lines.append(line)
                continue
            if not isinstance(parsed, list):
                new_lines.append(line)
                continue
            if enable:
                if target_entry not in parsed:
                    parsed.append(target_entry)
                    updated = True
            else:
                if target_entry in parsed:
                    parsed = [x for x in parsed if x != target_entry]
                    updated = True
            new_lines.append("resourcePacks:" + json.dumps(parsed))
        else:
            new_lines.append(line)

    if not updated:
        return False
    tmp_path: Path | None = None
    try:
        fd, tmp_raw = tempfile.mkstemp(prefix=".mcm_opts_", suffix=".tmp", dir=str(minecraft_dir))
        tmp_path = Path(tmp_raw)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(new_lines) + "\n")
        os.replace(str(tmp_path), str(opts_path))
        return True
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False


def toggle_item_enabled(
    item: dict[str, Any],
    cfg: config.ContentConfig,
    minecraft_dir: Path | None = None,
) -> tuple[bool, str]:
    """Toggle a local item between enabled and `.disabled` suffix safely."""
    cur_path: Path = item["path"]
    if not cur_path.exists():
        return False, f"File missing on disk: {cur_path.name}"

    currently_disabled = scanner._is_disabled_path(cur_path)
    if currently_disabled:
        new_name = scanner._strip_disabled_suffix(cur_path.name)
    else:
        new_name = cur_path.name + ".disabled"

    dest_path = cur_path.parent / new_name
    if dest_path.exists():
        return False, f"Cannot toggle: '{new_name}' already exists"

    try:
        cur_path.rename(dest_path)
    except OSError as err:
        return False, f"Rename failed: {err}"

    item["path"] = dest_path
    item["filename"] = dest_path.name
    item["disabled"] = not currently_disabled
    item["file_sig"] = scanner._file_signature(dest_path)

    if cfg.key == "resourcepacks" and minecraft_dir is not None:
        base_name = scanner._strip_disabled_suffix(dest_path.name)
        update_options_txt_resourcepacks(minecraft_dir, base_name, enable=currently_disabled)

    state_word = "ENABLED" if currently_disabled else "DISABLED"
    return True, f"{item['name']} -> {state_word} ({dest_path.name})"


def toggle_installed_items_menu(cfg: config.ContentConfig, cat_state: dict[str, Any], settings: config.AppSettings) -> None:
    """Interactive Enable / Disable menu for mods, resource packs, data packs, and shaders."""
    scanner.sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = sorted(cat_state["items"], key=lambda m: m["name"].lower())
    print("\n" + ui.c(ui.rule(heavy=True), cfg.accent_color, config.Color.BOLD))
    ui.print_breadcrumb("Main", cfg.label, "Enable / Disable")
    print(ui.c(f"  ENABLE / DISABLE {cfg.label.upper()} ({len(items)} total)", cfg.accent_color, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), cfg.accent_color, config.Color.BOLD))

    if not items:
        print(ui.c(f"  No {cfg.label.lower()} installed yet.\n", config.Color.YELLOW))
        return

    while True:
        rows = []
        for idx, it in enumerate(items, start=1):
            st = ui.c("DISABLED", config.Color.GRAY) if it.get("disabled") else ui.c("ENABLED", config.Color.GREEN, config.Color.BOLD)
            rows.append([str(idx), st, it["name"], it["filename"]])
        ui.print_boxed_table(["#", "State", "Name", "File"], rows, cfg.accent_color)
        try:
            pick = input(
                ui.c(f"  Toggle number(s) (e.g. 1 or 1,3-5), 'b' back: ", config.Color.BOLD)
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        indices = parse_selection_indices(pick, len(items))
        if not indices:
            print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
            continue
        print()
        any_toggled = False
        for num in indices:
            ok, msg = toggle_item_enabled(items[num - 1], cfg, settings.minecraft_dir)
            if ok:
                any_toggled = True
            print(f"  {ui.c(ui.g('✓', '+') if ok else ui.g('✗', 'x'), config.Color.GREEN if ok else config.Color.RED)} {msg}")
        if any_toggled:
            cat_state["checked"] = False
            cat_state["mr_checked"] = False
            cat_state["cf_checked"] = False
        print()


def pin_or_ignore_menu(cfg: config.ContentConfig, cat_state: dict[str, Any], settings: config.AppSettings) -> None:
    """Let users pin/hold versions or ignore local items (saved in `mcm_config.json`)."""
    scanner.sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = sorted(cat_state["items"], key=lambda m: m["name"].lower())
    cfg_data = settings.config_data

    print("\n" + ui.c(ui.rule(heavy=True), config.Color.MAGENTA, config.Color.BOLD))
    ui.print_breadcrumb("Main", cfg.label, "Pin / Ignore")
    print(ui.c(f"  PIN / HOLD / IGNORE {cfg.label.upper()} (saved to {config.MCM_CONFIG_FILENAME})", config.Color.MAGENTA, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.MAGENTA, config.Color.BOLD))
    if not items:
        print(ui.c(f"  No {cfg.label.lower()} installed yet.\n", config.Color.YELLOW))
        return

    while True:
        rows = []
        for idx, it in enumerate(items, start=1):
            mr_pin = instances.get_item_pin(it, "modrinth", cfg_data)
            cf_pin = instances.get_item_pin(it, "curseforge", cfg_data)
            ign = instances.is_item_ignored(it, cfg_data)
            flag = "IGNORED" if ign else (f"PIN:{mr_pin or cf_pin}" if (mr_pin or cf_pin) else "-")
            rows.append([str(idx), flag, it["name"], it["installed_version"]])
        ui.print_boxed_table(["#", "Rule", "Name", "Version"], rows, config.Color.MAGENTA)
        try:
            pick = input(
                ui.c("  Item # to edit rule ('b' back): ", config.Color.BOLD)
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        num = ui.parse_positive_int(pick)
        if num is None or num > len(items):
            print(ui.c("  Invalid selection.\n", config.Color.YELLOW))
            continue

        item = items[num - 1]
        print(
            f"\n  {ui.c(item['name'], config.Color.BOLD)} ({item['installed_version']})\n"
            f"    {ui.c('[p]', config.Color.MAGENTA, config.Color.BOLD)} Pin/hold current version   "
            f"{ui.c('[i]', config.Color.YELLOW, config.Color.BOLD)} Toggle ignore   "
            f"{ui.c('[c]', config.Color.CYAN, config.Color.BOLD)} Clear pin   "
            f"{ui.c('[n]', config.Color.GRAY, config.Color.BOLD)} Cancel"
        )
        try:
            act = input(ui.c("  Action (p/i/c/n): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        pins: dict[str, str] = cfg_data.setdefault("pinned_versions", {})
        ignored: list[str] = cfg_data.setdefault("ignored_items", [])
        changed = False

        if act == "p":
            mr = item.get("modrinth")
            cf = item.get("curseforge")
            if isinstance(mr, dict) and mr.get("project_id"):
                ver = str(deps._get_installed_version_id(mr) or item["installed_version"])
                pins[f"modrinth:{mr['project_id']}"] = ver
                changed = True
            if isinstance(cf, dict) and cf.get("mod_id"):
                ver = str(deps._get_installed_file_id(cf) or item["installed_version"])
                pins[f"curseforge:{cf['mod_id']}"] = ver
                changed = True
            if not changed:
                pins[f"file:{item['filename'].lower()}"] = str(item["installed_version"])
                changed = True
            print(ui.c(f"  Pinned {item['name']} at {item['installed_version']}.\n", config.Color.MAGENTA))
        elif act == "i":
            match_keys = instances._item_ignore_keys(item)
            existing_matches = [x for x in ignored if str(x).lower() in match_keys]
            if existing_matches:
                cfg_data["ignored_items"] = [x for x in ignored if str(x).lower() not in match_keys]
                print(ui.c(f"  Un-ignored {item['name']}.\n", config.Color.GREEN))
            else:
                ignored.append(str(item["filename"]).lower())
                print(ui.c(f"  Ignored {item['name']} during updates.\n", config.Color.YELLOW))
            changed = True
        elif act == "c":
            for plat in ("modrinth", "curseforge"):
                info = item.get(plat)
                if isinstance(info, dict):
                    pid = info.get("project_id" if plat == "modrinth" else "mod_id")
                    if pid is not None and f"{plat}:{pid}" in pins:
                        del pins[f"{plat}:{pid}"]
                        changed = True
            for k in (f"file:{item['filename'].lower()}", f"id:{item['item_id'].lower()}"):
                if k in pins:
                    del pins[k]
                    changed = True
            print(ui.c(f"  Cleared pins for {item['name']}.\n", config.Color.CYAN))

        if changed:
            try:
                instances.save_instance_config(settings.minecraft_dir, cfg_data)
            except OSError as err:
                print(ui.c(f"  [!] Failed to save {config.MCM_CONFIG_FILENAME}: {err}\n", config.Color.RED))
