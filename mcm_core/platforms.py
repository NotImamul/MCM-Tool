"""MCM core module: platforms."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import config
from . import http_api
from . import scanner
from . import ui

def _pick_modrinth_file(version_obj: dict[str, Any]) -> dict[str, Any]:
    """Return the primary file record from a Modrinth version object (or first file)."""
    files = version_obj.get("files") or []
    return next((f for f in files if f.get("primary")), files[0] if files else {})


def _extract_cf_hash(file_obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract preferred checksum (SHA-1 over MD5) from a CurseForge file record."""
    hash_value, hash_algo = None, None
    for h_obj in file_obj.get("hashes") or []:
        algo = config.CF_HASH_ALGOS.get(h_obj.get("algo") or 0)
        if algo and h_obj.get("value"):
            hash_value, hash_algo = str(h_obj["value"]).lower(), algo
            if algo == "sha1":
                break
    return hash_value, hash_algo


def _extract_modrinth_deps(version_obj: dict[str, Any], cfg: config.ContentConfig) -> list[dict[str, Any]]:
    """Extract required dependencies from a Modrinth version object."""
    if not cfg.check_dependencies:
        return []
    return [
        {"project_id": d.get("project_id"), "version_id": d.get("version_id")}
        for d in (version_obj.get("dependencies") or [])
        if d.get("dependency_type") == "required"
    ]


def _extract_cf_deps(file_obj: dict[str, Any], cfg: config.ContentConfig) -> list[dict[str, Any]]:
    """Extract required dependencies (relationType=3) from a CurseForge file object."""
    if not cfg.check_dependencies:
        return []
    return [
        {"project_id": d.get("modId"), "version_id": None}
        for d in (file_obj.get("dependencies") or [])
        if d.get("relationType") == 3
    ]


def _is_cf_file_compatible(file_obj: dict[str, Any], cfg: config.ContentConfig) -> bool:
    """Check whether a CurseForge file's gameVersions tag matches `cfg`."""
    versions_low = {str(v).lower() for v in (file_obj.get("gameVersions") or [])}
    if cfg.mc_version.lower() not in versions_low:
        return False
    if cfg.curseforge_loader_name and cfg.curseforge_loader_name.lower() not in versions_low:
        return False
    return True


def _is_modrinth_version_compatible(version_obj: dict[str, Any], cfg: config.ContentConfig) -> bool:
    """Check whether a Modrinth version matches `cfg.mc_version` and `cfg.modrinth_loaders`."""
    gvs = {str(v).lower() for v in (version_obj.get("game_versions") or [])}
    loaders = {str(l).lower() for l in (version_obj.get("loaders") or [])}
    if cfg.mc_version.lower() not in gvs:
        return False
    return any(ldr.lower() in loaders for ldr in cfg.modrinth_loaders)


