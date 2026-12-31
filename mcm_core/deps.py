"""MCM core module: deps."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import config
from . import http_api
from . import instances
from . import platforms
from . import scanner
from . import ui

def _check_spec_compatibility(spec: dict[str, Any], cfg: config.ContentConfig) -> bool:
    """Compute real compatibility flag from a release's `game_versions` and `loaders` tags."""
    gvs = {str(v).lower() for v in (spec.get("game_versions") or [])}
    if gvs and cfg.mc_version.lower() not in gvs:
        return False
    if not gvs:
        return False
    loaders = spec.get("loaders")
    if loaders is not None and cfg.key == "mods":
        low_loaders = {str(l).lower() for l in loaders}
        return any(ldr.lower() in low_loaders for ldr in cfg.modrinth_loaders)
    return True


def _build_platform_record_from_spec(spec: dict[str, Any], cfg: config.ContentConfig) -> dict[str, Any]:
    """Construct a clean, non-stale platform record after installing or updating a file."""
    compat = _check_spec_compatibility(spec, cfg)
    rec: dict[str, Any] = {
        "status": "up_to_date" if compat else "no_update",
        "installed_compat": compat,
        "version_id": spec.get("version_id"),
        "installed_version_id": spec.get("version_id"),
        "file_id": spec.get("file_id"),
        "installed_file_id": spec.get("file_id"),
        "latest_version": spec.get("version_label", "unknown"),
        "release_type": spec.get("release_type", "release"),
        "game_versions": list(spec.get("game_versions") or []),
        "url": spec.get("page_url", ""),
        "hash_value": spec.get("hash_value"),
        "hash_algo": spec.get("hash_algo"),
        "raw_deps": list(spec.get("raw_deps") or []),
        "installed_deps": list(spec.get("raw_deps") or []),
    }
    if spec["platform"] == "modrinth":
        rec["project_id"] = spec["project_id"]
    else:
        rec["mod_id"] = spec["project_id"]
    return rec


def search_modrinth_catalog(
    query: str,
    cfg: config.ContentConfig,
    limit: int = config.SEARCH_PAGE_SIZE,
    offset: int = 0,
    ignore_version: bool = False,
) -> list[dict[str, Any]]:
    """Search Modrinth strictly within the active category's project type/facets."""
    facets: list[list[str]] = [[facet] for facet in cfg.modrinth_search_facets]
    if not ignore_version:
        facets.append([f"versions:{cfg.mc_version}"])

    params = urllib.parse.urlencode(
        {"query": query, "limit": limit, "offset": offset, "facets": json.dumps(facets)}
    )
    resp = http_api.http_json(f"https://api.modrinth.com/v2/search?{params}")

    results = []
    for hit in resp.get("hits") or []:
        slug = hit.get("slug") or hit["project_id"]
        results.append(
            {
                "platform": "modrinth",
                "id": hit["project_id"],
                "slug": slug,
                "name": hit.get("title") or slug,
                "author": hit.get("author") or "unknown",
                "summary": hit.get("description") or "",
                "downloads": int(hit.get("downloads") or 0),
                "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{slug}",
                "ignore_version": ignore_version,
            }
        )
    return results


def search_curseforge_catalog(
    query: str,
    cfg: config.ContentConfig,
    api_key: str,
    limit: int = config.SEARCH_PAGE_SIZE,
    index: int = 0,
    ignore_version: bool = False,
) -> list[dict[str, Any]]:
    """Search CurseForge strictly within the active category's `classId`."""
    if not api_key:
        return []

    param_dict: dict[str, Any] = {
        "gameId": 432,
        "classId": cfg.curseforge_class_id,
        "searchFilter": query,
        "sortField": 2,  # Popularity
        "sortOrder": "desc",
        "pageSize": limit,
        "index": index,
    }
    if not ignore_version:
        param_dict["gameVersion"] = cfg.mc_version
    if cfg.curseforge_loader_id is not None:
        param_dict["modLoaderType"] = cfg.curseforge_loader_id

    params = urllib.parse.urlencode(param_dict)
    resp = http_api.http_json(
        f"https://api.curseforge.com/v1/mods/search?{params}",
        headers={"x-api-key": api_key},
    )

    results = []
    for item in resp.get("data") or []:
        authors = item.get("authors") or []
        author_name = authors[0].get("name", "unknown") if authors else "unknown"
        results.append(
            {
                "platform": "curseforge",
                "id": item["id"],
                "slug": item.get("slug") or str(item["id"]),
                "name": item.get("name") or f"Project {item['id']}",
                "author": author_name,
                "summary": item.get("summary") or "",
                "downloads": int(item.get("downloadCount") or 0),
                "url": (item.get("links") or {}).get(
                    "websiteUrl", f"https://www.curseforge.com/projects/{item['id']}"
                ),
                "ignore_version": ignore_version,
            }
        )
    return results


