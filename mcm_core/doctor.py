"""MCM core module: doctor."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config
from . import http_api
from . import scanner
from . import ui

def run_doctor(
    settings: config.AppSettings,
    states: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Scan the active Minecraft instance for common issues:
      - Corrupt ZIP/JAR archives or malformed JSON/TOML metadata
      - Duplicate mod IDs across active mods
      - Loader mismatches (e.g., Fabric-only JAR in a Forge/NeoForge instance)
      - Leftover `.part` temporary files
      - Disabled packs/mods count
      - Missing required dependencies (from cached `installed_deps` when available)
    """
    issues: list[dict[str, str]] = []
    part_files: list[Path] = []
    disabled_count = 0
    total_checked = 0

    active_loader = (settings.modrinth_loader or "").lower() or None

    for cfg in settings.content_types:
        if not cfg.directory.exists() or not cfg.directory.is_dir():
            continue

        # Detect leftover .part temp files.
        try:
            for p in cfg.directory.iterdir():
                if p.is_file() and p.name.endswith(".part") and p.name.startswith(".mcm_"):
                    part_files.append(p)
                    issues.append(
                        {
                            "severity": "warn",
                            "category": cfg.key,
                            "item": p.name,
                            "message": "Leftover temporary .part download file",
                        }
                    )
        except OSError:
            pass

        if states and cfg.key in states and states[cfg.key].get("loaded"):
            items = states[cfg.key]["items"]
        else:
            items = scanner.scan_local_items(cfg, compute_hashes=False)

        mod_id_owners: dict[str, list[str]] = {}
        active_mod_ids: set[str] = set()

        for it in items:
            total_checked += 1
            if it.get("disabled"):
                disabled_count += 1
                continue

            if it.get("meta_error"):
                issues.append(
                    {
                        "severity": "error",
                        "category": cfg.key,
                        "item": it["filename"],
                        "message": str(it["meta_error"]),
                    }
                )
            elif not it.get("is_dir"):
                try:
                    http_api.validate_archive_file(it["path"], verify_crc=False)
                except RuntimeError as err:
                    issues.append(
                        {
                            "severity": "error",
                            "category": cfg.key,
                            "item": it["filename"],
                            "message": str(err),
                        }
                    )

            if cfg.key == "mods":
                entries = it.get("mod_entries") or []
                for me in entries:
                    mid = str(me.get("id") or "").lower()
                    if mid:
                        mod_id_owners.setdefault(mid, []).append(it["filename"])
                        active_mod_ids.add(mid)
                for prov in (it.get("provides") or []):
                    active_mod_ids.add(str(prov).lower())

                # Loader mismatch check (allow Fabric mods on Quilt, and multi-loader JARs).
                mod_loaders = [str(l).lower() for l in (it.get("mod_loaders") or [])]
                if active_loader and mod_loaders:
                    compat_ok = active_loader in mod_loaders or (
                        active_loader == "quilt" and "fabric" in mod_loaders
                    )
                    if not compat_ok:
                        issues.append(
                            {
                                "severity": "error",
                                "category": "mods",
                                "item": it["filename"],
                                "message": f"Loader mismatch: JAR is {'/'.join(mod_loaders)}, instance is {active_loader}",
                            }
                        )

        if cfg.key == "mods":
            for mid, owners in sorted(mod_id_owners.items()):
                unique_owners = list(dict.fromkeys(owners))
                if len(unique_owners) > 1:
                    issues.append(
                        {
                            "severity": "error",
                            "category": "mods",
                            "item": mid,
                            "message": f"Duplicate mod ID '{mid}' in: {', '.join(unique_owners)}",
                        }
                    )

            # Check cached Modrinth/CurseForge required dependency IDs only when that platform check ran cleanly.
            cat_st = states.get(cfg.key) if states else None
            mr_ready = bool(cat_st and cat_st.get("mr_checked"))
            cf_ready = bool(cat_st and cat_st.get("cf_checked"))
            installed_mr_pids = {
                (it.get("modrinth") or {}).get("project_id")
                for it in items
                if not it.get("disabled") and isinstance(it.get("modrinth"), dict)
            }
            installed_cf_pids = {
                (it.get("curseforge") or {}).get("mod_id")
                for it in items
                if not it.get("disabled") and isinstance(it.get("curseforge"), dict)
            }
            for it in items:
                if it.get("disabled"):
                    continue
                for plat, ready, known_set in (
                    ("modrinth", mr_ready, installed_mr_pids),
                    ("curseforge", cf_ready, installed_cf_pids),
                ):
                    if not ready:
                        continue
                    pinfo = it.get(plat)
                    if not isinstance(pinfo, dict):
                        continue
                    for dep in (pinfo.get("installed_deps") or []):
                        pid = dep.get("project_id")
                        if pid is not None and pid not in known_set:
                            issues.append(
                                {
                                    "severity": "warn",
                                    "category": "mods",
                                    "item": it["name"],
                                    "message": f"May be missing required {plat} dependency project '{pid}'",
                                }
                            )

    return {
        "total_checked": total_checked,
        "disabled_count": disabled_count,
        "part_files": [str(p) for p in part_files],
        "issues": issues,
        "errors": sum(1 for i in issues if i["severity"] == "error"),
        "warnings": sum(1 for i in issues if i["severity"] == "warn"),
    }


def doctor_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]] | None = None) -> None:
    """Run and display the interactive Health Check / Doctor diagnostic report."""
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Doctor")
    print(ui.c("  HEALTH CHECK / DOCTOR", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))

    with ui.Spinner("Scanning instance for conflicts, corrupt archives, and leftover files..."):
        report = run_doctor(settings, states)

    print(
        f"  Checked: {ui.c(str(report['total_checked']), config.Color.BOLD)} items  |  "
        f"Errors: {ui.c(str(report['errors']), config.Color.RED if report['errors'] else config.Color.GREEN, config.Color.BOLD)}  |  "
        f"Warnings: {ui.c(str(report['warnings']), config.Color.YELLOW if report['warnings'] else config.Color.GREEN, config.Color.BOLD)}  |  "
        f"Disabled: {ui.c(str(report['disabled_count']), config.Color.GRAY)}"
    )

    if not report["issues"]:
        print(ui.c(f"\n  {ui.g('✓', '+')} No issues detected! Your instance looks healthy.\n", config.Color.GREEN, config.Color.BOLD))
    else:
        rows = []
        for iss in report["issues"]:
            sev = ui.c("ERROR", config.Color.RED, config.Color.BOLD) if iss["severity"] == "error" else ui.c("WARN", config.Color.YELLOW, config.Color.BOLD)
            rows.append([sev, iss["category"], iss["item"], iss["message"]])
        print()
        ui.print_boxed_table(["Level", "Type", "Item", "Details"], rows, config.Color.CYAN)

    if report["part_files"]:
        try:
            ans = input(ui.c(f"\n  Remove {len(report['part_files'])} leftover .part temp file(s)? (y/n): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if ans in ("y", "yes"):
            removed = 0
            for p_str in report["part_files"]:
                try:
                    Path(p_str).unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            print(ui.c(f"  Cleaned up {removed} leftover .part file(s).\n", config.Color.GREEN))

    try:
        chk_logs = input(ui.c("  Press [l] to also analyze latest.log / crash reports, or Enter to return: ", config.Color.GRAY)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return
    if chk_logs == "l":
        from . import logs
        from . import scanner as _scanner
        logs.logs_menu(settings, states or {}, ensure_loaded_fn=_scanner.sync_category_items)
    print()
