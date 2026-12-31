"""MCM core module: scanner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

from . import config
from . import http_api
from . import ui

def _parse_manifest_version(text: str) -> str | None:
    """Extract `Implementation-Version` from `META-INF/MANIFEST.MF` (handles line folding)."""
    unfolded_lines: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.startswith(" ") and unfolded_lines:
            unfolded_lines[-1] += raw_line[1:]
        else:
            unfolded_lines.append(raw_line)
    for line in unfolded_lines:
        if line.lower().startswith("implementation-version:"):
            val = line.split(":", 1)[1].strip()
            if val:
                return val
    return None


def _strip_toml_comment(line: str) -> str:
    """Strip `#` comments outside single/double quoted strings."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _parse_toml_scalar(raw: str) -> str | None:
    """Parse a simple TOML string scalar (double- or single-quoted)."""
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    return None


def _parse_simple_mods_toml(text: str) -> list[dict[str, Any]]:
    """
    Minimal fallback parser for `mods.toml` / `neoforge.mods.toml` on Python 3.10
    (where stdlib `tomllib` is unavailable). Extracts `[[mods]]` entries safely.
    """
    mods: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_multiline: str | None = None

    for raw_line in text.splitlines():
        if in_multiline is not None:
            if in_multiline in raw_line:
                in_multiline = None
            continue

        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue

        if line.startswith("["):
            if line == "[[mods]]":
                current = {}
                mods.append(current)
            else:
                current = None
            continue

        if current is None or "=" not in line:
            continue

        key, val_part = line.split("=", 1)
        key = key.strip()
        val_stripped = val_part.strip()

        if val_stripped.startswith('"""') or val_stripped.startswith("'''"):
            delim = val_stripped[:3]
            if val_stripped.count(delim) < 2:
                in_multiline = delim
            continue

        if key in ("modId", "displayName", "version"):
            parsed = _parse_toml_scalar(val_stripped)
            if parsed is not None:
                current[key] = parsed

    return mods


def parse_mods_toml(text: str) -> list[dict[str, Any]]:
    """Parse `[[mods]]` entries from Forge `mods.toml` or NeoForge `neoforge.mods.toml`."""
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            raw_mods = data.get("mods") or []
            if isinstance(raw_mods, list):
                return [m for m in raw_mods if isinstance(m, dict)]
        except Exception:
            pass
    return _parse_simple_mods_toml(text)


def extract_pack_format_label(pack_info: dict[str, Any]) -> str | None:
    """
    Extract pack format number or supported format range from `pack.mcmeta`.
    Supports legacy `pack_format`, `supported_formats` (int / list / dict),
    and 1.21.9+ `min_format` / `max_format`.
    """
    def _fmt_bound(val: Any) -> str:
        if isinstance(val, list) and val:
            return ".".join(str(x) for x in val)
        return str(val)

    sup = pack_info.get("supported_formats")
    if isinstance(sup, dict):
        lo = sup.get("min_inclusive")
        hi = sup.get("max_inclusive")
        if lo is not None and hi is not None:
            return f"{lo}" if lo == hi else f"{lo}-{hi}"
    elif isinstance(sup, list) and len(sup) == 2:
        return f"{sup[0]}" if sup[0] == sup[1] else f"{sup[0]}-{sup[1]}"
    elif isinstance(sup, int):
        return str(sup)

    min_f = pack_info.get("min_format")
    max_f = pack_info.get("max_format")
    if min_f is not None and max_f is not None:
        lo_s, hi_s = _fmt_bound(min_f), _fmt_bound(max_f)
        return lo_s if lo_s == hi_s else f"{lo_s}-{hi_s}"
    if min_f is not None:
        return _fmt_bound(min_f)

    pf = pack_info.get("pack_format")
    if pf is not None:
        return str(pf)
    return None


def is_generic_version(version: str) -> bool:
    """Return True if an item lacks a concrete version string (e.g. 'zip', 'unknown', 'folder')."""
    return version in ("zip", "unknown", "folder", "unversioned") or version.startswith(
        "pack_format "
    )


def _is_disabled_path(path: Path) -> bool:
    """Return True if a file or pack directory carries the `.disabled` toggle suffix."""
    return path.name.lower().endswith(".disabled")


