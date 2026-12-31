"""MCM core module: instances."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import cli
from . import config
from . import ui

def _default_instance_config() -> dict[str, Any]:
    return {
        "schema": 1,
        "mc_version": None,
        "modrinth_loader": None,
        "curseforge_loader_id": None,
        "release_channel": "release",
        "datapacks_dir": None,
        "prompt_on_launch": True,
        "curseforge_key_source": "env" if os.environ.get("CURSEFORGE_API_KEY") else "none",
        "pinned_versions": {},
        "ignored_items": [],
    }


def load_instance_config(minecraft_dir: Path) -> dict[str, Any]:
    """Load `<minecraft_dir>/mcm_config.json` safely, falling back to defaults."""
    cfg_data = _default_instance_config()
    cfg_path = minecraft_dir / config.MCM_CONFIG_FILENAME
    if not cfg_path.is_file():
        return cfg_data
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in (
                "mc_version",
                "modrinth_loader",
                "curseforge_loader_id",
                "release_channel",
                "datapacks_dir",
                "curseforge_key_source",
            ):
                if key in raw:
                    cfg_data[key] = raw[key]
            if isinstance(raw.get("prompt_on_launch"), bool):
                cfg_data["prompt_on_launch"] = raw["prompt_on_launch"]
            if isinstance(raw.get("pinned_versions"), dict):
                cfg_data["pinned_versions"] = {
                    str(k): str(v) for k, v in raw["pinned_versions"].items() if v is not None
                }
            if isinstance(raw.get("ignored_items"), list):
                cfg_data["ignored_items"] = [
                    str(x) for x in raw["ignored_items"] if isinstance(x, str) and x.strip()
                ]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return cfg_data


def save_instance_config(minecraft_dir: Path, cfg_data: dict[str, Any]) -> None:
    """Persist `<minecraft_dir>/mcm_config.json` atomically without storing API keys."""
    minecraft_dir.mkdir(parents=True, exist_ok=True)
    safe_data = dict(_default_instance_config())
    for key in (
        "mc_version",
        "modrinth_loader",
        "curseforge_loader_id",
        "release_channel",
        "datapacks_dir",
        "prompt_on_launch",
    ):
        if key in cfg_data:
            safe_data[key] = cfg_data[key]
    safe_data["pinned_versions"] = dict(cfg_data.get("pinned_versions") or {})
    safe_data["ignored_items"] = list(cfg_data.get("ignored_items") or [])
    safe_data["curseforge_key_source"] = "env" if os.environ.get("CURSEFORGE_API_KEY") else "none"
    cfg_path = minecraft_dir / config.MCM_CONFIG_FILENAME
    fd, tmp_raw = tempfile.mkstemp(prefix=".mcm_cfg_", suffix=".tmp", dir=str(minecraft_dir))
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(safe_data, fh, indent=2)
        os.replace(str(tmp_path), str(cfg_path))
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _item_ignore_keys(item: dict[str, Any]) -> set[str]:
    keys = {
        str(item.get("filename", "")).lower(),
        str(item.get("item_id", "")).lower(),
        ui.normalize_id(str(item.get("item_id", ""))),
    }
    mr = item.get("modrinth")
    if isinstance(mr, dict) and mr.get("project_id"):
        keys.add(f"modrinth:{mr['project_id']}".lower())
    cf = item.get("curseforge")
    if isinstance(cf, dict) and cf.get("mod_id"):
        keys.add(f"curseforge:{cf['mod_id']}".lower())
    keys.discard("")
    return keys


def is_item_ignored(item: dict[str, Any], cfg_data: dict[str, Any] | None) -> bool:
    """Return True if the user marked this local item ignored in `mcm_config.json`."""
    if not cfg_data:
        return False
    ignored = {str(x).lower() for x in (cfg_data.get("ignored_items") or [])}
    if not ignored:
        return False
    return bool(_item_ignore_keys(item) & ignored)


def get_item_pin(item: dict[str, Any], platform: str, cfg_data: dict[str, Any] | None) -> str | None:
    """Return a user-pinned version/file ID for `item` on `platform`, if any."""
    if not cfg_data:
        return None
    pins = cfg_data.get("pinned_versions") or {}
    if not isinstance(pins, dict):
        return None
    plat_info = item.get(platform)
    if isinstance(plat_info, dict):
        id_key = "project_id" if platform == "modrinth" else "mod_id"
        pid = plat_info.get(id_key)
        if pid is not None and f"{platform}:{pid}" in pins:
            return str(pins[f"{platform}:{pid}"])
    fname_key = f"file:{str(item.get('filename', '')).lower()}"
    if fname_key in pins:
        return str(pins[fname_key])
    id_entry = f"id:{str(item.get('item_id', '')).lower()}"
    if id_entry in pins:
        return str(pins[id_entry])
    return None


def _default_registry_path() -> Path:
    return Path.home() / ".mcm" / "instances.json"


def _default_instances_root() -> Path:
    return Path.home() / ".mcm" / "instances"


def _slugify_instance_name(name: str, fallback: str = "instance") -> str:
    """Convert a display instance name into a safe cross-platform folder name."""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip().lower()).strip("-._")
    cleaned = config._WINDOWS_BAD_CHARS_RE.sub("", cleaned)[:64].strip("-._")
    if not cleaned or cleaned in (".", "..") or cleaned in config._WINDOWS_RESERVED_NAMES:
        return fallback
    return cleaned


def is_protected_instance_path(path: Path) -> bool:
    """Return True for critical system/user directories that must never be deleted."""
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return True
    # Drive root / filesystem root (e.g., '/' or 'C:\\').
    if resolved == resolved.parent or len(resolved.parts) <= 1:
        return True
    protected: list[Path] = [Path.home(), Path.cwd()]
    for env_key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"):
        val = os.environ.get(env_key)
        if val:
            protected.append(Path(val))
    for p in protected:
        try:
            if ui.same_path(resolved, p.expanduser().resolve()):
                return True
        except OSError:
            continue
    return False


def list_missing_saved_instances(registry_path: Path | None = None) -> list[dict[str, str]]:
    """Return saved instance entries whose folders no longer exist on disk."""
    missing: list[dict[str, str]] = []
    for saved in load_saved_instances(registry_path):
        p = Path(saved["path"])
        if not p.exists() or not p.is_dir():
            missing.append(saved)
    return missing


def _find_saved_instance_name(mc_dir: Path, registry_path: Path | None = None) -> str | None:
    """Return the registered display name for `mc_dir`, if present."""
    for saved in load_saved_instances(registry_path):
        if ui.same_path(Path(saved["path"]), mc_dir):
            return saved["name"]
    return None


def _ensure_instance_subdirs(mc_dir: Path) -> list[Path]:
    """Create standard Minecraft content folders and return directories newly created."""
    created: list[Path] = []
    if not mc_dir.exists():
        mc_dir.mkdir(parents=True, exist_ok=True)
        created.append(mc_dir)
    for sub in ("mods", "resourcepacks", "datapacks", "shaderpacks", "saves"):
        sub_path = mc_dir / sub
        if not sub_path.exists():
            sub_path.mkdir(parents=True, exist_ok=True)
            created.append(sub_path)
    return created


def _rollback_created_dirs(created: list[Path]) -> None:
    """Remove directories created during a failed create/clone transaction."""
    for d in reversed(created):
        try:
            if d.is_dir():
                shutil.rmtree(d)
        except OSError:
            pass


def add_saved_instance(
    name: str,
    mc_path: Path,
    *,
    source: str = "Saved",
    registry_path: Path | None = None,
) -> tuple[bool, str, dict[str, str] | None]:
    """Register an existing instance directory in `~/.mcm/instances.json`, rejecting duplicates."""
    clean_name = name.strip()
    target = mc_path.expanduser()
    if not clean_name:
        return False, "Instance name cannot be empty.", None
    if not target.is_dir():
        return False, f"Folder not found: {target}", None

    saved = load_saved_instances(registry_path)
    for existing in saved:
        if ui.same_path(Path(existing["path"]), target):
            return False, f"This path is already registered as '{existing['name']}'.", None
        if existing["name"].lower() == clean_name.lower():
            return False, f"An instance named '{existing['name']}' already exists.", None

    entry = {"name": clean_name, "path": str(target.resolve()), "source": source}
    saved.append(entry)
    try:
        save_saved_instances(saved, registry_path)
    except OSError as err:
        return False, f"Could not save instance registry: {err}", None
    return True, f"Added instance '{clean_name}'.", entry


def create_instance(
    name: str,
    *,
    mc_version: str | None = None,
    loader: str | None = None,
    release_channel: str = "release",
    target_dir: Path | None = None,
    instances_root: Path | None = None,
    registry_path: Path | None = None,
) -> tuple[bool, str, dict[str, str] | None]:
    """Create a new MCM-managed Minecraft instance directory, config, and registry entry."""
    clean_name = name.strip()
    if not clean_name:
        return False, "Instance name cannot be empty.", None

    clean_ver = (mc_version or "").strip() or None
    if clean_ver is not None and not is_plausible_mc_version(clean_ver):
        return False, f"Invalid Minecraft version: '{clean_ver}' (expected e.g. 1.21.4).", None

    clean_loader = (loader or "").strip().lower() or None
    cf_loader_id: int | None = None
    if clean_loader is not None:
        if clean_loader not in config.LOADER_TO_CF_ID:
            valid = ", ".join(config.LOADER_TO_CF_ID)
            return False, f"Invalid mod loader: '{clean_loader}' (expected: {valid}).", None
        cf_loader_id = config.LOADER_TO_CF_ID[clean_loader]

    clean_channel = (release_channel or "release").strip().lower()
    if clean_channel not in config.CHANNEL_ALLOWED_TYPES:
        valid_ch = ", ".join(config.CHANNEL_ALLOWED_TYPES)
        return False, f"Invalid release channel: '{clean_channel}' (expected: {valid_ch}).", None

    saved = load_saved_instances(registry_path)
    for existing in saved:
        if existing["name"].lower() == clean_name.lower():
            return False, f"An instance named '{existing['name']}' already exists.", None

    if target_dir is not None:
        dest = target_dir.expanduser()
    else:
        root = instances_root if instances_root is not None else _default_instances_root()
        dest = root / _slugify_instance_name(clean_name)

    if dest.exists():
        if not dest.is_dir():
            return False, f"Target path exists and is not a folder: {dest}", None
        try:
            if any(dest.iterdir()):
                return False, f"Target folder is not empty: {dest}", None
        except OSError as err:
            return False, f"Cannot inspect target folder '{dest}': {err}", None

    for existing in saved:
        if ui.same_path(Path(existing["path"]), dest):
            return False, f"Target path is already registered as '{existing['name']}'.", None

    created_dirs: list[Path] = []
    cfg_created = False
    try:
        created_dirs = _ensure_instance_subdirs(dest)
        cfg_data = _default_instance_config()
        cfg_data["mc_version"] = clean_ver
        cfg_data["modrinth_loader"] = clean_loader
        cfg_data["curseforge_loader_id"] = cf_loader_id
        cfg_data["release_channel"] = clean_channel
        save_instance_config(dest, cfg_data)
        cfg_created = True

        entry = {"name": clean_name, "path": str(dest.resolve()), "source": "MCM"}
        saved.append(entry)
        save_saved_instances(saved, registry_path)
        return True, f"Created instance '{clean_name}' at {entry['path']}.", entry
    except OSError as err:
        if cfg_created:
            (dest / config.MCM_CONFIG_FILENAME).unlink(missing_ok=True)
        _rollback_created_dirs(created_dirs)
        return False, f"Failed to create instance '{clean_name}': {err}", None


def rename_instance(
    target_path: Path,
    new_name: str,
    *,
    registry_path: Path | None = None,
    rename_folder: bool = False,
) -> tuple[bool, str, dict[str, str] | None]:
    """Rename an instance's profile name (and optionally its folder on disk for MCM/custom folders)."""
    clean_new = new_name.strip()
    if not clean_new:
        return False, "New instance name cannot be empty.", None

    saved = load_saved_instances(registry_path)
    match_idx: int | None = None
    for idx, existing in enumerate(saved):
        if ui.same_path(Path(existing["path"]), target_path):
            match_idx = idx
            break

    # Reject duplicate display name among other saved entries.
    for idx, existing in enumerate(saved):
        if idx != match_idx and existing["name"].lower() == clean_new.lower():
            return False, f"Another instance is already named '{existing['name']}'.", None

    cur_dir = target_path.expanduser()
    if match_idx is not None:
        cur_dir = Path(saved[match_idx]["path"])
        source = saved[match_idx]["source"]
    else:
        source = "Saved"

    new_dir = cur_dir
    if rename_folder:
        if not cur_dir.is_dir():
            return False, f"Cannot rename folder: '{cur_dir}' does not exist.", None
        if is_protected_instance_path(cur_dir):
            return False, f"Refusing to rename protected folder: {cur_dir}", None
        if source not in ("MCM", "Saved"):
            return False, f"Folder rename is only allowed for MCM/Saved instances (not {source}).", None
        slug = _slugify_instance_name(clean_new)
        candidate = cur_dir.parent / slug
        if not ui.same_path(cur_dir, candidate):
            if candidate.exists():
                return False, f"Cannot rename folder: '{candidate}' already exists.", None
            try:
                cur_dir.rename(candidate)
                new_dir = candidate
            except OSError as err:
                return False, f"Folder rename failed: {err}", None
    elif not cur_dir.is_dir() and match_idx is None:
        return False, f"Instance not found: {cur_dir}", None

    final_path_str = str(new_dir.resolve()) if new_dir.exists() else str(new_dir)
    entry = {"name": clean_new, "path": final_path_str, "source": source}
    if match_idx is not None:
        saved[match_idx] = entry
    else:
        saved.append(entry)

    try:
        save_saved_instances(saved, registry_path)
    except OSError as err:
        # Roll back disk rename if registry write fails.
        if rename_folder and not ui.same_path(new_dir, cur_dir) and new_dir.exists():
            try:
                new_dir.rename(cur_dir)
            except OSError:
                pass
        return False, f"Could not save instance registry: {err}", None

    folder_note = f" (folder -> {new_dir.name})" if not ui.same_path(new_dir, cur_dir) else ""
    return True, f"Renamed instance to '{clean_new}'{folder_note}.", entry