def _build_modrinth_install_spec(
    latest: dict[str, Any],
    project_id: str | int,
    item_name: str,
    cfg: config.ContentConfig,
    used_unstable_fallback: bool = False,
) -> dict[str, Any] | None:
    """Build a normalized install spec from a Modrinth version object."""
    files = latest.get("files") or []
    if not files:
        return None
    primary = platforms._pick_modrinth_file(latest)
    sha512 = (primary.get("hashes") or {}).get("sha512")
    default_ext = cfg.extensions[0]
    safe_name = ui.sanitize_filename(primary.get("filename") or f"{item_name}{default_ext}", f"{item_name}{default_ext}")
    return {
        "platform": "modrinth",
        "project_id": project_id,
        "version_id": latest.get("id"),
        "file_id": None,
        "name": item_name,
        "version_label": latest.get("version_number", "unknown"),
        "release_type": latest.get("version_type", "release"),
        "game_versions": list(latest.get("game_versions") or []),
        "loaders": list(latest.get("loaders") or []),
        "filename": safe_name,
        "download_url": primary.get("url"),
        "page_url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}/version/{latest['id']}",
        "hash_value": sha512,
        "hash_algo": "sha512" if sha512 else None,
        "raw_deps": platforms._extract_modrinth_deps(latest, cfg),
        "unstable_fallback": used_unstable_fallback,
    }