def _strip_disabled_suffix(name: str) -> str:
    """Strip a single trailing `.disabled` suffix (case-insensitive) without altering casing."""
    if name.lower().endswith(".disabled"):
        return name[: -len(".disabled")]
    return name


def _strip_json_comments_and_trailing_commas(text: str) -> str:
    """Clean JSON5/Gson-style comments and trailing commas outside quoted strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escaped = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1

    # Remove trailing commas before } or ] outside quoted strings.
    cleaned = "".join(out)
    res: list[str] = []
    i = 0
    n = len(cleaned)
    in_str = False
    escaped = False
    while i < n:
        ch = cleaned[i]
        if in_str:
            res.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            res.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < n and cleaned[j] in " \t\r\n":
                j += 1
            if j < n and cleaned[j] in "}]":
                i += 1
                continue
            res.append(ch)
            i += 1
        else:
            res.append(ch)
            i += 1
    return "".join(res)


def _parse_lenient_json(text: str) -> Any:
    """Parse JSON tolerating unescaped control chars, comments, and trailing commas (like Gson)."""
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        return json.loads(_strip_json_comments_and_trailing_commas(text), strict=False)


def read_item_metadata(file_path: Path, cfg: config.ContentConfig) -> dict[str, Any]:
    """
    Read display name, internal ID(s), version, loader tags, pack format info, and any
    archive error from a local archive or pack directory without extracting the full archive.
    """
    eff_name = _strip_disabled_suffix(file_path.name)
    stem = eff_name if file_path.is_dir() else Path(eff_name).stem
    result: dict[str, Any] = {
        "name": stem,
        "item_id": stem,
        "version": "folder" if file_path.is_dir() else ("unknown" if cfg.key == "mods" else "zip"),
        "provides": [],
        "mod_entries": [],
        "mod_loaders": [],
        "pack_formats": None,
        "meta_error": None,
    }

    if file_path.is_dir():
        if cfg.key in ("resourcepacks", "datapacks"):
            mcmeta = file_path / "pack.mcmeta"
            if mcmeta.exists():
                try:
                    meta = _parse_lenient_json(mcmeta.read_text(encoding="utf-8-sig", errors="replace"))
                    if not isinstance(meta, dict):
                        result["meta_error"] = "Invalid pack.mcmeta: expected JSON object"
                        return result
                    pack_info = meta.get("pack")
                    if pack_info is None:
                        pack_info = {}
                    if not isinstance(pack_info, dict):
                        result["meta_error"] = "Invalid pack.mcmeta: 'pack' must be a JSON object"
                        return result
                    result["pack_formats"] = extract_pack_format_label(pack_info)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as err:
                    result["meta_error"] = f"Invalid pack.mcmeta: {err}"
        return result

    if cfg.key == "mods":
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                names = set(zf.namelist())
                detected_loaders: list[str] = []
                if "fabric.mod.json" in names:
                    detected_loaders.append("fabric")
                if "quilt.mod.json" in names:
                    detected_loaders.append("quilt")
                if "META-INF/neoforge.mods.toml" in names:
                    detected_loaders.append("neoforge")
                if "META-INF/mods.toml" in names:
                    detected_loaders.append("forge")
                result["mod_loaders"] = detected_loaders

                if "fabric.mod.json" in names:
                    meta = _parse_lenient_json(zf.read("fabric.mod.json").decode("utf-8-sig", errors="replace"))
                    if not isinstance(meta, dict):
                        result["meta_error"] = "Invalid fabric.mod.json: expected JSON object"
                        return result
                    mod_id = str(meta.get("id") or stem)
                    name = str(meta.get("name") or mod_id)
                    version = str(meta.get("version") or "unknown")
                    raw_provides = meta.get("provides")
                    provides = (
                        [str(p) for p in raw_provides if p is not None]
                        if isinstance(raw_provides, list)
                        else []
                    )
                    result.update(
                        name=name,
                        item_id=mod_id,
                        version=version,
                        provides=provides,
                        mod_entries=[{"id": mod_id, "name": name, "version": version}],
                    )
                    return result

                if "quilt.mod.json" in names:
                    meta = _parse_lenient_json(zf.read("quilt.mod.json").decode("utf-8-sig", errors="replace"))
                    if not isinstance(meta, dict):
                        result["meta_error"] = "Invalid quilt.mod.json: expected JSON object"
                        return result
                    ql = meta.get("quilt_loader")
                    if ql is None:
                        ql = {}
                    if not isinstance(ql, dict):
                        result["meta_error"] = "Invalid quilt.mod.json: 'quilt_loader' must be a JSON object"
                        return result
                    ql_meta = ql.get("metadata")
                    if not isinstance(ql_meta, dict):
                        ql_meta = {}
                    mod_id = str(ql.get("id") or stem)
                    name = str(ql_meta.get("name") or mod_id)
                    version = str(ql.get("version") or "unknown")
                    raw_provides = ql.get("provides")
                    provides = [
                        str(p["id"] if isinstance(p, dict) and p.get("id") is not None else p)
                        for p in raw_provides
                        if p is not None
                    ] if isinstance(raw_provides, list) else []
                    result.update(
                        name=name,
                        item_id=mod_id,
                        version=version,
                        provides=provides,
                        mod_entries=[{"id": mod_id, "name": name, "version": version}],
                    )
                    return result

                toml_path = (
                    "META-INF/neoforge.mods.toml"
                    if "META-INF/neoforge.mods.toml" in names
                    else ("META-INF/mods.toml" if "META-INF/mods.toml" in names else None)
                )
                if toml_path:
                    manifest_ver = None
                    if "META-INF/MANIFEST.MF" in names:
                        try:
                            mf_text = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
                            manifest_ver = _parse_manifest_version(mf_text)
                        except Exception:
                            manifest_ver = None

                    toml_text = zf.read(toml_path).decode("utf-8-sig", errors="replace")
                    parsed_mods = parse_mods_toml(toml_text)
                    entries: list[dict[str, str]] = []
                    provides: list[str] = []
                    for m in parsed_mods:
                        m_id = str(m.get("modId") or "").strip()
                        if not m_id:
                            continue
                        m_name = str(m.get("displayName") or m_id).strip()
                        m_ver = str(m.get("version") or "unknown").strip()
                        if m_ver == "${file.jarVersion}":
                            m_ver = manifest_ver or "unknown"
                        entries.append({"id": m_id, "name": m_name, "version": m_ver})
                        provides.append(m_id)

                    if entries:
                        primary = entries[0]
                        display_name = (
                            f"{primary['name']} (+{len(entries) - 1} more)"
                            if len(entries) > 1
                            else primary["name"]
                        )
                        result.update(
                            name=display_name,
                            item_id=primary["id"],
                            version=primary["version"],
                            provides=provides,
                            mod_entries=entries,
                        )
                        return result
        except (zipfile.BadZipFile, OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
            result["meta_error"] = f"Corrupt or unreadable metadata: {err}"
        return result

    if cfg.key in ("resourcepacks", "datapacks"):
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                if "pack.mcmeta" in zf.namelist():
                    meta = _parse_lenient_json(zf.read("pack.mcmeta").decode("utf-8-sig", errors="replace"))
                    if not isinstance(meta, dict):
                        result["meta_error"] = "Invalid pack.mcmeta: expected JSON object"
                        return result
                    pack_info = meta.get("pack")
                    if pack_info is None:
                        pack_info = {}
                    if not isinstance(pack_info, dict):
                        result["meta_error"] = "Invalid pack.mcmeta: 'pack' must be a JSON object"
                        return result
                    result["pack_formats"] = extract_pack_format_label(pack_info)
        except (zipfile.BadZipFile, OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as err:
            result["meta_error"] = f"Corrupt or invalid pack archive: {err}"
        return result

    # Shader packs: verify ZIP header is readable.
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            _ = zf.namelist()
    except (zipfile.BadZipFile, OSError) as err:
        result["meta_error"] = f"Corrupt or invalid shader archive: {err}"
    return result


def _is_matching_local_entry(path: Path, cfg: config.ContentConfig) -> bool:
    """Return True if a filesystem entry (active or `.disabled`) belongs to `cfg`'s category."""
    eff_name = _strip_disabled_suffix(path.name)
    if path.is_file():
        return Path(eff_name).suffix.lower() in cfg.extensions
    if cfg.allow_directories and path.is_dir():
        if cfg.key in ("resourcepacks", "datapacks"):
            return (path / "pack.mcmeta").is_file()
        if cfg.key == "shaderpacks":
            return (path / "shaders").is_dir()
    return False