def _select_best_version(
    versions: list[dict[str, Any]],
    date_key: str,
    type_getter: Any,
    channel: str,
    allow_unstable_fallback: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """
    Pick the newest version respecting `channel` (`release` / `beta` / `alpha` / `latest`).
    Returns `(chosen_version_or_None, used_unstable_fallback)`.
    """
    if not versions:
        return None, False

    if (channel or "").lower() == "latest":
        ranked = sorted(versions, key=lambda v: v.get(date_key) or "", reverse=True)
        return ranked[0], False

    allowed = set(ui.get_allowed_release_types(channel))
    preferred = [v for v in versions if str(type_getter(v) or "release").lower() in allowed]
    if preferred:
        preferred.sort(key=lambda v: v.get(date_key) or "", reverse=True)
        return preferred[0], False

    if allow_unstable_fallback:
        ranked = sorted(versions, key=lambda v: v.get(date_key) or "", reverse=True)
        return ranked[0], True

    return None, False


def check_modrinth(
    items: list[dict[str, Any]], cfg: config.ContentConfig
) -> tuple[bool, list[str], dict[int, dict[str, Any]]]:
    """
    Batch-check local files against Modrinth using SHA-512 hashes (chunked).
    Returns `(fully_succeeded, warnings, results_by_item_id)` without mutating shared
    item fields concurrently across platform threads.
    """
    warnings: list[str] = []
    results: dict[int, dict[str, Any]] = {}
    hashable = [
        it for it in items if not it.get("is_dir") and not it.get("disabled") and it.get("sha512")
    ]
    if not hashable:
        return True, warnings, results

    hashes = list({it["sha512"] for it in hashable})
    hash_chunks = ui.chunked(hashes, config.MODRINTH_HASH_CHUNK)
    allowed_types = list(ui.get_allowed_release_types(cfg.release_channel))

    known_map: dict[str, Any] = {}
    update_map: dict[str, Any] = {}
    known_ok = True
    update_ok = True

    def _fetch_known(h_chunk: list[str]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            resp = http_api.http_json(
                "https://api.modrinth.com/v2/version_files",
                "POST",
                {"hashes": h_chunk, "algorithm": "sha512"},
            )
            return resp if isinstance(resp, dict) else {}, None
        except Exception as err:
            return None, str(err)

    def _fetch_update(h_chunk: list[str]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            resp = http_api.http_json(
                "https://api.modrinth.com/v2/version_files/update",
                "POST",
                {
                    "hashes": h_chunk,
                    "algorithm": "sha512",
                    "loaders": list(cfg.modrinth_loaders),
                    "game_versions": [cfg.mc_version],
                    "version_types": allowed_types,
                },
            )
            return resp if isinstance(resp, dict) else {}, None
        except Exception as err:
            return None, str(err)

    with ThreadPoolExecutor(max_workers=min(config.NET_WORKERS, max(2, len(hash_chunks) * 2))) as pool:
        known_futs = [pool.submit(_fetch_known, ch) for ch in hash_chunks]
        update_futs = [pool.submit(_fetch_update, ch) for ch in hash_chunks]

        for fut in known_futs:
            data, err = fut.result()
            if err is not None:
                known_ok = False
                warnings.append(f"Modrinth version lookup failed: {err}")
            elif data:
                known_map.update(data)

        for fut in update_futs:
            data, err = fut.result()
            if err is not None:
                update_ok = False
                warnings.append(f"Modrinth update lookup failed: {err}")
            elif data:
                update_map.update(data)

    # For resource packs & shaders with no MC-version-tagged update, look up latest untagged build as a hint.
    fallback_hints: dict[str, dict[str, Any]] = {}
    if cfg.allow_version_fallback and known_ok:
        unmatched_pids = list(
            {
                known_map[it["sha512"]]["project_id"]
                for it in hashable
                if it["sha512"] in known_map
                and it["sha512"] not in update_map
                and not _is_modrinth_version_compatible(known_map[it["sha512"]], cfg)
            }
        )
        if unmatched_pids:
            def _fetch_fb(pid: str) -> tuple[str, dict[str, Any] | None]:
                try:
                    params = urllib.parse.urlencode({"loaders": json.dumps(list(cfg.modrinth_loaders))})
                    vers = http_api.http_json(f"https://api.modrinth.com/v2/project/{pid}/version?{params}")
                    best, _ = _select_best_version(
                        vers if isinstance(vers, list) else [],
                        "date_published",
                        lambda v: v.get("version_type"),
                        cfg.release_channel,
                        allow_unstable_fallback=False,
                    )
                    return pid, best
                except Exception:
                    return pid, None

            with ThreadPoolExecutor(max_workers=min(config.NET_WORKERS, len(unmatched_pids))) as pool:
                for pid, best in pool.map(_fetch_fb, unmatched_pids):
                    if best:
                        fallback_hints[pid] = best

    for item in hashable:
        h = item["sha512"]
        known_ver = known_map.get(h)
        latest_ver = update_map.get(h)

        matched_version = (
            str(known_ver.get("version_number"))
            if known_ver and known_ver.get("version_number")
            else None
        )
        installed_compat = bool(known_ver and _is_modrinth_version_compatible(known_ver, cfg))

        if latest_ver:
            primary = _pick_modrinth_file(latest_ver)
            latest_hash = (primary.get("hashes") or {}).get("sha512")
            project_id = latest_ver["project_id"]
            version_id = latest_ver["id"]

            # Match ANY file belonging to the latest version (not only the primary file).
            is_same_version = bool(known_ver and known_ver.get("id") == version_id)
            is_latest_file = any(
                (f.get("hashes") or {}).get("sha512") == h for f in (latest_ver.get("files") or [])
            )
            latest_dt = ui.parse_iso_datetime(latest_ver.get("date_published"))
            known_dt = ui.parse_iso_datetime(known_ver.get("date_published")) if known_ver else None

            if is_same_version or is_latest_file:
                status = "up_to_date"
            elif not installed_compat:
                status = "update_available"
            elif latest_dt and known_dt and latest_dt <= known_dt:
                # Don't offer an older or same-date release over a newer compatible beta/alpha.
                status = "up_to_date"
            else:
                status = "compatible_needs_update"

            results[id(item)] = {
                "project_id": project_id,
                "version_id": version_id,
                "installed_version_id": known_ver.get("id") if known_ver else None,
                "status": status,
                "installed_compat": installed_compat,
                "matched_version": matched_version,
                "latest_version": latest_ver.get("version_number", "unknown"),
                "release_type": latest_ver.get("version_type", "release"),
                "game_versions": latest_ver.get("game_versions", []),
                "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}/version/{version_id}",
                "download_url": primary.get("url"),
                "download_filename": primary.get("filename"),
                "hash_value": latest_hash,
                "hash_algo": "sha512" if latest_hash else None,
                "raw_deps": _extract_modrinth_deps(latest_ver, cfg),
                "installed_deps": _extract_modrinth_deps(known_ver, cfg) if known_ver else [],
            }
        elif known_ver:
            project_id = known_ver["project_id"]
            if not update_ok:
                status = "lookup_failed"
            else:
                status = "up_to_date" if installed_compat else "no_update"
            rec: dict[str, Any] = {
                "project_id": project_id,
                "version_id": known_ver.get("id"),
                "installed_version_id": known_ver.get("id"),
                "status": status,
                "installed_compat": installed_compat,
                "matched_version": matched_version,
                "game_versions": known_ver.get("game_versions", []),
                "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}",
                "installed_deps": _extract_modrinth_deps(known_ver, cfg),
            }
            fb = fallback_hints.get(project_id)
            if fb and fb.get("id") != known_ver.get("id"):
                rec["fallback_hint"] = {
                    "version": fb.get("version_number", "unknown"),
                    "game_versions": fb.get("game_versions", []),
                    "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}/version/{fb['id']}",
                }
            results[id(item)] = rec

    return (known_ok and update_ok), warnings, results


def _disambiguate_cf_match(
    item: dict[str, Any], candidates: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Resolve CurseForge 32-bit MurmurHash2 fingerprint collisions using exact file size
    and SHA-1/MD5 hashes (computed lazily only when multiple matches share a fingerprint).
    """
    if not candidates:
        return None, None
    if len(candidates) == 1:
        return candidates[0], None

    file_path: Path = item["path"]
    try:
        local_size = file_path.stat().st_size
    except OSError:
        local_size = -1

    size_matches = [
        m for m in candidates if m.get("file", {}).get("fileLength") in (None, local_size)
    ]
    pool = size_matches if size_matches else candidates
    if len(pool) == 1:
        return pool[0], None

    digest_cache: dict[str, str] = {}
    hash_matched: list[dict[str, Any]] = []
    for m in pool:
        f_obj = m.get("file", {})
        hv, ha = _extract_cf_hash(f_obj)
        if not hv or not ha:
            continue
        if ha not in digest_cache:
            try:
                digest_cache[ha] = http_api.compute_file_hash(file_path, ha)
            except OSError:
                continue
        if digest_cache[ha] == hv:
            hash_matched.append(m)

    if len(hash_matched) == 1:
        return hash_matched[0], None
    return None, (
        f"CurseForge fingerprint collision for '{item['filename']}' "
        f"({len(candidates)} projects matched); skipping ambiguous match"
    )


def check_curseforge(
    items: list[dict[str, Any]], cfg: config.ContentConfig, api_key: str
) -> tuple[bool, list[str], dict[int, dict[str, Any]]]:
    """
    Batch-match local files to CurseForge via MurmurHash2 fingerprints (chunked),
    disambiguate collisions, and query compatible files concurrently.
    Returns `(fully_succeeded, warnings, results_by_item_id)`.
    """
    warnings: list[str] = []
    results: dict[int, dict[str, Any]] = {}
    hashable = [
        it
        for it in items
        if not it.get("is_dir") and not it.get("disabled") and it.get("cf_fingerprint") is not None
    ]
    if not hashable or not api_key:
        return True, warnings, results

    cf_headers = {"x-api-key": api_key}
    fingerprints = list({it["cf_fingerprint"] for it in hashable})
    fp_to_matches: dict[int, list[dict[str, Any]]] = {}
    fp_ok = True

    # Step 1: Chunked batch fingerprint lookup (gameId=432).
    for fp_chunk in ui.chunked(fingerprints, config.CF_FINGERPRINT_CHUNK):
        try:
            fp_resp = http_api.http_json(
                "https://api.curseforge.com/v1/fingerprints/432",
                method="POST",
                payload={"fingerprints": fp_chunk},
                headers=cf_headers,
            )
            for match in (fp_resp.get("data") or {}).get("exactMatches") or []:
                f_obj = match.get("file") or {}
                fp_val = f_obj.get("fileFingerprint")
                if fp_val is not None:
                    fp_to_matches.setdefault(fp_val, []).append(match)
        except Exception as err:
            fp_ok = False
            warnings.append(f"CurseForge fingerprint lookup failed: {err}")

    if not fp_to_matches:
        return fp_ok, warnings, results

    resolved_matches: dict[int, dict[str, Any]] = {}
    for item in hashable:
        cands = fp_to_matches.get(item["cf_fingerprint"], [])
        if not cands:
            continue
        chosen, col_warn = _disambiguate_cf_match(item, cands)
        if col_warn:
            warnings.append(col_warn)
        elif chosen:
            resolved_matches[id(item)] = chosen

    if not resolved_matches:
        return fp_ok, warnings, results

    # Step 2: Chunked project metadata lookup.
    mod_ids = list({m["file"]["modId"] for m in resolved_matches.values()})
    project_meta: dict[int, dict[str, Any]] = {}
    for id_chunk in ui.chunked(mod_ids, config.CF_MOD_ID_CHUNK):
        try:
            mods_resp = http_api.http_json(
                "https://api.curseforge.com/v1/mods",
                method="POST",
                payload={"modIds": id_chunk},
                headers=cf_headers,
            )
            for proj in mods_resp.get("data") or []:
                project_meta[proj["id"]] = {
                    "name": proj.get("name"),
                    "url": (proj.get("links") or {}).get(
                        "websiteUrl", f"https://www.curseforge.com/projects/{proj['id']}"
                    ),
                }
        except Exception as err:
            warnings.append(f"CurseForge project metadata lookup failed: {err}")

    # Step 3: Query compatible files per project in parallel.
    query_params: dict[str, Any] = {
        "gameVersion": cfg.mc_version,
        "pageSize": 50,
    }
    if cfg.curseforge_loader_id is not None:
        query_params["modLoaderType"] = cfg.curseforge_loader_id
    query = urllib.parse.urlencode(query_params)

    def fetch_cf_files(mod_id: int) -> tuple[int, list[dict[str, Any]] | None, str | None]:
        try:
            resp = http_api.http_json(
                f"https://api.curseforge.com/v1/mods/{mod_id}/files?{query}",
                headers=cf_headers,
            )
            return mod_id, resp.get("data") or [], None
        except Exception as err:
            return mod_id, None, str(err)

    files_by_mod_id: dict[int, list[dict[str, Any]]] = {}
    files_ok = True
    with ThreadPoolExecutor(max_workers=min(config.NET_WORKERS, len(mod_ids))) as pool:
        for mod_id, files, err in pool.map(fetch_cf_files, mod_ids):
            if err:
                files_ok = False
                warnings.append(f"CurseForge lookup skipped for project {mod_id}: {err}")
            else:
                files_by_mod_id[mod_id] = files or []

    # Step 4: Build results cleanly without mutating shared item fields.
    for item in hashable:
        match = resolved_matches.get(id(item))
        if not match:
            continue

        installed_file = match["file"]
        mod_id = installed_file["modId"]
        if mod_id not in files_by_mod_id:
            continue

        disp = installed_file.get("displayName") or installed_file.get("fileName")
        meta = project_meta.get(mod_id, {})
        installed_file_id = installed_file["id"]
        installed_dt = ui.parse_iso_datetime(installed_file.get("fileDate"))
        base_url = meta.get("url") or f"https://www.curseforge.com/projects/{mod_id}"
        installed_compat = _is_cf_file_compatible(installed_file, cfg)

        compat_files = [
            f for f in files_by_mod_id[mod_id] if _is_cf_file_compatible(f, cfg)
        ]

        latest, _ = _select_best_version(
            compat_files,
            "fileDate",
            lambda f: config.CF_RELEASE_TYPES.get(f.get("releaseType") or 1, "release"),
            cfg.release_channel,
            allow_unstable_fallback=False,
        )

        if latest:
            latest_id = latest["id"]
            latest_dt = ui.parse_iso_datetime(latest.get("fileDate"))
            if latest_id == installed_file_id:
                status = "up_to_date"
            elif not installed_compat:
                status = "update_available"
            else:
                # Only report an update for an already-compatible file if the candidate is actually newer.
                if latest_dt and installed_dt:
                    is_newer = latest_dt > installed_dt
                else:
                    is_newer = latest_id > installed_file_id
                status = "compatible_needs_update" if is_newer else "up_to_date"

            hash_value, hash_algo = _extract_cf_hash(latest)
            results[id(item)] = {
                "mod_id": mod_id,
                "file_id": latest_id,
                "installed_file_id": installed_file_id,
                "status": status,
                "installed_compat": installed_compat,
                "matched_version": str(disp) if disp else None,
                "matched_name": str(meta["name"]) if meta.get("name") else None,
                "latest_version": latest.get("displayName") or latest.get("fileName", "unknown"),
                "release_type": config.CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
                "game_versions": latest.get("gameVersions", []),
                "url": f"{base_url}/files/{latest_id}",
                "download_url": latest.get("downloadUrl"),
                "download_filename": latest.get("fileName"),
                "hash_value": hash_value,
                "hash_algo": hash_algo,
                "raw_deps": _extract_cf_deps(latest, cfg),
                "installed_deps": _extract_cf_deps(installed_file, cfg),
            }
        else:
            results[id(item)] = {
                "mod_id": mod_id,
                "file_id": installed_file_id,
                "installed_file_id": installed_file_id,
                "status": "up_to_date" if installed_compat else "no_update",
                "installed_compat": installed_compat,
                "matched_version": str(disp) if disp else None,
                "matched_name": str(meta["name"]) if meta.get("name") else None,
                "game_versions": installed_file.get("gameVersions", []),
                "url": f"{base_url}/files",
                "installed_deps": _extract_cf_deps(installed_file, cfg),
            }

    return (fp_ok and files_ok), warnings, results


def run_update_check(cfg: config.ContentConfig, cat_state: dict[str, Any]) -> None:
    """Scan and hash the category folder, query Modrinth & CurseForge in parallel, and print a report."""
    start_time = time.perf_counter()
    print(ui.c(f"\nScanning {cfg.directory}...", config.Color.CYAN))

    items = scanner.scan_local_items(cfg, compute_hashes=True, compute_cf_fingerprint=bool(config.CURSEFORGE_API_KEY))
    cat_state["items"] = items
    cat_state["loaded"] = True
    cat_state["mr_error"] = None
    cat_state["cf_error"] = None

    if not items:
        cat_state["checked"] = True
        cat_state["mr_checked"] = True
        cat_state["cf_checked"] = bool(config.CURSEFORGE_API_KEY)
        ext_list = "/".join(cfg.extensions)
        if cfg.directory.exists() and not cfg.directory.is_dir():
            print(ui.c(f"Path exists but is not a folder: {cfg.directory}\n", config.Color.RED))
        elif not cfg.directory.exists():
            print(ui.c(f"Folder does not exist yet: {cfg.directory}", config.Color.YELLOW))
            print(
                ui.c(
                    f"It will be created automatically when you download a {cfg.singular.lower()}.\n",
                    config.Color.GRAY,
                )
            )
        else:
            extra = " or pack folders" if cfg.allow_directories else ""
            print(ui.c(f"No {ext_list} files{extra} found in {cfg.directory.name}{os.sep}.\n", config.Color.YELLOW))
        return

    hashable_count = sum(1 for it in items if not it.get("is_dir") and it.get("sha512"))
    scan_errs = [it for it in items if it.get("scan_error")]
    if scan_errs:
        print(ui.c(f"  [!] {len(scan_errs)} file(s) could not be read or hashed.", config.Color.YELLOW))

    print(
        ui.c(
            f"Checking {hashable_count} {cfg.label.lower()} on Modrinth & CurseForge "
            f"(channel: {cfg.release_channel})...",
            config.Color.CYAN,
        )
    )

    mr_ok, mr_warnings, mr_results = False, [], {}
    cf_ok, cf_warnings, cf_results = (not config.CURSEFORGE_API_KEY), [], {}

    with ui.Spinner(f"Checking {hashable_count} {cfg.label.lower()} on Modrinth & CurseForge..."):
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_mr = pool.submit(check_modrinth, items, cfg)
            fut_cf = (
                pool.submit(check_curseforge, items, cfg, config.CURSEFORGE_API_KEY)
                if config.CURSEFORGE_API_KEY
                else None
            )

            try:
                mr_ok, mr_warnings, mr_results = fut_mr.result()
            except Exception as err:
                mr_ok = False
                mr_warnings = [f"Modrinth check failed: {err}"]

            if fut_cf:
                try:
                    cf_ok, cf_warnings, cf_results = fut_cf.result()
                except Exception as err:
                    cf_ok = False
                    cf_warnings = [f"CurseForge check failed: {err}"]
    if not config.CURSEFORGE_API_KEY:
        print(
            ui.c(
                "Skipping CurseForge (no API key configured — get one at https://console.curseforge.com/).",
                config.Color.YELLOW,
            )
        )

    for warn in mr_warnings:
        print(ui.c(f"  [!] {warn}", config.Color.RED if not mr_ok else config.Color.GRAY))
    for warn in cf_warnings:
        print(ui.c(f"  [!] {warn}", config.Color.RED if not cf_ok else config.Color.GRAY))

    # Merge results deterministically on the main thread (eliminates concurrent field races).
    for item in items:
        item["modrinth"] = mr_results.get(id(item))
        item["curseforge"] = cf_results.get(id(item))

        if scanner.is_generic_version(item["installed_version"]):
            mr_v = (item["modrinth"] or {}).get("matched_version")
            cf_v = (item["curseforge"] or {}).get("matched_version")
            if mr_v:
                item["installed_version"] = mr_v
            elif cf_v:
                item["installed_version"] = cf_v

        if item["name"] == item["path"].stem:
            cf_name = (item["curseforge"] or {}).get("matched_name")
            if cf_name:
                item["name"] = cf_name

    cat_state["mr_checked"] = mr_ok
    cat_state["cf_checked"] = cf_ok if config.CURSEFORGE_API_KEY else False
    cat_state["mr_error"] = "; ".join(mr_warnings) if not mr_ok else None
    cat_state["cf_error"] = "; ".join(cf_warnings) if (config.CURSEFORGE_API_KEY and not cf_ok) else None
    cat_state["checked"] = mr_ok and (cf_ok if config.CURSEFORGE_API_KEY else True)

    elapsed = time.perf_counter() - start_time
    print(ui.c(f"Scan finished in {elapsed:.1f}s.", config.Color.GRAY))
    print_report(items, cfg, cat_state)


def has_platform_update(info: dict[str, Any] | None) -> bool:
    """Return True if a platform record indicates a newer file is available."""
    return bool(info and info["status"] in ("update_available", "compatible_needs_update"))


def has_auto_update(info: dict[str, Any] | None) -> bool:
    """Return True if a platform record has an automatically downloadable update."""
    return info is not None and has_platform_update(info) and bool(info.get("download_url"))


def get_item_bucket(item: dict[str, Any], cat_state: dict[str, Any] | None = None) -> str:
    """Map an item's combined Modrinth + CurseForge results into one report bucket."""
    if item.get("disabled"):
        return "disabled"
    if item.get("is_dir"):
        return "local_folder"

    sources = [s for s in (item["modrinth"], item["curseforge"]) if s]
    if not sources:
        if item.get("scan_error"):
            return "lookup_failed"
        if cat_state and (cat_state.get("mr_error") or cat_state.get("cf_error")):
            return "lookup_failed"
        return "unknown"

    has_newer = any(has_platform_update(s) for s in sources)
    installed_compat = any(s.get("installed_compat") for s in sources)
    is_up_to_date = any(s["status"] == "up_to_date" for s in sources)

    if has_newer and installed_compat:
        return "compatible_needs_update"
    if has_newer:
        return "update_available"
    if any(s["status"] == "lookup_failed" for s in sources):
        return "lookup_failed"
    if is_up_to_date:
        return "up_to_date"
    return "no_update"


def categorize_items(
    items: list[dict[str, Any]], cat_state: dict[str, Any] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Group items into color-coded buckets and sort each alphabetically."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "update_available": [],         # GREEN
        "compatible_needs_update": [],  # YELLOW
        "up_to_date": [],               # CYAN
        "no_update": [],                # RED
        "lookup_failed": [],            # YELLOW/RED
        "disabled": [],                 # GRAY
        "local_folder": [],             # GRAY
        "unknown": [],                  # GRAY
    }

    for item in items:
        buckets[get_item_bucket(item, cat_state)].append(item)

    for key in buckets:
        buckets[key].sort(key=lambda m: m["name"].lower())

    return buckets


def _format_item_extra_tags(item: dict[str, Any]) -> str:
    """Format pack format and archive warning tags concisely."""
    parts = []
    if item.get("pack_formats"):
        parts.append(f"format {item['pack_formats']}")
    if item.get("meta_error"):
        parts.append(ui.c("[BAD ARCHIVE]", config.Color.RED, config.Color.BOLD))
    if item.get("scan_error"):
        parts.append(ui.c("[READ ERROR]", config.Color.RED, config.Color.BOLD))
    return ("  " + " ".join(parts)) if parts else ""


def print_update_entries(items: list[dict[str, Any]], accent_color: str) -> None:
    """Print detailed platform links for items with available updates."""
    if not items:
        print(ui.c("  (none)", config.Color.GRAY))
        return

    dot = ui.g("●", "*")
    for item in items:
        header = (
            f"  {dot} {ui.c(item['name'], accent_color, config.Color.BOLD)}  "
            f"{ui.c('installed: ' + item['installed_version'], config.Color.GRAY)}  "
            f"{ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
            f"{_format_item_extra_tags(item)}"
        )
        print(header)

        for label, key in (("Modrinth  ", "modrinth"), ("CurseForge", "curseforge")):
            info = item[key]
            if not info:
                continue
            if has_platform_update(info):
                badge = ui.format_release_badge(info["release_type"])
                manual_tag = (
                    "" if info.get("download_url") else f" {ui.c('[MANUAL]', config.Color.YELLOW, config.Color.BOLD)}"
                )
                print(
                    f"      {ui.c(label, config.Color.BOLD)}: "
                    f"{ui.c(info['latest_version'], accent_color)} {badge}{manual_tag}  "
                    f"{ui.c(info['url'], config.Color.BLUE)}"
                )
            elif info.get("status") == "up_to_date":
                print(f"      {ui.c(label, config.Color.DIM)}: {ui.c('up to date here', config.Color.CYAN)}")


def print_report(
    items: list[dict[str, Any]], cfg: config.ContentConfig, cat_state: dict[str, Any] | None = None
) -> None:
    """Render the full readiness dashboard and color-coded status sections."""
    buckets = categorize_items(items, cat_state)
    total = len(items)
    ready_count = (
        len(buckets["update_available"])
        + len(buckets["compatible_needs_update"])
        + len(buckets["up_to_date"])
    )
    pct = int((ready_count / total) * 100) if total else 0
    bar_w = max(12, min(24, ui.term_width() - 44))
    bar_filled = int(bar_w * ready_count / total) if total else 0
    fill_ch, empty_ch = ui.g("█", "#"), ui.g("░", ".")
    progress_bar = ui.c(fill_ch * bar_filled, config.Color.GREEN) + ui.c(
        empty_ch * (bar_w - bar_filled), config.Color.GRAY
    )

    sep = ui.g("•", "|")
    scope_tag = f" ({cfg.modrinth_loaders[0].upper()})" if cfg.key == "mods" else ""

    print("\n" + ui.c(ui.rule(heavy=True), cfg.accent_color, config.Color.BOLD))
    print(
        ui.c(
            f"  MINECRAFT {cfg.mc_version}{scope_tag} {sep} {cfg.label.upper()} REPORT "
            f"[{cfg.release_channel.upper()}]",
            cfg.accent_color,
            config.Color.BOLD,
        )
    )
    print(ui.c(f"  Folder: {cfg.directory}", config.Color.GRAY))
    print(ui.c(ui.rule(heavy=True), cfg.accent_color, config.Color.BOLD))

    print(
        f"  {cfg.mc_version} Readiness : [{progress_bar}] "
        f"{ui.c(f'{ready_count}/{total} ({pct}%)', config.Color.BOLD)}"
    )
    summary_parts = [
        ui.c(f"{len(buckets['update_available'])} Updates", config.Color.GREEN, config.Color.BOLD),
        ui.c(f"{len(buckets['compatible_needs_update'])} Compat+Update", config.Color.YELLOW, config.Color.BOLD),
        ui.c(f"{len(buckets['up_to_date'])} Up-to-Date", config.Color.CYAN, config.Color.BOLD),
        ui.c(f"{len(buckets['no_update'])} No {cfg.mc_version} Yet", config.Color.RED, config.Color.BOLD),
    ]
    if buckets["lookup_failed"]:
        summary_parts.append(ui.c(f"{len(buckets['lookup_failed'])} Check Failed", config.Color.RED))
    if buckets["unknown"]:
        summary_parts.append(ui.c(f"{len(buckets['unknown'])} Unknown", config.Color.GRAY))
    if buckets["local_folder"]:
        summary_parts.append(ui.c(f"{len(buckets['local_folder'])} Folder Pack", config.Color.GRAY))
    if buckets["disabled"]:
        summary_parts.append(ui.c(f"{len(buckets['disabled'])} Disabled", config.Color.GRAY))
    print("  Summary        : " + "  |  ".join(summary_parts))

    chk, cross = ui.g("✓", "+"), ui.g("✗", "x")

    # 1. GREEN: Update Available
    ui.print_section_header(
        "UPDATES AVAILABLE",
        len(buckets["update_available"]),
        config.Color.GREEN,
        f"New {cfg.mc_version} build ready to download",
    )
    print_update_entries(buckets["update_available"], config.Color.GREEN)

    # 2. YELLOW: Compatible with target version, newer update available
    ui.print_section_header(
        f"COMPATIBLE WITH {cfg.mc_version} — NEEDS UPDATE",
        len(buckets["compatible_needs_update"]),
        config.Color.YELLOW,
        f"Current file works on {cfg.mc_version}, newer version available",
    )
    print_update_entries(buckets["compatible_needs_update"], config.Color.YELLOW)

    # 3. CYAN: Already on the latest target version build
    ui.print_section_header(
        f"ALREADY UP TO DATE FOR {cfg.mc_version}",
        len(buckets["up_to_date"]),
        config.Color.CYAN,
        "No action needed",
    )
    if not buckets["up_to_date"]:
        print(ui.c("  (none)", config.Color.GRAY))
    else:
        for item in buckets["up_to_date"]:
            print(
                f"  {chk} {ui.c(item['name'], config.Color.CYAN, config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)}{_format_item_extra_tags(item)}"
            )

    # 4. RED: Waiting for developer release
    ui.print_section_header(
        f"NO {cfg.mc_version} UPDATE YET ({cfg.release_channel.upper()})",
        len(buckets["no_update"]),
        config.Color.RED,
        "No matching release found yet for this version/channel",
    )
    if not buckets["no_update"]:
        print(ui.c("  (none)", config.Color.GRAY))
    else:
        for item in buckets["no_update"]:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            link_str = ui.c(links[0], config.Color.GRAY) if links else ""
            print(
                f"  {cross} {ui.c(item['name'], config.Color.RED, config.Color.BOLD)}  "
                f"{ui.c(item['installed_version'], config.Color.GRAY)}  {link_str}"
                f"{_format_item_extra_tags(item)}"
            )
            fb_hint = (item.get("modrinth") or {}).get("fallback_hint")
            if fb_hint:
                gvs = ", ".join(str(v) for v in (fb_hint.get("game_versions") or [])[:8])
                print(
                    f"      {ui.c('Hint:', config.Color.YELLOW)} latest untagged build {fb_hint['version']} "
                    f"(MC: {gvs or 'untagged'})  {ui.c(fb_hint['url'], config.Color.BLUE)}"
                )

    # 5. Lookup failures (distinct from genuinely unknown files!)
    if buckets["lookup_failed"]:
        ui.print_section_header(
            "COULD NOT VERIFY (API / READ ERROR)",
            len(buckets["lookup_failed"]),
            config.Color.RED,
            "Re-run update check when online",
        )
        for item in buckets["lookup_failed"]:
            reason = item.get("scan_error") or "platform API request failed"
            print(
                f"  ! {ui.c(item['name'], config.Color.RED)}  {ui.c('(' + item['filename'] + ')', config.Color.DIM)}  "
                f"{ui.c(reason, config.Color.GRAY)}"
            )

    # 6. GRAY: Not matched on checked platforms
    if buckets["unknown"]:
        sub = (
            "Not on Modrinth (CurseForge skipped — no API key)"
            if not config.CURSEFORGE_API_KEY
            else "Custom, local, or external download"
        )
        ui.print_section_header(
            "NOT FOUND ON CHECKED PLATFORMS",
            len(buckets["unknown"]),
            config.Color.GRAY,
            sub,
        )
        for item in buckets["unknown"]:
            print(
                f"  ? {ui.c(item['name'], config.Color.GRAY)}  {ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
                f"{_format_item_extra_tags(item)}"
            )

    # 7. Unzipped folder packs
    if buckets["local_folder"]:
        ui.print_section_header(
            "UNZIPPED FOLDER PACKS (LOCAL ONLY)",
            len(buckets["local_folder"]),
            config.Color.GRAY,
            "Folder-based packs cannot be hash-matched online",
        )
        for item in buckets["local_folder"]:
            print(
                f"  / {ui.c(item['name'], config.Color.GRAY)}{_format_item_extra_tags(item)}"
            )

    # 8. Disabled files / packs
    if buckets["disabled"]:
        ui.print_section_header(
            "DISABLED (SKIPPED DURING UPDATE CHECK)",
            len(buckets["disabled"]),
            config.Color.GRAY,
            "Use Enable / Disable to re-enable",
        )
        dis_icon = ui.g("⊘", "-")
        for item in buckets["disabled"]:
            print(
                f"  {dis_icon} {ui.c(item['name'], config.Color.GRAY)}  "
                f"{ui.c('(' + item['filename'] + ')', config.Color.DIM)}"
            )

    print()