def fetch_latest_install_file(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    cfg: config.ContentConfig,
    pinned_version_id: str | None = None,
    ignore_version: bool = False,
    allow_unstable_fallback: bool = True,
) -> dict[str, Any] | None:
    """
    Resolve the downloadable file and required dependencies for a project.
    When `pinned_version_id` is supplied on Modrinth, fetches and validates the pinned
    version FIRST instead of ignoring it in favor of the latest release.
    """
    default_ext = cfg.extensions[0]

    if platform == "modrinth":
        # Priority 1: explicitly pinned dependency version MUST be fetched and validated first.
        if pinned_version_id:
            pinned = http_api.http_json(f"https://api.modrinth.com/v2/version/{pinned_version_id}")
            if not isinstance(pinned, dict):
                raise RuntimeError(f"Pinned version {pinned_version_id} returned invalid data")
            if pinned.get("project_id") and pinned.get("project_id") != project_id:
                raise RuntimeError(
                    f"Pinned version {pinned_version_id} does not belong to project {project_id}"
                )
            if not ignore_version and not platforms._is_modrinth_version_compatible(pinned, cfg):
                gvs = ", ".join(str(v) for v in (pinned.get("game_versions") or [])[:6]) or "none"
                ldrs = ", ".join(str(l) for l in (pinned.get("loaders") or [])) or "none"
                raise RuntimeError(
                    f"Pinned version {pinned.get('version_number', pinned_version_id)} "
                    f"is incompatible with MC {cfg.mc_version} / {cfg.modrinth_loaders[0]} "
                    f"(tagged MC: {gvs}; loaders: {ldrs})"
                )
            return _build_modrinth_install_spec(pinned, project_id, item_name, cfg)

        # Priority 2: newest compatible release respecting RELEASE_CHANNEL.
        param_dict: dict[str, str] = {"loaders": json.dumps(list(cfg.modrinth_loaders))}
        if not ignore_version:
            param_dict["game_versions"] = json.dumps([cfg.mc_version])
        params = urllib.parse.urlencode(param_dict)
        versions = http_api.http_json(f"https://api.modrinth.com/v2/project/{project_id}/version?{params}")
        latest, used_fb = platforms._select_best_version(
            versions if isinstance(versions, list) else [],
            "date_published",
            lambda v: v.get("version_type"),
            cfg.release_channel,
            allow_unstable_fallback=allow_unstable_fallback,
        )
        if not latest:
            return None
        return _build_modrinth_install_spec(
            latest, project_id, item_name, cfg, used_unstable_fallback=used_fb
        )

    # CurseForge
    cf_params: dict[str, Any] = {"pageSize": 50}
    if not ignore_version:
        cf_params["gameVersion"] = cfg.mc_version
    if cfg.curseforge_loader_id is not None:
        cf_params["modLoaderType"] = cfg.curseforge_loader_id

    resp = http_api.http_json(
        f"https://api.curseforge.com/v1/mods/{project_id}/files?{urllib.parse.urlencode(cf_params)}",
        headers={"x-api-key": config.CURSEFORGE_API_KEY},
    )
    all_files = resp.get("data") or []
    candidates = (
        [f for f in all_files if platforms._is_cf_file_compatible(f, cfg)]
        if not ignore_version
        else all_files
    )
    latest, used_fb = platforms._select_best_version(
        candidates,
        "fileDate",
        lambda f: config.CF_RELEASE_TYPES.get(f.get("releaseType") or 1, "release"),
        cfg.release_channel,
        allow_unstable_fallback=allow_unstable_fallback,
    )
    if not latest:
        return None

    hash_value, hash_algo = platforms._extract_cf_hash(latest)
    raw_name = latest.get("fileName") or f"{item_name}{default_ext}"
    return {
        "platform": "curseforge",
        "project_id": project_id,
        "version_id": None,
        "file_id": latest.get("id"),
        "name": item_name,
        "version_label": latest.get("displayName") or latest.get("fileName", "unknown"),
        "release_type": config.CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
        "game_versions": list(latest.get("gameVersions") or []),
        "loaders": None,
        "filename": ui.sanitize_filename(raw_name, f"{item_name}{default_ext}"),
        "download_url": latest.get("downloadUrl"),
        "page_url": f"{base_url}/files/{latest['id']}",
        "hash_value": hash_value,
        "hash_algo": hash_algo,
        "raw_deps": platforms._extract_cf_deps(latest, cfg),
        "unstable_fallback": used_fb,
    }


def _get_installed_version_id(plat_info: Any) -> str | None:
    """Return the actually installed Modrinth version ID (never the candidate latest update ID)."""
    if not isinstance(plat_info, dict):
        return None
    if "installed_version_id" in plat_info:
        val = plat_info.get("installed_version_id")
        return str(val) if val is not None else None
    if plat_info.get("status") in ("update_available", "compatible_needs_update"):
        return None
    val = plat_info.get("version_id")
    return str(val) if val is not None else None


def _get_installed_file_id(plat_info: Any) -> Any:
    """Return the actually installed CurseForge file ID (never the candidate latest update ID)."""
    if not isinstance(plat_info, dict):
        return None
    if "installed_file_id" in plat_info:
        return plat_info.get("installed_file_id")
    if plat_info.get("status") in ("update_available", "compatible_needs_update"):
        return None
    return plat_info.get("file_id")