def list_matching_files(cfg: config.ContentConfig) -> list[Path]:
    """Return sorted file (and supported pack directory) paths inside `cfg.directory`."""
    if not cfg.directory.exists() or not cfg.directory.is_dir():
        return []
    try:
        return sorted(
            (p for p in cfg.directory.iterdir() if _is_matching_local_entry(p, cfg)),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return []


def _file_signature(path: Path) -> tuple[bool, int, int, str] | None:
    """
    Return a lightweight fingerprint for change detection.
    For files: `(False, size, mtime_ns, "")`.
    For unpacked pack directories: walks subdirectories and hashes relative paths,
    file sizes, and mtime_ns so nested edits, additions, deletions, and renames are detected.
    """
    try:
        st = path.stat()
        if not path.is_dir():
            return (False, st.st_size, st.st_mtime_ns, "")

        hasher = hashlib.blake2b(digest_size=16)
        total_size = 0
        max_mtime_ns = st.st_mtime_ns
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, path)
            hasher.update(f"D:{rel_dir}\0".encode("utf-8", errors="surrogateescape"))
            for fname in filenames:
                fpath = os.path.join(dirpath, fname)
                rel_file = fname if rel_dir == "." else os.path.join(rel_dir, fname)
                try:
                    fst = os.stat(fpath, follow_symlinks=False)
                    total_size += fst.st_size
                    if fst.st_mtime_ns > max_mtime_ns:
                        max_mtime_ns = fst.st_mtime_ns
                    hasher.update(
                        f"F:{rel_file}:{fst.st_size}:{fst.st_mtime_ns}\0".encode(
                            "utf-8", errors="surrogateescape"
                        )
                    )
                except OSError:
                    hasher.update(f"E:{rel_file}\0".encode("utf-8", errors="surrogateescape"))
        return (True, total_size, max_mtime_ns, hasher.hexdigest())
    except OSError:
        return None