def clone_instance(
    src_path: Path,
    new_name: str,
    *,
    target_dir: Path | None = None,
    instances_root: Path | None = None,
    registry_path: Path | None = None,
    include_saves: bool = False,
    include_backups: bool = False,
) -> tuple[bool, str, dict[str, str] | None]:
    """Clone an existing Minecraft instance's content and MCM config into a new MCM instance."""
    src = src_path.expanduser()
    clean_name = new_name.strip()
    if not src.is_dir():
        return False, f"Source instance folder not found: {src}", None
    if not clean_name:
        return False, "New instance name cannot be empty.", None

    saved = load_saved_instances(registry_path)
    for existing in saved:
        if existing["name"].lower() == clean_name.lower():
            return False, f"An instance named '{existing['name']}' already exists.", None

    if target_dir is not None:
        dest = target_dir.expanduser()
    else:
        root = instances_root if instances_root is not None else _default_instances_root()
        dest = root / _slugify_instance_name(clean_name)

    try:
        dest_res = dest.resolve()
        src_res = src.resolve()
        if ui.same_path(src_res, dest_res):
            return False, "Destination cannot be the same as source instance.", None
        try:
            dest_res.relative_to(src_res)
            return False, "Destination cannot be inside the source instance folder.", None
        except ValueError:
            pass
    except OSError as err:
        return False, f"Invalid path: {err}", None

    if dest.exists():
        if not dest.is_dir():
            return False, f"Target path exists and is not a folder: {dest}", None
        try:
            if any(dest.iterdir()):
                return False, f"Target folder is not empty: {dest}", None
        except OSError as err:
            return False, f"Cannot inspect target folder '{dest}': {err}", None

    created_root = False
    try:
        if not dest.exists():
            dest.mkdir(parents=True, exist_ok=True)
            created_root = True

        def _ignore_temp(_dir: str, names: list[str]) -> set[str]:
            return {n for n in names if n.startswith(".mcm_") and n.endswith(".part")}

        copy_dirs = ["mods", "resourcepacks", "datapacks", "shaderpacks"]
        if include_saves:
            copy_dirs.append("saves")
        if include_backups:
            copy_dirs.append(config.BACKUP_FOLDER_NAME)

        for sub in copy_dirs:
            sp = src / sub
            dp = dest / sub
            if sp.is_dir():
                shutil.copytree(str(sp), str(dp), ignore=_ignore_temp, dirs_exist_ok=True)
            elif sub != config.BACKUP_FOLDER_NAME:
                dp.mkdir(parents=True, exist_ok=True)
        if not include_saves:
            (dest / "saves").mkdir(parents=True, exist_ok=True)

        for fname in ("options.txt", config.MCM_CONFIG_FILENAME):
            sf = src / fname
            if sf.is_file():
                shutil.copy2(str(sf), str(dest / fname))

        entry = {"name": clean_name, "path": str(dest.resolve()), "source": "MCM"}
        saved.append(entry)
        save_saved_instances(saved, registry_path)
        return True, f"Cloned '{src.name}' -> '{clean_name}' at {entry['path']}.", entry
    except OSError as err:
        if created_root and dest.exists():
            try:
                shutil.rmtree(dest)
            except OSError:
                pass
        return False, f"Failed to clone instance: {err}", None