def _fetch_local_item_deps(
    local_item: dict[str, Any],
    platform: str,
    cfg: config.ContentConfig,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Retrieve required dependencies for an already-installed mod so transitive chains
    like A -> B (installed) -> C (missing) still resolve C.
    Returns `(deps, error_message)`. On lookup failure `error_message` is non-None
    so callers surface unresolved transitive dependencies instead of hiding them.
    """
    plat_info = local_item.get(platform)
    if isinstance(plat_info, dict) and isinstance(plat_info.get("installed_deps"), list):
        return list(plat_info["installed_deps"]), None

    if local_item.get("is_dir"):
        return [], None

    if platform == "modrinth":
        ver_id = _get_installed_version_id(plat_info)
        if ver_id:
            try:
                v_obj = http_api.http_json(f"https://api.modrinth.com/v2/version/{ver_id}")
                if isinstance(v_obj, dict):
                    return platforms._extract_modrinth_deps(v_obj, cfg), None
                return [], f"Invalid Modrinth response while checking dependencies of {local_item['name']}"
            except Exception as err:
                return [], f"Failed to look up dependencies of {local_item['name']} ({ver_id}): {err}"
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = http_api.hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return [], f"Could not hash {local_item['filename']} to verify transitive dependencies"
            v_obj = http_api.http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if isinstance(v_obj, dict):
                return platforms._extract_modrinth_deps(v_obj, cfg), None
            return [], f"Invalid Modrinth response while checking dependencies of {local_item['name']}"
        except Exception as err:
            return [], f"Failed to verify transitive dependencies of {local_item['name']} on Modrinth: {err}"

    if platform == "curseforge":
        installed_fid = _get_installed_file_id(plat_info)
        if isinstance(plat_info, dict) and plat_info.get("mod_id") and installed_fid:
            try:
                resp = http_api.http_json(
                    f"https://api.curseforge.com/v1/mods/{plat_info['mod_id']}/files/{installed_fid}",
                    headers={"x-api-key": config.CURSEFORGE_API_KEY},
                )
                f_obj = resp.get("data") if isinstance(resp, dict) else None
                if isinstance(f_obj, dict):
                    return platforms._extract_cf_deps(f_obj, cfg), None
                return [], f"Invalid CurseForge response while checking dependencies of {local_item['name']}"
            except Exception as err:
                return (
                    [],
                    f"Failed to look up dependencies of {local_item['name']} "
                    f"(file {installed_fid}): {err}",
                )
        return (
            [],
            f"Could not verify transitive dependencies of {local_item['name']} on CurseForge "
            "(missing CurseForge file metadata)",
        )

    return [], None


def _check_local_dep_compatibility(
    local_item: dict[str, Any],
    platform: str,
    pinned_version_id: str | None,
    cfg: config.ContentConfig,
) -> tuple[bool | None, str | None]:
    """
    Verify whether an already-installed dependency satisfies the target MC version,
    loader, and any pinned version constraint.
    Returns `(is_compatible, reason)`:
      - `True, None`: verified compatible
      - `False, reason`: confirmed incompatible (caller may upgrade/replace)
      - `None, reason`: lookup/verification failed (caller MUST treat as unresolved)
    """
    plat_info = local_item.get(platform)

    if pinned_version_id and platform == "modrinth":
        known_vid = _get_installed_version_id(plat_info)
        if known_vid:
            if known_vid != pinned_version_id:
                return False, f"installed version ({local_item['installed_version']}) != required pinned version"
            if isinstance(plat_info, dict) and plat_info.get("installed_compat") is False:
                return (
                    False,
                    f"installed pinned version ({local_item['installed_version']}) is incompatible with MC {cfg.mc_version}",
                )
            return True, None
        if local_item.get("is_dir"):
            return None, f"cannot verify pinned version requirement for folder '{local_item['filename']}'"
        # Verify by hashing just this single local dependency candidate.
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = http_api.hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return None, f"could not hash '{local_item['filename']}' to verify pinned requirement"
            v_obj = http_api.http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if not isinstance(v_obj, dict):
                return None, f"invalid Modrinth response while verifying pinned version for '{local_item['filename']}'"
            if v_obj.get("id") != pinned_version_id:
                return False, (
                    f"installed {v_obj.get('version_number', local_item['installed_version'])} "
                    f"does not match pinned requirement"
                )
            if not platforms._is_modrinth_version_compatible(v_obj, cfg):
                return False, (
                    f"installed pinned version {v_obj.get('version_number', local_item['installed_version'])} "
                    f"is not tagged for MC {cfg.mc_version} / {cfg.modrinth_loaders[0]}"
                )
            return True, None
        except Exception as err:
            return None, f"failed to verify pinned version for '{local_item['filename']}': {err}"

    if isinstance(plat_info, dict) and plat_info.get("installed_compat") is False:
        return False, f"installed version ({local_item['installed_version']}) is incompatible with MC {cfg.mc_version}"

    # If the mod has never been checked on Modrinth yet, hash this single dep to check MC compatibility.
    if plat_info is None and platform == "modrinth" and not local_item.get("is_dir"):
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = http_api.hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return None, f"could not hash '{local_item['filename']}' to verify MC {cfg.mc_version} compatibility"
            v_obj = http_api.http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if not isinstance(v_obj, dict):
                return None, f"invalid Modrinth response while verifying compatibility for '{local_item['filename']}'"
            if not platforms._is_modrinth_version_compatible(v_obj, cfg):
                return False, (
                    f"installed {v_obj.get('version_number', local_item['installed_version'])} "
                    f"is not tagged for MC {cfg.mc_version} / {cfg.modrinth_loaders[0]}"
                )
        except Exception as err:
            return None, f"failed to verify MC {cfg.mc_version} compatibility for '{local_item['filename']}': {err}"

    return True, None


def _validate_planned_dep(
    pid: str | int,
    vid: str | None,
    platform: str,
    planned_map: dict[str | int, dict[str, Any]],
) -> dict[str, str] | None:
    """
    Validate that a planned update entry satisfies an optional pinned version constraint.
    Returns an `unavailable_deps` dict if validation fails, else None.
    """
    p_info = planned_map.get(pid) or {}
    p_url = str(
        p_info.get("url")
        or (
            f"https://modrinth.com/mod/{pid}"
            if platform == "modrinth"
            else f"https://www.curseforge.com/projects/{pid}"
        )
    )
    p_name = str(p_info.get("name") or pid)
    p_ver = str(p_info.get("version_label") or p_info.get("version_id") or "unknown")
    if not vid:
        return None
    planned_vid = p_info.get("version_id")
    if not planned_vid:
        return {
            "name": p_name,
            "reason": f"Cannot verify planned update ({p_ver}) satisfies required pinned version {vid}",
            "url": p_url,
        }
    if str(planned_vid) != str(vid):
        return {
            "name": p_name,
            "reason": f"Planned update ({p_ver}) does not match required pinned version {vid}",
            "url": p_url,
        }
    return None


def resolve_required_dependencies(
    root_file_info: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: config.ContentConfig,
    planned_project_ids: set[str | int] | None = None,
    planned_versions: dict[str | int, dict[str, Any]] | None = None,
    cfg_data: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Walk the required dependency graph breadth-first:
      - Respects pinned version IDs and detects conflicting version pins
      - Validates planned update versions against pinned dependency requirements
      - Verifies compatibility of already-installed dependencies (never fails open)
      - Traverses transitive dependencies even through ALREADY-INSTALLED and PLANNED mods
      - Surfaces missing-ID and lookup errors instead of swallowing them
      - Only queues transitive deps when their parent is downloadable

    Returns `(installed_deps, missing_deps, unavailable_deps)`.
    """
    if not cfg.check_dependencies:
        return [], [], []

    platform = root_file_info["platform"]
    root_pid = root_file_info["project_id"]
    planned_map: dict[str | int, dict[str, Any]] = dict(planned_versions or {})
    planned: set[str | int] = set(planned_project_ids or ()) | set(planned_map.keys())

    visited_pids: set[str | int] = {root_pid}
    pinned_by_pid: dict[str | int, str | None] = {root_pid: root_file_info.get("version_id")}
    pending_raw = list(root_file_info.get("raw_deps") or [])

    installed_deps: list[dict[str, Any]] = []
    missing_deps: list[dict[str, Any]] = []
    unavailable_deps: list[dict[str, Any]] = []

    def _record_pin_conflict(pid: str | int, vid: str | None) -> None:
        if pid in planned:
            conflict = _validate_planned_dep(pid, vid, platform, planned_map)
            if conflict is not None:
                unavailable_deps.append(conflict)
            return
        existing_pin = pinned_by_pid.get(pid)
        dep_url = (
            f"https://modrinth.com/mod/{pid}"
            if platform == "modrinth"
            else f"https://www.curseforge.com/projects/{pid}"
        )
        if vid and existing_pin and vid != existing_pin:
            unavailable_deps.append(
                {
                    "name": str(pid),
                    "reason": f"Conflicting pinned dependency versions required ({existing_pin} vs {vid})",
                    "url": dep_url,
                }
            )
        elif vid and not existing_pin and pid != root_pid:
            unavailable_deps.append(
                {
                    "name": str(pid),
                    "reason": f"Pinned version {vid} requested alongside unpinned version of the same mod",
                    "url": dep_url,
                }
            )

    while pending_raw:
        batch_specs: list[dict[str, Any]] = []
        version_only_ids: list[str] = []

        for dep in pending_raw:
            pid = dep.get("project_id")
            vid = dep.get("version_id")
            if pid is None:
                if not vid:
                    unavailable_deps.append(
                        {
                            "name": "Unknown required dependency",
                            "reason": "Dependency record omitted both project_id and version_id",
                            "url": root_file_info.get("page_url", ""),
                        }
                    )
                elif platform == "modrinth":
                    version_only_ids.append(str(vid))
                else:
                    unavailable_deps.append(
                        {
                            "name": f"Dependency version {vid}",
                            "reason": "Unresolvable dependency entry (missing project ID)",
                            "url": root_file_info.get("page_url", ""),
                        }
                    )
                continue

            if pid in visited_pids:
                _record_pin_conflict(pid, vid)
                continue

            if pid in planned:
                visited_pids.add(pid)
                p_info = planned_map.get(pid) or {}
                pinned_by_pid[pid] = str(p_info["version_id"]) if p_info.get("version_id") else vid
                conflict = _validate_planned_dep(pid, vid, platform, planned_map)
                if conflict is not None:
                    unavailable_deps.append(conflict)
                    continue
                if p_info.get("raw_deps"):
                    pending_raw.extend(p_info["raw_deps"])
                continue

            visited_pids.add(pid)
            pinned_by_pid[pid] = vid
            batch_specs.append({"project_id": pid, "version_id": vid})

        pending_raw = []

        # Chunked resolution for Modrinth version-only dependency specs.
        if version_only_ids and platform == "modrinth":
            unique_vids = list(dict.fromkeys(version_only_ids))
            resolved_vids: set[str] = set()
            for vid_chunk in ui.chunked(unique_vids, config.MODRINTH_ID_CHUNK):
                try:
                    v_params = urllib.parse.urlencode({"ids": json.dumps(vid_chunk)})
                    v_list = http_api.http_json(f"https://api.modrinth.com/v2/versions?{v_params}")
                    for v_obj in (v_list if isinstance(v_list, list) else []):
                        vid_val = str(v_obj.get("id") or "")
                        resolved_vids.add(vid_val)
                        pid = v_obj.get("project_id")
                        if not pid:
                            continue
                        if pid in visited_pids:
                            _record_pin_conflict(pid, vid_val)
                            continue
                        if pid in planned:
                            visited_pids.add(pid)
                            p_info = planned_map.get(pid) or {}
                            pinned_by_pid[pid] = (
                                str(p_info["version_id"]) if p_info.get("version_id") else vid_val
                            )
                            conflict = _validate_planned_dep(pid, vid_val, platform, planned_map)
                            if conflict is not None:
                                unavailable_deps.append(conflict)
                                continue
                            if p_info.get("raw_deps"):
                                pending_raw.extend(p_info["raw_deps"])
                            continue
                        visited_pids.add(pid)
                        pinned_by_pid[pid] = vid_val
                        batch_specs.append({"project_id": pid, "version_id": vid_val})
                except Exception as err:
                    for vid_val in vid_chunk:
                        unavailable_deps.append(
                            {
                                "name": f"Dependency version {vid_val}",
                                "reason": f"Failed to resolve version-only dependency: {err}",
                                "url": root_file_info.get("page_url", ""),
                            }
                        )
                    continue

            for vid_val in unique_vids:
                if vid_val not in resolved_vids and not any(
                    vid_val in u["name"] for u in unavailable_deps
                ):
                    unavailable_deps.append(
                        {
                            "name": f"Dependency version {vid_val}",
                            "reason": "Version ID not found on Modrinth",
                            "url": root_file_info.get("page_url", ""),
                        }
                    )

        if not batch_specs:
            continue

        # Chunked project metadata lookup (never silently discard failures).
        meta_by_id: dict[str | int, dict[str, str]] = {}
        ids_list = [spec["project_id"] for spec in batch_specs]
        meta_err: str | None = None

        if platform == "modrinth":
            for id_chunk in ui.chunked(ids_list, config.MODRINTH_ID_CHUNK):
                try:
                    p_params = urllib.parse.urlencode({"ids": json.dumps(id_chunk)})
                    projects = http_api.http_json(f"https://api.modrinth.com/v2/projects?{p_params}")
                    for proj in (projects if isinstance(projects, list) else []):
                        slug = proj.get("slug") or proj["id"]
                        meta_by_id[proj["id"]] = {
                            "name": proj.get("title") or slug,
                            "slug": slug,
                            "url": f"https://modrinth.com/mod/{slug}",
                        }
                except Exception as err:
                    meta_err = str(err)
        else:
            for id_chunk in ui.chunked(ids_list, config.CF_MOD_ID_CHUNK):
                try:
                    resp = http_api.http_json(
                        "https://api.curseforge.com/v1/mods",
                        method="POST",
                        payload={"modIds": id_chunk},
                        headers={"x-api-key": config.CURSEFORGE_API_KEY},
                    )
                    for proj in resp.get("data") or []:
                        meta_by_id[proj["id"]] = {
                            "name": proj.get("name") or f"Project {proj['id']}",
                            "slug": proj.get("slug") or str(proj["id"]),
                            "url": (proj.get("links") or {}).get(
                                "websiteUrl", f"https://www.curseforge.com/projects/{proj['id']}"
                            ),
                        }
                except Exception as err:
                    meta_err = str(err)

        if meta_err:
            print(
                ui.c(
                    f"  [!] Warning: partial metadata lookup failure for dependencies ({meta_err})",
                    config.Color.YELLOW,
                )
            )

        # Separate compatible installed dependencies from missing/incompatible ones.
        missing_specs: list[dict[str, Any]] = []
        installed_to_traverse: list[dict[str, Any]] = []
        for spec in batch_specs:
            pid = spec["project_id"]
            meta = meta_by_id.get(
                pid,
                {
                    "name": str(pid),
                    "slug": str(pid),
                    "url": (
                        f"https://modrinth.com/mod/{pid}"
                        if platform == "modrinth"
                        else f"https://www.curseforge.com/projects/{pid}"
                    ),
                },
            )
            spec["meta"] = meta

            local_match, match_kind = scanner.find_installed_item(
                items, platform, project_id=pid, slug=meta["slug"], title=meta["name"]
            )
            if local_match and match_kind == "title":
                print(
                    ui.c(
                        f"  [!] Ignoring display-name-only match for dependency '{meta['name']}' "
                        f"({local_match['filename']}) to avoid accepting or replacing an unrelated mod.",
                        config.Color.YELLOW,
                    )
                )
                local_match = None
            if local_match:
                is_compat, incompat_reason = _check_local_dep_compatibility(
                    local_match, platform, spec.get("version_id"), cfg
                )
                if is_compat is True:
                    installed_deps.append({"name": meta["name"], "local_item": local_match})
                    installed_to_traverse.append(local_match)
                elif is_compat is False:
                    if instances.is_item_ignored(local_match, cfg_data):
                        unavailable_deps.append(
                            {
                                "name": meta["name"],
                                "reason": (
                                    f"Required upgrade blocked: '{local_match['name']}' is ignored "
                                    f"in {config.MCM_CONFIG_FILENAME} ({incompat_reason})"
                                ),
                                "url": meta["url"],
                            }
                        )
                        continue
                    pin_val = instances.get_item_pin(local_match, platform, cfg_data)
                    if pin_val:
                        unavailable_deps.append(
                            {
                                "name": meta["name"],
                                "reason": (
                                    f"Required upgrade blocked: '{local_match['name']}' is pinned "
                                    f"to {pin_val} in {config.MCM_CONFIG_FILENAME} ({incompat_reason})"
                                ),
                                "url": meta["url"],
                            }
                        )
                        continue
                    spec["replaces_item"] = local_match
                    spec["incompat_reason"] = incompat_reason
                    missing_specs.append(spec)
                else:
                    unavailable_deps.append(
                        {
                            "name": meta["name"],
                            "reason": incompat_reason or "Could not verify compatibility of installed dependency",
                            "url": meta["url"],
                        }
                    )
            else:
                missing_specs.append(spec)

        # Traverse transitive dependencies even through ALREADY-INSTALLED dependencies (A -> B -> C).
        for local_item in installed_to_traverse:
            trans_deps, trans_err = _fetch_local_item_deps(local_item, platform, cfg)
            if trans_err:
                unavailable_deps.append(
                    {
                        "name": local_item["name"],
                        "reason": trans_err,
                        "url": (local_item.get(platform) or {}).get("url", ""),
                    }
                )
            elif trans_deps:
                pending_raw.extend(trans_deps)

        if not missing_specs:
            continue

        def fetch_one_dep(
            spec: dict[str, Any],
        ) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
            try:
                info = fetch_latest_install_file(
                    platform,
                    spec["project_id"],
                    spec["meta"]["name"],
                    spec["meta"]["url"],
                    cfg,
                    pinned_version_id=spec.get("version_id"),
                )
                return spec, info, None
            except Exception as err:
                return spec, None, str(err)

        loader_name = cfg.modrinth_loaders[0]
        with ThreadPoolExecutor(max_workers=min(config.NET_WORKERS, len(missing_specs))) as pool:
            for spec, dep_file, err in pool.map(fetch_one_dep, missing_specs):
                meta = spec["meta"]
                if err or not dep_file:
                    reason = err or f"No {cfg.mc_version} {loader_name} build found"
                    if spec.get("incompat_reason"):
                        reason = f"{spec['incompat_reason']}; {reason}"
                    unavailable_deps.append(
                        {"name": meta["name"], "reason": reason, "url": meta["url"]}
                    )
                    continue

                if not dep_file.get("download_url"):
                    no_dl_reason = (
                        "Direct API download disabled by author on CurseForge"
                        if platform == "curseforge"
                        else "No direct download URL provided by Modrinth"
                    )
                    unavailable_deps.append(
                        {
                            "name": meta["name"],
                            "reason": no_dl_reason,
                            "url": dep_file["page_url"],
                        }
                    )
                    # Do NOT queue transitive deps when this parent cannot be downloaded.
                    continue

                if spec.get("replaces_item") is not None:
                    dep_file["replaces_path"] = spec["replaces_item"]["path"]
                    dep_file["replaces_item"] = spec["replaces_item"]
                    dep_file["incompat_reason"] = spec.get("incompat_reason")

                dep_file["is_pinned"] = bool(spec.get("version_id"))
                if dep_file.get("raw_deps"):
                    pending_raw.extend(dep_file["raw_deps"])

                missing_deps.append(dep_file)

    # Build a compact ASCII/Unicode dependency tree attached to root_file_info (preserves return tuple).
    tree_children: list[dict[str, Any]] = []
    for d in installed_deps:
        local = d["local_item"]
        tree_children.append(
            {"label": f"{d['name']} {local.get('installed_version', '')}".strip(), "status": "[installed]", "children": []}
        )
    for d in missing_deps:
        tag = "[upgrade]" if d.get("incompat_reason") else "[+ will install]"
        tree_children.append(
            {"label": f"{d['name']} {d.get('version_label', '')}".strip(), "status": tag, "children": []}
        )
    for d in unavailable_deps:
        tree_children.append(
            {"label": f"{d['name']}", "status": f"[! {ui.truncate(d.get('reason', 'unavailable'), 48)}]", "children": []}
        )
    root_label = str(root_file_info.get("name") or root_file_info.get("project_id") or "Project")
    if root_file_info.get("version_label"):
        root_label = f"{root_label} {root_file_info['version_label']}"
    root_file_info["dep_tree"] = {"label": root_label, "children": tree_children}

    return installed_deps, missing_deps, unavailable_deps