def build_item_entry(
    file_path: Path,
    cfg: config.ContentConfig,
    compute_hashes: bool = False,
    compute_cf_fingerprint: bool | None = None,
) -> dict[str, Any]:
    """Create the standardized dict representing one installed file or pack directory."""
    is_dir = file_path.is_dir()
    is_disabled = _is_disabled_path(file_path)
    meta = read_item_metadata(file_path, cfg)
    sha512: str | None = None
    cf_fp: int | None = None
    scan_error: str | None = None
    sig = _file_signature(file_path)

    want_cf = bool(config.CURSEFORGE_API_KEY) if compute_cf_fingerprint is None else compute_cf_fingerprint
    if compute_hashes and not is_dir and not is_disabled:
        try:
            sha512, cf_fp = http_api.hash_local_file(
                file_path, compute_sha512=True, compute_cf_fingerprint=want_cf
            )
        except OSError as err:
            scan_error = f"Could not read/hash file: {err}"

    return {
        "path": file_path,
        "filename": file_path.name,
        "is_dir": is_dir,
        "disabled": is_disabled,
        "name": meta["name"],
        "item_id": meta["item_id"],
        "provides": meta["provides"],
        "mod_entries": meta["mod_entries"],
        "mod_loaders": meta.get("mod_loaders", []),
        "pack_formats": meta["pack_formats"],
        "installed_version": meta["version"],
        "meta_error": meta["meta_error"],
        "scan_error": scan_error,
        "file_sig": sig,
        "sha512": sha512,
        "cf_fingerprint": cf_fp,
        "modrinth": None,
        "curseforge": None,
        "updated_via": None,
    }


def count_local_files(cfg: config.ContentConfig) -> int:
    """Count matching local files/packs in a category folder without opening archives."""
    return len(list_matching_files(cfg))


def scan_local_items(
    cfg: config.ContentConfig,
    compute_hashes: bool = False,
    compute_cf_fingerprint: bool | None = None,
) -> list[dict[str, Any]]:
    """Scan all matching files/packs in a category folder concurrently."""
    files = list_matching_files(cfg)
    if not files:
        return []

    workers = min(config.SCAN_WORKERS, len(files))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(
            pool.map(
                lambda p: build_item_entry(p, cfg, compute_hashes, compute_cf_fingerprint),
                files,
            )
        )


