"""MCM core module: Instance Diff (`mcm diff <A> <B>`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config
from . import instances
from . import scanner
from . import ui


def _scan_instance_snapshot(mc_dir: Path, categories: list[str]) -> dict[str, Any]:
    cfg_data = instances.load_instance_config(mc_dir)
    mc_ver = str(cfg_data.get("mc_version") or "unknown")
    loader = str(cfg_data.get("modrinth_loader") or cfg_data.get("loader") or "unknown").lower()
    backup_root = mc_dir / config.BACKUP_FOLDER_NAME
    cf_id = config.LOADER_TO_CF_ID.get(loader) if loader in config.LOADER_TO_CF_ID else None
    content_types = instances.build_content_types(
        mc_dir, backup_root, mc_ver, loader if cf_id else None, cf_id, "release"
    )
    items_by_cat: dict[str, dict[str, dict[str, Any]]] = {}
    for c_cfg in content_types:
        if c_cfg.key not in categories:
            continue
        cat_map: dict[str, dict[str, Any]] = {}
        for it in scanner.scan_local_items(c_cfg, compute_hashes=True, compute_cf_fingerprint=False):
            # Prefer mod/pack ID if real & non-generic, otherwise normalized filename stem.
            raw_id = it.get("item_id") or ""
            key = ui.normalize_id(str(raw_id)) if raw_id else ui.normalize_id(Path(it["filename"]).stem)
            if not key:
                key = it["filename"].lower()
            # Avoid silently collapsing distinct files that normalize alike.
            if key in cat_map:
                key = f"{key}::{it['filename'].lower()}"
            cat_map[key] = it
        items_by_cat[c_cfg.key] = cat_map
    return {
        "path": str(mc_dir),
        "mc_version": mc_ver,
        "loader": loader,
        "categories": items_by_cat,
    }


def diff_instances(
    dir_a: Path,
    dir_b: Path,
    categories: list[str] | None = None,
) -> dict[str, Any]:
    """Compare two Minecraft instances side-by-side."""
    wanted = categories or ["mods", "resourcepacks", "shaderpacks"]
    if "all" in wanted:
        wanted = ["mods", "resourcepacks", "shaderpacks", "datapacks"]

    snap_a = _scan_instance_snapshot(dir_a, wanted)
    snap_b = _scan_instance_snapshot(dir_b, wanted)

    cat_diffs: dict[str, dict[str, list[dict[str, Any]]]] = {}
    totals = {"only_a": 0, "only_b": 0, "version_diff": 0, "disabled_diff": 0, "same": 0}

    for cat in wanted:
        map_a = snap_a["categories"].get(cat, {})
        map_b = snap_b["categories"].get(cat, {})
        only_a: list[dict[str, Any]] = []
        only_b: list[dict[str, Any]] = []
        version_diff: list[dict[str, Any]] = []
        disabled_diff: list[dict[str, Any]] = []
        same: list[dict[str, Any]] = []

        all_keys = sorted(set(map_a) | set(map_b))
        for k in all_keys:
            ia = map_a.get(k)
            ib = map_b.get(k)
            if ia and not ib:
                only_a.append({"name": ia.get("name") or ia["filename"], "version": ia.get("installed_version"), "filename": ia["filename"], "disabled": bool(ia.get("disabled"))})
            elif ib and not ia:
                only_b.append({"name": ib.get("name") or ib["filename"], "version": ib.get("installed_version"), "filename": ib["filename"], "disabled": bool(ib.get("disabled"))})
            elif ia and ib:
                ha = (ia.get("sha512") or "").lower()
                hb = (ib.get("sha512") or "").lower()
                va = str(ia.get("installed_version") or "unknown")
                vb = str(ib.get("installed_version") or "unknown")
                da = bool(ia.get("disabled"))
                db = bool(ib.get("disabled"))
                if da != db:
                    disabled_diff.append(
                        {
                            "name": ia.get("name") or ia["filename"],
                            "disabled_a": da,
                            "disabled_b": db,
                            "version_a": va,
                            "version_b": vb,
                        }
                    )
                if (ha and hb and ha != hb) or (va != vb and not (ha and hb and ha == hb)):
                    version_diff.append(
                        {
                            "name": ia.get("name") or ia["filename"],
                            "version_a": va,
                            "version_b": vb,
                            "filename_a": ia["filename"],
                            "filename_b": ib["filename"],
                        }
                    )
                elif da == db:
                    same.append({"name": ia.get("name") or ia["filename"], "version": va})

        cat_diffs[cat] = {
            "only_a": only_a,
            "only_b": only_b,
            "version_diff": version_diff,
            "disabled_diff": disabled_diff,
            "same": same,
        }
        totals["only_a"] += len(only_a)
        totals["only_b"] += len(only_b)
        totals["version_diff"] += len(version_diff)
        totals["disabled_diff"] += len(disabled_diff)
        totals["same"] += len(same)

    return {
        "instance_a": {"path": snap_a["path"], "mc_version": snap_a["mc_version"], "loader": snap_a["loader"]},
        "instance_b": {"path": snap_b["path"], "mc_version": snap_b["mc_version"], "loader": snap_b["loader"]},
        "categories": cat_diffs,
        "totals": totals,
    }


def print_instance_diff(result: dict[str, Any]) -> None:
    ia = result["instance_a"]
    ib = result["instance_b"]
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Instances", "Diff")
    print(ui.c("  INSTANCE DIFF", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    print(f"  A: {Path(ia['path']).name}  (MC {ia['mc_version']} • {ia['loader']})  {ui.c(ia['path'], config.Color.GRAY)}")
    print(f"  B: {Path(ib['path']).name}  (MC {ib['mc_version']} • {ib['loader']})  {ui.c(ib['path'], config.Color.GRAY)}")
    if ia["mc_version"] != ib["mc_version"]:
        print(ui.c(f"  [!] Minecraft version differs: {ia['mc_version']} vs {ib['mc_version']}", config.Color.YELLOW))
    if ia["loader"] != ib["loader"]:
        print(ui.c(f"  [!] Loader differs: {ia['loader']} vs {ib['loader']}", config.Color.YELLOW))

    t = result["totals"]
    print()
    print(
        "  "
        + ui.c(f"- Only in A: {t['only_a']}", config.Color.RED if t["only_a"] else config.Color.GRAY)
        + "   "
        + ui.c(f"+ Only in B: {t['only_b']}", config.Color.GREEN if t["only_b"] else config.Color.GRAY)
        + "   "
        + ui.c(f"~ Version Diff: {t['version_diff']}", config.Color.YELLOW if t["version_diff"] else config.Color.GRAY)
        + "   "
        + ui.c(f"{ui.g('⇄', '<>')} Toggle Diff: {t['disabled_diff']}", config.Color.MAGENTA if t["disabled_diff"] else config.Color.GRAY)
        + "   "
        + ui.c(f"= Identical: {t['same']}", config.Color.CYAN)
    )
    print()

    for cat, diff in result["categories"].items():
        if not any(diff[k] for k in ("only_a", "only_b", "version_diff", "disabled_diff")):
            continue
        print(ui.c(f"  {ui.g('──', '--')} {cat.upper()}", config.Color.BOLD))
        for x in diff["only_a"]:
            print(ui.c(f"    - [A only] {x['name']} ({x['version']})", config.Color.RED))
        for x in diff["only_b"]:
            print(ui.c(f"    + [B only] {x['name']} ({x['version']})", config.Color.GREEN))
        for x in diff["version_diff"]:
            print(ui.c(f"    ~ [Diff  ] {x['name']}: {x['version_a']}  {ui.g('↔', '<->')}  {x['version_b']}", config.Color.YELLOW))
        for x in diff["disabled_diff"]:
            sa = "disabled" if x["disabled_a"] else "enabled"
            sb = "disabled" if x["disabled_b"] else "enabled"
            print(ui.c(f"    {ui.g('⇄', '<>')} [State ] {x['name']}: A={sa}, B={sb}", config.Color.MAGENTA))
        print()


def diff_instances_menu(settings: config.AppSettings) -> None:
    """Interactive selector to compare the active instance against another discovered instance."""
    discovered = [
        d for d in instances.discover_minecraft_instances()
        if not ui.same_path(d["path"], settings.minecraft_dir)
    ]
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Instances", "Diff")
    print(ui.c("  COMPARE INSTANCES", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    print(ui.c(f"  Instance A (current): {settings.minecraft_dir}", config.Color.GRAY))
    if not discovered:
        raw = input(ui.c("\n  Path to Instance B (or Enter to cancel): ", config.Color.CYAN)).strip().strip('"')
        if not raw:
            return
        other = Path(raw).expanduser()
    else:
        print()
        for idx, d in enumerate(discovered, 1):
            print(f"    [{idx}] [{d['source']}] {d['name']} — {ui.c(str(d['path']), config.Color.GRAY)}")
        raw = input(ui.c("\n  Pick Instance B # or paste path (Enter to cancel): ", config.Color.CYAN)).strip().strip('"')
        if not raw:
            return
        num = ui.parse_positive_int(raw)
        if num is not None and num <= len(discovered):
            other = discovered[num - 1]["path"]
        else:
            other = Path(raw).expanduser()

    if not other.is_dir():
        print(ui.c(f"  [!] Folder not found: {other}", config.Color.RED))
        input(ui.c("  Press Enter to return... ", config.Color.GRAY))
        return

    with ui.Spinner("Comparing instances..."):
        res = diff_instances(settings.minecraft_dir, other)
    print_instance_diff(res)
    input(ui.c("  Press Enter to return... ", config.Color.GRAY))