def delete_instance(
    target_path: Path,
    *,
    registry_path: Path | None = None,
    delete_files: bool = False,
) -> tuple[bool, str]:
    """
    Unregister an instance from `~/.mcm/instances.json`, and optionally delete its
    folder from disk (protected directories are always refused).
    """
    target = target_path.expanduser()
    if delete_files:
        if is_protected_instance_path(target):
            return False, f"Refusing to delete protected directory: {target}"
        if target.exists():
            if not target.is_dir():
                return False, f"Target is not a directory: {target}"
            try:
                shutil.rmtree(target)
            except OSError as err:
                return False, f"Failed to delete folder '{target}': {err}"

    saved = load_saved_instances(registry_path)
    new_saved = [x for x in saved if not ui.same_path(Path(x["path"]), target)]
    removed_reg = len(saved) - len(new_saved)
    if removed_reg > 0:
        try:
            save_saved_instances(new_saved, registry_path)
        except OSError as err:
            return False, f"Could not update instance registry: {err}"

    if delete_files:
        return True, f"Deleted instance folder '{target}'" + (" and removed bookmark." if removed_reg else ".")
    if removed_reg:
        return True, f"Removed bookmark for '{target.name}' (files kept on disk)."
    return False, f"No saved bookmark found for '{target}'."