def sync_category_items(cfg: config.ContentConfig, cat_state: dict[str, Any]) -> bool:
    """
    Detect external additions, removals, or modifications on disk since the last scan.
    Preserves platform check results for unchanged items. Returns True if anything changed.
    """
    if not cat_state["loaded"]:
        cat_state["items"] = scan_local_items(cfg, compute_hashes=False)
        cat_state["loaded"] = True
        return True

    disk_paths = list_matching_files(cfg)
    disk_map: dict[str, tuple[Path, tuple[bool, int, int, str] | None]] = {}
    for p in disk_paths:
        key = os.path.normcase(str(p.resolve()))
        disk_map[key] = (p, _file_signature(p))

    existing_items: list[dict[str, Any]] = cat_state["items"]
    new_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    changed = False

    for item in existing_items:
        p: Path = item["path"]
        key = os.path.normcase(str(p.resolve()))
        if key not in disk_map:
            changed = True
            continue
        seen_keys.add(key)
        _, disk_sig = disk_map[key]
        if disk_sig != item.get("file_sig"):
            new_items.append(build_item_entry(p, cfg, compute_hashes=False))
            changed = True
        else:
            new_items.append(item)

    for key, (p, _) in disk_map.items():
        if key not in seen_keys:
            new_items.append(build_item_entry(p, cfg, compute_hashes=False))
            changed = True

    if changed:
        new_items.sort(key=lambda m: m["name"].lower())
        cat_state["items"] = new_items
        cat_state["checked"] = False
        cat_state["mr_checked"] = False
        cat_state["cf_checked"] = False
    return changed


def _stem_has_version_suffix(stem_lower: str, target_lower: str) -> bool:
    """Match pack filenames like `Faithful-32x-1.21.zip` or `Sodium_v0.6.jar` conservatively."""
    if not target_lower or len(target_lower) < 3:
        return False
    if stem_lower == target_lower:
        return True
    if not stem_lower.startswith(target_lower):
        return False
    rest = stem_lower[len(target_lower) :]
    return bool(re.match(r"^[-_ +(\[]v?\d", rest))


def find_installed_item(
    items: list[dict[str, Any]],
    platform: str,
    project_id: str | int | None = None,
    slug: str | None = None,
    title: str | None = None,
    allow_fuzzy_pack_stem: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """
    Detect whether a Modrinth/CurseForge project is already installed locally.
    Returns `(item_or_None, match_kind)` where `match_kind` is one of:
      `"project_id"`, `"id"`, `"title"`, `"probable_stem"`, or `""`.
    """
    if project_id is not None:
        id_key = "project_id" if platform == "modrinth" else "mod_id"
        for item in items:
            info = item.get(platform)
            if info and info.get(id_key) == project_id:
                return item, "project_id"

    slug_norm = ui.normalize_id(slug or "")
    title_low = (title or "").strip().lower()

    # Exact canonical ID/provides match (keeps `abc-def` != `abcdef`).
    if slug_norm:
        for item in items:
            if ui.normalize_id(item["item_id"]) == slug_norm:
                return item, "id"
            if any(ui.normalize_id(p) == slug_norm for p in item.get("provides", [])):
                return item, "id"
            if any(ui.normalize_id(m.get("id", "")) == slug_norm for m in item.get("mod_entries", [])):
                return item, "id"

    # Exact case-insensitive display name match (never stripping punctuation).
    if title_low:
        for item in items:
            if item["name"].strip().lower() == title_low:
                return item, "title"
            if any(
                m.get("name", "").strip().lower() == title_low for m in item.get("mod_entries", [])
            ):
                return item, "title"

    if allow_fuzzy_pack_stem:
        targets = [t for t in (slug_norm, ui.normalize_id(title or "")) if t]
        for item in items:
            stem_norm = ui.normalize_id(Path(item["filename"]).stem)
            for tgt in targets:
                if _stem_has_version_suffix(stem_norm, tgt):
                    return item, "probable_stem"

    return None, ""
