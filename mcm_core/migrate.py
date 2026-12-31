"""MCM core module: Minecraft Version Migration Checker (`mcm migrate <target_mc>`)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from . import config
from . import instances
from . import platforms
from . import scanner
from . import ui

_READY_STATUSES = frozenset({"up_to_date", "update_available", "compatible_needs_update"})


def _build_target_cfg(
    base_cfg: config.ContentConfig,
    target_mc: str,
    target_loader: str | None,
    channel: str,
) -> config.ContentConfig:
    if base_cfg.key == "mods":
        eff_loader = target_loader or (base_cfg.modrinth_loaders[0] if base_cfg.modrinth_loaders else None)
        cf_id = config.LOADER_TO_CF_ID.get(eff_loader) if eff_loader else base_cfg.curseforge_loader_id
        return replace(
            base_cfg,
            mc_version=target_mc,
            modrinth_loaders=(eff_loader,) if eff_loader else base_cfg.modrinth_loaders,
            curseforge_loader_id=cf_id,
            curseforge_loader_name=eff_loader or base_cfg.curseforge_loader_name,
            release_channel=channel,
        )
    return replace(base_cfg, mc_version=target_mc, release_channel=channel)


def _best_platform_candidate(
    mr_rec: dict[str, Any] | None,
    cf_rec: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Return the best ready `(platform, record)` pair if either platform has a target build."""
    candidates: list[tuple[str, dict[str, Any]]] = []
    if mr_rec and mr_rec.get("status") in _READY_STATUSES:
        candidates.append(("modrinth", mr_rec))
    if cf_rec and cf_rec.get("status") in _READY_STATUSES:
        candidates.append(("curseforge", cf_rec))
    if not candidates:
        return None, None
    # Prefer release over beta over alpha, then Modrinth for consistent link formatting.
    rank = {"release": 0, "beta": 1, "alpha": 2}
    candidates.sort(key=lambda pair: (rank.get(str(pair[1].get("release_type") or "release"), 3), 0 if pair[0] == "modrinth" else 1))
    return candidates[0]