def resolve_instance_target(
    token: str,
    registry_path: Path | None = None,
) -> dict[str, str] | None:
    """Find an instance (detected, saved, or missing saved) by exact/case-insensitive name or path."""
    clean = token.strip().strip('"').strip("'")
    if not clean:
        return None
    all_insts = discover_minecraft_instances(registry_path) + list_missing_saved_instances(registry_path)
    for inst in all_insts:
        if inst["name"].lower() == clean.lower():
            return inst
    cand_path = Path(clean).expanduser()
    for inst in all_insts:
        if ui.same_path(Path(inst["path"]), cand_path):
            return inst
    if cand_path.exists() and cand_path.is_dir():
        return {"name": cand_path.name, "path": str(cand_path.resolve()), "source": "Saved"}
    return None


def load_saved_instances(registry_path: Path | None = None) -> list[dict[str, str]]:
    """Load user-saved Minecraft instance profiles from `~/.mcm/instances.json`."""
    path = registry_path or _default_registry_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [
                {"name": str(x["name"]), "path": str(x["path"]), "source": str(x.get("source", "Saved"))}
                for x in raw
                if isinstance(x, dict) and x.get("name") and x.get("path")
            ]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return []


def save_saved_instances(instances: list[dict[str, str]], registry_path: Path | None = None) -> None:
    """Persist user-saved Minecraft instance profiles atomically."""
    path = registry_path or _default_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=".mcm_inst_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(instances, fh, indent=2)
        os.replace(str(tmp_path), str(path))
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def discover_minecraft_instances(registry_path: Path | None = None) -> list[dict[str, str]]:
    """Auto-detect Vanilla, Prism Launcher, MultiMC, Modrinth App, CurseForge, and saved instances."""
    found: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    def _add(name: str, mc_path: Path, source: str) -> None:
        if not mc_path.exists() or not mc_path.is_dir():
            return
        norm = os.path.normcase(str(mc_path.resolve()))
        if norm in seen_paths:
            return
        seen_paths.add(norm)
        found.append({"name": name, "path": str(mc_path), "source": source})

    for saved in load_saved_instances(registry_path):
        _add(saved["name"], Path(saved["path"]), saved["source"])

    # Vanilla locations
    vanilla_roots: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            vanilla_roots.append(Path(appdata) / ".minecraft")
        vanilla_roots.append(Path.home() / "AppData" / "Roaming" / ".minecraft")
    elif sys.platform == "darwin":
        vanilla_roots.append(Path.home() / "Library" / "Application Support" / "minecraft")
    else:
        vanilla_roots.extend(
            [Path.home() / ".minecraft", Path.home() / ".var" / "app" / "com.mojang.Minecraft" / ".minecraft"]
        )
    for vr in vanilla_roots:
        _add("Vanilla (.minecraft)", vr, "Vanilla")

    # Prism Launcher / MultiMC instances
    launcher_roots: list[tuple[str, Path]] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            launcher_roots.append(("Prism", Path(appdata) / "PrismLauncher" / "instances"))
            launcher_roots.append(("MultiMC", Path(appdata) / "MultiMC" / "instances"))
            launcher_roots.append(("Modrinth", Path(appdata) / "ModrinthApp" / "profiles"))
        launcher_roots.append(("CurseForge", Path.home() / "curseforge" / "minecraft" / "Instances"))
    elif sys.platform == "darwin":
        app_sup = Path.home() / "Library" / "Application Support"
        launcher_roots.extend(
            [
                ("Prism", app_sup / "PrismLauncher" / "instances"),
                ("MultiMC", app_sup / "MultiMC" / "instances"),
                ("Modrinth", app_sup / "ModrinthApp" / "profiles"),
                ("CurseForge", Path.home() / "Documents" / "curseforge" / "minecraft" / "Instances"),
            ]
        )
    else:
        launcher_roots.extend(
            [
                ("Prism", Path.home() / ".local" / "share" / "PrismLauncher" / "instances"),
                ("Prism", Path.home() / ".var" / "app" / "org.prismlauncher.PrismLauncher" / "data" / "PrismLauncher" / "instances"),
                ("MultiMC", Path.home() / ".local" / "share" / "multimc" / "instances"),
                ("Modrinth", Path.home() / ".local" / "share" / "ModrinthApp" / "profiles"),
                ("CurseForge", Path.home() / "curseforge" / "minecraft" / "Instances"),
            ]
        )

    for source, root in launcher_roots:
        if not root.exists() or not root.is_dir():
            continue
        try:
            subdirs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
        except OSError:
            continue
        for inst in subdirs:
            if source in ("Prism", "MultiMC"):
                for sub_name in ("minecraft", ".minecraft"):
                    cand = inst / sub_name
                    if cand.is_dir():
                        _add(inst.name, cand, source)
                        break
            else:
                if (inst / "mods").is_dir() or (inst / "resourcepacks").is_dir() or (inst / "options.txt").is_file():
                    _add(inst.name, inst, source)

    return found


def detect_minecraft_dir() -> Path:
    """
    Locate the local `.minecraft` directory automatically across Windows, macOS, and Linux.
    Prompts the user only if no standard installation directory is found.
    """
    if config.CUSTOM_MINECRAFT_DIR:
        return Path(config.CUSTOM_MINECRAFT_DIR).expanduser()

    candidates: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / ".minecraft")
        candidates.append(Path.home() / "AppData" / "Roaming" / ".minecraft")
        candidates.append(Path.home() / ".minecraft")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "minecraft")
        candidates.append(Path.home() / ".minecraft")
    else:
        candidates.append(Path.home() / ".minecraft")
        candidates.append(Path.home() / ".var" / "app" / "com.mojang.Minecraft" / ".minecraft")

    for path in candidates:
        if path.exists() and path.is_dir():
            return path

    default_path = candidates[0] if candidates else (Path.home() / ".minecraft")
    print(ui.c("\n  [!] Could not auto-detect your .minecraft folder.", config.Color.YELLOW, config.Color.BOLD))
    print(ui.c(f"      Default path: {default_path}", config.Color.GRAY))

    while True:
        try:
            raw = input(
                ui.c("  Paste your .minecraft folder path (or press Enter to use default): ", config.Color.BOLD)
            ).strip().strip('"').strip("'")
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)

        if not raw:
            return default_path

        chosen = Path(raw).expanduser()
        if chosen.exists() and chosen.is_dir():
            return chosen
        print(ui.c(f"  Folder not found: {chosen}. Try again or press Enter for default.", config.Color.YELLOW))