def check_migration(
    settings: config.AppSettings,
    target_mc: str,
    *,
    loader_override: str | None = None,
    channel: str | None = None,
    categories: list[str] | None = None,
    states: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Evaluate whether installed content is ready for `target_mc` (and optional `loader_override`).
    Never treats API errors or unidentified local files as blockers.
    """
    target_mc = target_mc.strip()
    if not instances.is_plausible_mc_version(target_mc):
        raise ValueError(f"Invalid Minecraft version: '{target_mc}'")

    eff_loader = (loader_override.strip().lower() if loader_override else settings.modrinth_loader)
    if eff_loader and eff_loader not in config.LOADER_TO_CF_ID:
        valid = ", ".join(config.LOADER_TO_CF_ID)
        raise ValueError(f"Invalid mod loader '{eff_loader}'. Expected one of: {valid}.")

    eff_channel = (channel or settings.release_channel or "release").strip().lower()
    if eff_channel not in config.CHANNEL_ALLOWED_TYPES:
        raise ValueError(f"Invalid release channel '{eff_channel}'.")

    wanted_keys = categories or ["mods"]
    if "all" in wanted_keys:
        cfgs = list(settings.content_types)
    else:
        cfgs = [c for c in settings.content_types if c.key in wanted_keys]

    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    disabled_count = 0

    for base_cfg in cfgs:
        # Always scan/hash fresh items if states isn't populated or hashes are missing.
        existing = (states or {}).get(base_cfg.key, {})
        cached_items = existing.get("items") or []
        has_hashes = bool(cached_items) and all(
            it.get("is_dir") or it.get("disabled") or it.get("sha512") for it in cached_items
        )
        if has_hashes and (not config.CURSEFORGE_API_KEY or all(it.get("is_dir") or it.get("disabled") or it.get("cf_fingerprint") is not None for it in cached_items)):
            items = list(cached_items)
        else:
            items = scanner.scan_local_items(
                base_cfg,
                compute_hashes=True,
                compute_cf_fingerprint=bool(config.CURSEFORGE_API_KEY),
            )

        active = [it for it in items if not it.get("disabled")]
        disabled_count += len(items) - len(active)
        if not active:
            continue

        pass1_cfg = _build_target_cfg(base_cfg, target_mc, eff_loader, eff_channel)
        mr_ok1, mr_warn1, mr_res1 = False, [], {}
        cf_ok1, cf_warn1, cf_res1 = (not config.CURSEFORGE_API_KEY), [], {}

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_mr = pool.submit(platforms.check_modrinth, active, pass1_cfg)
            fut_cf = (
                pool.submit(platforms.check_curseforge, active, pass1_cfg, config.CURSEFORGE_API_KEY)
                if config.CURSEFORGE_API_KEY
                else None
            )
            try:
                mr_ok1, mr_warn1, mr_res1 = fut_mr.result()
            except Exception as err:
                mr_ok1, mr_warn1 = False, [f"Modrinth migration check failed: {err}"]
            if fut_cf:
                try:
                    cf_ok1, cf_warn1, cf_res1 = fut_cf.result()
                except Exception as err:
                    cf_ok1, cf_warn1 = False, [f"CurseForge migration check failed: {err}"]

        warnings.extend(mr_warn1)
        warnings.extend(cf_warn1)

        # Pass 2: check beta/alpha availability for items without a stable/channel build yet.
        needs_pre_check: list[dict[str, Any]] = []
        if eff_channel != "latest":
            for it in active:
                if instances.is_item_ignored(it, settings.config_data):
                    continue
                plat, _ = _best_platform_candidate(mr_res1.get(id(it)), cf_res1.get(id(it)))
                if plat is None:
                    mr_r = mr_res1.get(id(it))
                    cf_r = cf_res1.get(id(it))
                    if (mr_r and mr_r.get("status") == "no_update") or (cf_r and cf_r.get("status") == "no_update"):
                        needs_pre_check.append(it)

        mr_res2: dict[int, dict[str, Any]] = {}
        cf_res2: dict[int, dict[str, Any]] = {}
        if needs_pre_check:
            pass2_cfg = _build_target_cfg(base_cfg, target_mc, eff_loader, "latest")
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_mr2 = pool.submit(platforms.check_modrinth, needs_pre_check, pass2_cfg)
                fut_cf2 = (
                    pool.submit(platforms.check_curseforge, needs_pre_check, pass2_cfg, config.CURSEFORGE_API_KEY)
                    if config.CURSEFORGE_API_KEY
                    else None
                )
                try:
                    _, w2, mr_res2 = fut_mr2.result()
                    warnings.extend(w2)
                except Exception as err:
                    warnings.append(f"Modrinth pre-release migration probe failed: {err}")
                if fut_cf2:
                    try:
                        _, cw2, cf_res2 = fut_cf2.result()
                        warnings.extend(cw2)
                    except Exception as err:
                        warnings.append(f"CurseForge pre-release migration probe failed: {err}")

        for it in active:
            if instances.is_item_ignored(it, settings.config_data):
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": "ignored",
                        "platform": None,
                        "target_version": None,
                        "release_type": None,
                        "url": "",
                        "note": "Ignored in mcm_config.json",
                    }
                )
                continue

            mr_r = mr_res1.get(id(it))
            cf_r = cf_res1.get(id(it))
            plat, best = _best_platform_candidate(mr_r, cf_r)
            if plat and best:
                note = "Current file already compatible" if best.get("status") == "up_to_date" and best.get("installed_compat") else "Compatible build available"
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": "ready",
                        "platform": plat,
                        "target_version": best.get("latest_version") or best.get("matched_version"),
                        "release_type": best.get("release_type") or "release",
                        "url": best.get("url", ""),
                        "note": note,
                    }
                )
                continue

            # Check pre-release fallback results
            mr_r2 = mr_res2.get(id(it))
            cf_r2 = cf_res2.get(id(it))
            pre_plat, pre_best = _best_platform_candidate(mr_r2, cf_r2)
            if pre_plat and pre_best:
                rtype = str(pre_best.get("release_type") or "beta")
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": "pre_release",
                        "platform": pre_plat,
                        "target_version": pre_best.get("latest_version") or pre_best.get("matched_version"),
                        "release_type": rtype,
                        "url": pre_best.get("url", ""),
                        "note": f"Only {rtype} build available for MC {target_mc}",
                    }
                )
                continue

            # Distinguish API error vs genuine blocking vs unknown local file.
            lookup_failed = (
                (mr_r and mr_r.get("status") == "lookup_failed")
                or (not mr_ok1 and not mr_r)
                or (bool(config.CURSEFORGE_API_KEY) and not cf_ok1 and not cf_r)
            )
            if mr_r or cf_r:
                if lookup_failed and not any(
                    r and r.get("status") == "no_update" for r in (mr_r, cf_r)
                ):
                    status = "api_error"
                    note = "API lookup failed; re-run when online"
                else:
                    status = "blocking"
                    note = f"No build found for MC {target_mc}" + (f" ({eff_loader})" if base_cfg.key == "mods" and eff_loader else "")
                ref = mr_r or cf_r or {}
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": status,
                        "platform": "modrinth" if mr_r else ("curseforge" if cf_r else None),
                        "target_version": None,
                        "release_type": None,
                        "url": ref.get("url", ""),
                        "note": note,
                    }
                )
            elif lookup_failed:
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": "api_error",
                        "platform": None,
                        "target_version": None,
                        "release_type": None,
                        "url": "",
                        "note": "Platform lookup failed; cannot verify compatibility",
                    }
                )
            else:
                entries.append(
                    {
                        "category": base_cfg.key,
                        "name": it.get("name") or it.get("filename"),
                        "filename": it.get("filename"),
                        "installed_version": it.get("installed_version", "unknown"),
                        "status": "unknown",
                        "platform": None,
                        "target_version": None,
                        "release_type": None,
                        "url": "",
                        "note": "Local/unlisted file (not matched on Modrinth/CurseForge)",
                    }
                )

    counts = {
        "ready": sum(1 for e in entries if e["status"] == "ready"),
        "pre_release": sum(1 for e in entries if e["status"] == "pre_release"),
        "blocking": sum(1 for e in entries if e["status"] == "blocking"),
        "api_error": sum(1 for e in entries if e["status"] == "api_error"),
        "unknown": sum(1 for e in entries if e["status"] == "unknown"),
        "ignored": sum(1 for e in entries if e["status"] == "ignored"),
        "disabled_skipped": disabled_count,
    }
    known_total = counts["ready"] + counts["pre_release"] + counts["blocking"]
    ready_pct = round((counts["ready"] / known_total) * 100, 1) if known_total else 0.0
    verdict = (
        "no_known_items" if known_total == 0
        else "ready" if counts["blocking"] == 0 and counts["pre_release"] == 0 and counts["api_error"] == 0
        else "ready_with_prereleases" if counts["blocking"] == 0 and counts["api_error"] == 0
        else "incomplete_check" if counts["blocking"] == 0 and counts["api_error"] > 0
        else "blocked"
    )

    return {
        "from_mc": settings.mc_version,
        "target_mc": target_mc,
        "loader": eff_loader,
        "channel": eff_channel,
        "categories": [c.key for c in cfgs],
        "counts": counts,
        "ready_percent": ready_pct,
        "verdict": verdict,
        "warnings": warnings,
        "items": entries,
    }


def print_migration_report(report: dict[str, Any]) -> None:
    """Print a colored summary table for the MC version migration check."""
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Migration Checker")
    print(ui.c(f"  MIGRATION CHECK: MC {report['from_mc']} {ui.g('→', '->')} {report['target_mc']}", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    loader_txt = (report.get("loader") or "any").capitalize()
    print(ui.c(f"  Target Loader: {loader_txt}  •  Channel: {report['channel']}  •  Categories: {', '.join(report['categories'])}", config.Color.GRAY))
    for w in report.get("warnings") or []:
        print(ui.c(f"  [!] {w}", config.Color.YELLOW))

    counts = report["counts"]
    print()
    print(
        "  "
        + ui.c(f"{ui.g('●', '*')} Ready: {counts['ready']}", config.Color.GREEN, config.Color.BOLD)
        + "   "
        + ui.c(f"{ui.g('▲', '!')} Pre-release: {counts['pre_release']}", config.Color.YELLOW, config.Color.BOLD)
        + "   "
        + ui.c(f"{ui.g('✖', 'x')} Blocking: {counts['blocking']}", config.Color.RED, config.Color.BOLD)
        + "   "
        + ui.c(f"? Unknown: {counts['unknown']}", config.Color.GRAY)
        + (ui.c(f"   ! API Err: {counts['api_error']}", config.Color.MAGENTA) if counts["api_error"] else "")
    )
    if counts["ready"] + counts["pre_release"] + counts["blocking"] > 0:
        print(ui.c(f"  Readiness (identified items): {report['ready_percent']}% stable-ready", config.Color.CYAN))
    print()

    grouped = [
        ("BLOCKING (No build yet)", "blocking", config.Color.RED, ui.g("✖", "x")),
        ("PRE-RELEASE ONLY (Beta / Alpha)", "pre_release", config.Color.YELLOW, ui.g("▲", "!")),
        ("API LOOKUP ERRORS", "api_error", config.Color.MAGENTA, "!"),
        ("UNKNOWN / UNLISTED LOCAL FILES", "unknown", config.Color.GRAY, "?"),
        ("READY", "ready", config.Color.GREEN, ui.g("●", "*")),
    ]
    items = report.get("items") or []
    for title, key, color, dot in grouped:
        bucket = [e for e in items if e["status"] == key]
        if not bucket:
            continue
        print(ui.c(f"  {ui.g('──', '--')} {title} ({len(bucket)})", color, config.Color.BOLD))
        for e in bucket:
            ver_info = f" -> {e['target_version']} [{(e.get('release_type') or 'release').upper()}]" if e.get("target_version") else ""
            plat_tag = f" [{ 'MR' if e.get('platform') == 'modrinth' else 'CF' }]" if e.get("platform") else ""
            print(f"    {ui.c(dot, color)} {ui.truncate(str(e['name']), 34)}{plat_tag}{ver_info}")
            if key in ("blocking", "pre_release", "api_error") and e.get("url"):
                print(ui.c(f"       {e['url']}", config.Color.BLUE))
        print()

    verdict = report["verdict"]
    if verdict == "ready":
        print(ui.c(f"  Verdict: SAFE TO MIGRATE to Minecraft {report['target_mc']}!", config.Color.GREEN, config.Color.BOLD))
    elif verdict == "ready_with_prereleases":
        print(ui.c(f"  Verdict: Nearly ready — {counts['pre_release']} item(s) only have beta/alpha builds.", config.Color.YELLOW, config.Color.BOLD))
    elif verdict == "blocked":
        print(ui.c(f"  Verdict: WAIT — {counts['blocking']} item(s) have no compatible build for {report['target_mc']}.", config.Color.RED, config.Color.BOLD))
    elif verdict == "incomplete_check":
        print(ui.c(f"  Verdict: Incomplete check ({counts['api_error']} lookup error(s)). Retry when APIs respond.", config.Color.MAGENTA, config.Color.BOLD))


def migrate_menu(settings: config.AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive MC Version Migration Checker prompt."""
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Migration Checker")
    print(ui.c("  MC VERSION MIGRATION CHECKER", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    print(ui.c(f"  Current: MC {settings.mc_version} • {(settings.modrinth_loader or 'none').capitalize()} • {settings.release_channel}", config.Color.GRAY))
    target_mc = input(ui.c("\n  Target Minecraft version (e.g. 1.21.8, or Enter to cancel): ", config.Color.CYAN)).strip()
    if not target_mc:
        return
    if not instances.is_plausible_mc_version(target_mc):
        print(ui.c(f"  [!] '{target_mc}' does not look like a valid Minecraft version.", config.Color.YELLOW))
        input(ui.c("  Press Enter to return... ", config.Color.GRAY))
        return

    raw_cats = input(ui.c("  Check [1] Mods only (default)  [2] All categories: ", config.Color.CYAN)).strip()
    cats = ["all"] if raw_cats == "2" else ["mods"]
    with ui.Spinner(f"Checking compatibility for Minecraft {target_mc}..."):
        report = check_migration(settings, target_mc, categories=cats, states=states)
    print_migration_report(report)
    input(ui.c("\n  Press Enter to return... ", config.Color.GRAY))