def discover_datapack_targets(minecraft_dir: Path) -> list[tuple[str, Path]]:
    """
    Discover available datapack directories:
      - Custom override (if set)
      - Modded global pack folders (`global_packs`, `all_datapacks`) before plain `datapacks`
      - Individual Minecraft worlds under `saves/<WorldName>/datapacks`
    """
    if config.CUSTOM_DATAPACKS_DIR:
        custom = Path(config.CUSTOM_DATAPACKS_DIR).expanduser()
        return [(f"Custom ({custom.name})", custom)]

    targets: list[tuple[str, Path]] = []

    # Check modded global folders BEFORE plain `datapacks` so a stray folder doesn't shadow them.
    for name, label in (
        ("global_packs", "Global packs (global_packs/)"),
        ("all_datapacks", "Global packs (all_datapacks/)"),
        ("datapacks", "Shared folder (datapacks/)"),
    ):
        cand = minecraft_dir / name
        if cand.exists() and cand.is_dir():
            targets.append((label, cand))

    saves_dir = minecraft_dir / "saves"
    if saves_dir.exists() and saves_dir.is_dir():
        try:
            world_dirs = sorted(
                (p for p in saves_dir.iterdir() if p.is_dir()),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            world_dirs = []
        for world in world_dirs:
            dp_dir = world / "datapacks"
            if (world / "level.dat").exists() or (dp_dir.exists() and dp_dir.is_dir()):
                targets.append((f"World: {world.name}", dp_dir))

    return targets


def resolve_datapacks_dir(minecraft_dir: Path) -> Path:
    """
    Resolve the initial datapacks directory.
    Prefers CUSTOM_DATAPACKS_DIR, then global modded folders, then a discovered world,
    and finally `<minecraft_dir>/datapacks`.
    """
    targets = discover_datapack_targets(minecraft_dir)
    if targets:
        return targets[0][1]
    return minecraft_dir / "datapacks"


def build_mods_config(
    minecraft_dir: Path,
    backup_root: Path,
    mc_version: str,
    modrinth_loader: str | None,
    cf_loader_id: int | None,
    release_channel: str,
) -> config.ContentConfig:
    """Construct the Mods category configuration."""
    effective_loader = modrinth_loader or "fabric"
    effective_cf = cf_loader_id if cf_loader_id is not None else config.LOADER_TO_CF_ID.get(effective_loader)
    return config.ContentConfig(
        key="mods",
        label="Mods",
        singular="Mod",
        directory=minecraft_dir / "mods",
        backup_root=backup_root,
        mc_version=mc_version,
        extensions=(".jar",),
        accent_color=config.Color.GREEN,
        modrinth_url_segment="mod",
        modrinth_search_facets=("project_type:mod", f"categories:{effective_loader}"),
        modrinth_loaders=(effective_loader,),
        curseforge_class_id=6,
        curseforge_loader_id=effective_cf,
        curseforge_loader_name=effective_loader,
        check_dependencies=True,
        allow_version_fallback=False,
        allow_directories=False,
        release_channel=release_channel,
    )


def build_content_types(
    minecraft_dir: Path,
    backup_root: Path,
    mc_version: str,
    modrinth_loader: str | None,
    cf_loader_id: int | None,
    release_channel: str,
    datapacks_dir: Path | None = None,
) -> list[config.ContentConfig]:
    """Construct the four isolated category definitions using resolved runtime settings."""
    dp_dir = datapacks_dir or resolve_datapacks_dir(minecraft_dir)

    return [
        build_mods_config(
            minecraft_dir, backup_root, mc_version, modrinth_loader, cf_loader_id, release_channel
        ),
        config.ContentConfig(
            key="resourcepacks",
            label="Resource Packs",
            singular="Resource Pack",
            directory=minecraft_dir / "resourcepacks",
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=config.Color.YELLOW,
            modrinth_url_segment="resourcepack",
            modrinth_search_facets=("project_type:resourcepack",),
            modrinth_loaders=("minecraft",),
            curseforge_class_id=12,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=True,
            allow_directories=True,
            release_channel=release_channel,
        ),
        config.ContentConfig(
            key="datapacks",
            label="Data Packs",
            singular="Data Pack",
            directory=dp_dir,
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=config.Color.CYAN,
            modrinth_url_segment="datapack",
            modrinth_search_facets=("categories:datapack",),
            modrinth_loaders=("datapack",),
            curseforge_class_id=6945,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=False,
            allow_directories=True,
            release_channel=release_channel,
        ),
        config.ContentConfig(
            key="shaderpacks",
            label="Shader Packs",
            singular="Shader Pack",
            directory=minecraft_dir / "shaderpacks",
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=config.Color.MAGENTA,
            modrinth_url_segment="shader",
            modrinth_search_facets=("project_type:shader",),
            modrinth_loaders=config.SHADER_MODRINTH_LOADERS,
            curseforge_class_id=6552,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=True,
            allow_directories=True,
            release_channel=release_channel,
        ),
    ]


def prompt_for_loader(allow_skip: bool = True) -> tuple[str | None, int | None]:
    """Prompt the user to choose a mod loader (optionally allowing skip for pack-only sessions)."""
    loader_options = [("1", "fabric", 4), ("2", "neoforge", 6), ("3", "forge", 1), ("4", "quilt", 5)]
    print("\n  Select your mod loader:")
    print(
        f"    {ui.c('[1]', config.Color.GREEN, config.Color.BOLD)} Fabric   "
        f"{ui.c('[2]', config.Color.YELLOW, config.Color.BOLD)} NeoForge   "
        f"{ui.c('[3]', config.Color.BLUE, config.Color.BOLD)} Forge   "
        f"{ui.c('[4]', config.Color.MAGENTA, config.Color.BOLD)} Quilt"
    )
    prompt = (
        "  Loader (1-4, or Enter to skip for packs/shaders only): "
        if allow_skip
        else "  Loader (1-4): "
    )
    while True:
        try:
            pick = input(ui.c(prompt, config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)
        if allow_skip and (not pick or pick in ("s", "skip")):
            return None, None
        matched = next((opt for opt in loader_options if pick in (opt[0], opt[1])), None)
        if matched:
            return matched[1], matched[2]
        msg = (
            "  Invalid choice. Enter 1-4, loader name, or press Enter to skip."
            if allow_skip
            else "  Invalid choice. Enter 1-4 (or loader name)."
        )
        print(ui.c(msg, config.Color.YELLOW))


def resolve_loader_config(
    raw_loader: str | None,
    raw_cf_id: int | None,
    allow_skip: bool = True,
) -> tuple[str | None, int | None, bool]:
    """
    Validate and synchronize MODRINTH_LOADER and CURSEFORGE_LOADER_ID.
    Rejects conflicting loader pairs instead of silently proceeding with mismatched loaders.
    Returns `(loader_name, cf_loader_id, was_prompted)`.
    """
    loader = (raw_loader or "").strip().lower() or None
    cf_loader_id = raw_cf_id

    if loader and loader not in config.LOADER_TO_CF_ID:
        print(
            ui.c(
                f"  [!] Unknown MODRINTH_LOADER '{loader}'. Expected: fabric, neoforge, forge, quilt.",
                config.Color.RED,
            )
        )
        loader = None
    if cf_loader_id is not None and cf_loader_id not in config.CF_ID_TO_LOADER:
        print(
            ui.c(
                f"  [!] Unknown CURSEFORGE_LOADER_ID '{cf_loader_id}'. Expected: 1, 4, 5, or 6.",
                config.Color.RED,
            )
        )
        cf_loader_id = None

    # Reject contradictory loader configurations instead of downloading mixed-loader jars.
    if loader and cf_loader_id is not None and config.LOADER_TO_CF_ID[loader] != cf_loader_id:
        cf_name = config.CF_ID_TO_LOADER[cf_loader_id]
        print(
            ui.c(
                f"  [!] Conflicting loader config: MODRINTH_LOADER='{loader}' "
                f"vs CURSEFORGE_LOADER_ID={cf_loader_id} ({cf_name}).",
                config.Color.RED,
                config.Color.BOLD,
            )
        )
        print(ui.c("      Please choose one consistent loader for this session.", config.Color.YELLOW))
        loader, cf_loader_id = prompt_for_loader(allow_skip=allow_skip)
        return loader, cf_loader_id, True

    if loader and cf_loader_id is None:
        cf_loader_id = config.LOADER_TO_CF_ID[loader]
    elif not loader and cf_loader_id is not None:
        loader = config.CF_ID_TO_LOADER[cf_loader_id]

    if loader is None and cf_loader_id is None:
        loader, cf_loader_id = prompt_for_loader(allow_skip=allow_skip)
        return loader, cf_loader_id, True

    return loader, cf_loader_id, False


def resolve_release_channel(raw_channel: str | None) -> str:
    """Validate RELEASE_CHANNEL and fall back safely to 'release' if invalid."""
    ch = (raw_channel or "release").strip().lower()
    if ch not in config.CHANNEL_ALLOWED_TYPES:
        print(
            ui.c(
                f"  [!] Unknown RELEASE_CHANNEL '{raw_channel}'. Using 'release'.",
                config.Color.YELLOW,
            )
        )
        return "release"
    return ch


def is_plausible_mc_version(version: str) -> bool:
    """Check whether a string resembles a Minecraft version (release, snapshot, pre, rc)."""
    return bool(config.MC_VERSION_RE.match((version or "").strip()))


def prompt_for_mc_version(current: str | None = None) -> str:
    """Prompt interactively for a target Minecraft version with plausibility validation."""
    hint = f" [{current}]" if current else " (e.g. 1.21.4, 26.3)"
    while True:
        try:
            candidate = input(
                ui.c(f"  Target Minecraft version{hint}: ", config.Color.BOLD)
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)
        if not candidate:
            if current:
                return current
            print(ui.c("  Please enter a Minecraft version string.", config.Color.YELLOW))
            continue
        if not is_plausible_mc_version(candidate):
            print(
                ui.c(
                    f"  [!] '{candidate}' doesn't look like a standard Minecraft version.",
                    config.Color.YELLOW,
                )
            )
            try:
                confirm = input(
                    ui.c(f"      Use '{candidate}' anyway? (y/n): ", config.Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                sys.exit(0)
            if confirm not in ("y", "yes"):
                continue
        return candidate


def prompt_for_release_channel(current: str = "release") -> str:
    """Prompt interactively for the preferred update release channel."""
    options = [("1", "release"), ("2", "beta"), ("3", "alpha"), ("4", "latest")]
    print(f"\n  Select release channel (current: {current}):")
    print(
        f"    {ui.c('[1]', config.Color.GREEN, config.Color.BOLD)} release (stable)   "
        f"{ui.c('[2]', config.Color.YELLOW, config.Color.BOLD)} beta   "
        f"{ui.c('[3]', config.Color.MAGENTA, config.Color.BOLD)} alpha   "
        f"{ui.c('[4]', config.Color.CYAN, config.Color.BOLD)} latest (any)"
    )
    while True:
        try:
            pick = input(ui.c(f"  Channel (1-4, Enter to keep {current}): ", config.Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)
        if not pick:
            return current
        matched = next((opt[1] for opt in options if pick in opt), None)
        if matched:
            return matched
        print(ui.c("  Invalid choice. Enter 1-4 or channel name.", config.Color.YELLOW))


def apply_settings_change(
    settings: config.AppSettings,
    states: dict[str, dict[str, Any]] | None = None,
    *,
    mc_version: str | None = None,
    modrinth_loader: str | None = None,
    curseforge_loader_id: int | None = None,
    update_loader: bool = False,
    release_channel: str | None = None,
    prompt_on_launch: bool | None = None,
) -> bool:
    """
    Apply runtime setting changes, rebuild `content_types`, persist `mcm_config.json`,
    and invalidate cached update checks when version/loader/channel changes.
    Returns True if settings were saved cleanly.
    """
    check_invalidated = False
    if mc_version is not None and mc_version != settings.mc_version:
        settings.mc_version = mc_version
        settings.config_data["mc_version"] = mc_version
        check_invalidated = True
    if update_loader and (
        modrinth_loader != settings.modrinth_loader
        or curseforge_loader_id != settings.curseforge_loader_id
    ):
        settings.modrinth_loader = modrinth_loader
        settings.curseforge_loader_id = curseforge_loader_id
        settings.config_data["modrinth_loader"] = modrinth_loader
        settings.config_data["curseforge_loader_id"] = curseforge_loader_id
        check_invalidated = True
    if release_channel is not None and release_channel != settings.release_channel:
        norm_ch = resolve_release_channel(release_channel)
        settings.release_channel = norm_ch
        settings.config_data["release_channel"] = norm_ch
        check_invalidated = True
    if prompt_on_launch is not None:
        settings.config_data["prompt_on_launch"] = bool(prompt_on_launch)

    dp_dir = next((ct.directory for ct in settings.content_types if ct.key == "datapacks"), None)
    settings.content_types = build_content_types(
        settings.minecraft_dir,
        settings.backup_root,
        settings.mc_version,
        settings.modrinth_loader,
        settings.curseforge_loader_id,
        settings.release_channel,
        dp_dir,
    )

    if check_invalidated and states:
        for st in states.values():
            st["checked"] = False
            st["mr_checked"] = False
            st["cf_checked"] = False
            st["mr_error"] = None
            st["cf_error"] = None

    try:
        save_instance_config(settings.minecraft_dir, settings.config_data)
        return True
    except OSError as err:
        print(ui.c(f"  [!] Could not save {config.MCM_CONFIG_FILENAME}: {err}", config.Color.YELLOW))
        return False


def confirm_or_customize_launch(settings: config.AppSettings) -> config.AppSettings:
    """
    Show a one-line launch summary for returning users so pressing Enter continues immediately
    while `[v]`, `[l]`, `[c]`, or `[i]` lets them switch version, loader, channel, or instance.
    """
    if settings.config_data.get("prompt_on_launch") is False:
        return settings

    sep = ui.g("•", "|")
    while True:
        loader_disp = (
            settings.modrinth_loader.capitalize() if settings.modrinth_loader else "Packs Only"
        )
        inst_disp = settings.instance_name or settings.minecraft_dir.name
        print(
            f"\n  {ui.c('Saved session:', config.Color.CYAN, config.Color.BOLD)} "
            f"{inst_disp} {sep} MC {settings.mc_version} {sep} {loader_disp} {sep} {settings.release_channel}"
        )
        try:
            pick = input(
                ui.c(
                    "  Enter = continue, [v] version  [l] loader  [c] channel  [i] instance  [q] quit: ",
                    config.Color.BOLD,
                )
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)

        if not pick:
            return settings
        if pick == "v":
            new_ver = prompt_for_mc_version(settings.mc_version)
            apply_settings_change(settings, mc_version=new_ver)
        elif pick == "l":
            new_ldr, new_cf = prompt_for_loader(allow_skip=True)
            apply_settings_change(
                settings, modrinth_loader=new_ldr, curseforge_loader_id=new_cf, update_loader=True
            )
        elif pick == "c":
            new_ch = prompt_for_release_channel(settings.release_channel)
            apply_settings_change(settings, release_channel=new_ch)
        elif pick == "i":
            switched = cli.switch_instance_menu(settings)
            if switched is not None:
                settings = switched
        elif pick in ("q", "quit"):
            print(ui.c("\nGoodbye! Happy gaming.\n", config.Color.CYAN, config.Color.BOLD))
            sys.exit(0)
        else:
            print(ui.c("  Enter to continue, or choose v, l, c, i, or q.", config.Color.YELLOW))


def resolve_startup_settings(
    minecraft_dir_override: Path | None = None,
    mc_version_override: str | None = None,
    loader_override: str | None = None,
    noninteractive: bool = False,
) -> config.AppSettings:
    """
    Resolve Minecraft directory, version, mod loader, and release channel at launch.
    Reads `<minecraft_dir>/mcm_config.json` automatically and prompts interactively only
    when settings are still missing (unless `noninteractive=True`).
    """
    minecraft_dir = minecraft_dir_override.expanduser() if minecraft_dir_override else detect_minecraft_dir()
    backup_root = minecraft_dir / config.BACKUP_FOLDER_NAME
    saved_cfg = load_instance_config(minecraft_dir)
    release_channel = resolve_release_channel(saved_cfg.get("release_channel") or config.RELEASE_CHANNEL)
    prompted = False

    # 1. Target Minecraft version (override > script config > mcm_config.json > prompt)
    mc_version = (
        (mc_version_override or "").strip()
        or (config.TARGET_MC_VERSION or "").strip()
        or str(saved_cfg.get("mc_version") or "").strip()
    )
    if not mc_version and not noninteractive:
        prompted = True
        print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        print(ui.c("  MINECRAFT CONTENT MANAGER — QUICK SETUP", config.Color.CYAN, config.Color.BOLD))
        print(ui.c(f"  Detected Minecraft folder: {minecraft_dir}", config.Color.GRAY))
        print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        mc_version = prompt_for_mc_version()
    elif not mc_version:
        mc_version = "1.21.4"

    # 2. Mod loader (override > script config > mcm_config.json > prompt)
    raw_loader = loader_override or config.MODRINTH_LOADER or saved_cfg.get("modrinth_loader")
    raw_cf_id = (
        config.LOADER_TO_CF_ID.get(loader_override.strip().lower())
        if loader_override
        else (config.CURSEFORGE_LOADER_ID if config.CURSEFORGE_LOADER_ID is not None else saved_cfg.get("curseforge_loader_id"))
    )
    if noninteractive:
        clean_l = (raw_loader or "").strip().lower() or None
        if clean_l is not None and clean_l not in config.LOADER_TO_CF_ID:
            valid = ", ".join(config.LOADER_TO_CF_ID)
            raise ValueError(f"Invalid mod loader '{clean_l}'. Expected one of: {valid}.")
        if clean_l is not None and isinstance(raw_cf_id, int) and raw_cf_id in config.CF_ID_TO_LOADER:
            if config.LOADER_TO_CF_ID[clean_l] != raw_cf_id:
                raise ValueError(
                    f"Conflicting loader config: MODRINTH_LOADER='{clean_l}' vs "
                    f"CURSEFORGE_LOADER_ID={raw_cf_id} ({config.CF_ID_TO_LOADER[raw_cf_id]})."
                )
        if clean_l and clean_l in config.LOADER_TO_CF_ID:
            loader, cf_loader_id, loader_prompted = clean_l, config.LOADER_TO_CF_ID[clean_l], False
        elif isinstance(raw_cf_id, int) and raw_cf_id in config.CF_ID_TO_LOADER:
            loader, cf_loader_id, loader_prompted = config.CF_ID_TO_LOADER[raw_cf_id], raw_cf_id, False
        else:
            loader, cf_loader_id, loader_prompted = None, None, False
    else:
        loader, cf_loader_id, loader_prompted = resolve_loader_config(
            raw_loader, raw_cf_id, allow_skip=True
        )
    if loader_prompted:
        prompted = True

    if prompted and not noninteractive:
        saved_cfg.update(
            mc_version=mc_version,
            modrinth_loader=loader,
            curseforge_loader_id=cf_loader_id,
            release_channel=release_channel,
        )
        try:
            save_instance_config(minecraft_dir, saved_cfg)
            print(
                ui.c(
                    f"\n  Saved settings to {minecraft_dir / config.MCM_CONFIG_FILENAME} for next time.",
                    config.Color.GREEN,
                )
            )
        except OSError:
            print(
                ui.c(
                    "\n  Tip: Set TARGET_MC_VERSION and MODRINTH_LOADER in CONFIGURATION to skip setup next time.",
                    config.Color.DIM,
                )
            )

    if not config.CURSEFORGE_API_KEY and not noninteractive:
        print(
            ui.c(
                "  Tip: CurseForge API key is empty (Modrinth still works!). "
                "Get a free key at https://console.curseforge.com/",
                config.Color.GRAY,
            )
        )

    datapack_targets = discover_datapack_targets(minecraft_dir)
    saved_dp = saved_cfg.get("datapacks_dir")
    dp_dir: Path
    if saved_dp and Path(str(saved_dp)).exists():
        dp_dir = Path(str(saved_dp))
    elif datapack_targets:
        dp_dir = datapack_targets[0][1]
    else:
        dp_dir = minecraft_dir / "datapacks"

    content_types = build_content_types(
        minecraft_dir, backup_root, mc_version, loader, cf_loader_id, release_channel, dp_dir
    )
    return config.AppSettings(
        minecraft_dir=minecraft_dir,
        backup_root=backup_root,
        mc_version=mc_version,
        modrinth_loader=loader,
        curseforge_loader_id=cf_loader_id,
        release_channel=release_channel,
        content_types=content_types,
        datapack_targets=datapack_targets,
        config_data=saved_cfg,
        instance_name=_find_saved_instance_name(minecraft_dir) or minecraft_dir.name,
        _was_prompted=prompted,
    )
