"""
Minecraft Content Manager (MCM) — Modrinth + CurseForge CLI
===========================================================
A zero-dependency Python 3.10+ command-line manager for Minecraft:
  - Mods (.jar)           — with automatic recursive dependency checking
  - Resource Packs (.zip) — with version fallback search
  - Data Packs (.zip)
  - Shader Packs (.zip)   — with version fallback search

Features:
  - Auto-detects your `.minecraft` folder on Windows, macOS, and Linux
  - Isolated per-category workspaces so pack and mod names never collide
  - Exact file matching via SHA-512 (Modrinth) and MurmurHash2 (CurseForge)
  - Parallel API lookups and multi-threaded, checksum-verified downloads
  - Automatic timestamped backups inside `MCM_BACKUPS` before updating or safe-deleting
  - Native ANSI color output on Windows, macOS, and Linux (standard library only)

Quick Start:
  1. Run: `python mcm.py`
  2. (Optional) Fill in the CONFIGURATION section below to skip the startup prompts.
  3. (Optional) Add a free CurseForge API key from https://console.curseforge.com/
     (Modrinth works automatically with no API key).
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# ==============================================================================
# CONFIGURATION
# ==============================================================================
# SIDENOTE (Target Minecraft Version):
#   Set this to your Minecraft version string (e.g., "1.21.4", "1.20.1", "26.3").
#   Leave as None to be prompted automatically when you launch the script.
TARGET_MC_VERSION: str | None = None

# SIDENOTE (Modrinth Mod Loader):
#   Set this to your mod loader: "fabric", "neoforge", "forge", or "quilt".
#   Leave as None to be prompted automatically when you launch the script.
MODRINTH_LOADER: str | None = None

# SIDENOTE (CurseForge Mod Loader ID):
#   Valid IDs: 1 = Forge, 4 = Fabric, 5 = Quilt, 6 = NeoForge.
#   Leave as None to auto-match MODRINTH_LOADER (or be prompted on launch).
CURSEFORGE_LOADER_ID: int | None = None

# SIDENOTE (CurseForge API Key):
#   Modrinth works out of the box with NO API key.
#   To also enable CurseForge checking, searching, and downloading, get a free API key at:
#   https://console.curseforge.com/
#   Paste your key inside the quotes below OR set the CURSEFORGE_API_KEY env variable.
#   (In PowerShell, use single quotes because keys contain '$': $env:CURSEFORGE_API_KEY='your_key')
CURSEFORGE_API_KEY: str = os.environ.get("CURSEFORGE_API_KEY", "").strip()

# SIDENOTE (Custom Folder Overrides — Optional):
#   Leave these as None to auto-detect your `.minecraft` directory and standard subfolders.
#   If you use a custom launcher instance or a specific world's datapacks folder
#   (e.g., ".../.minecraft/saves/MyWorld/datapacks"), paste that path as a raw string below.
CUSTOM_MINECRAFT_DIR: str | None = None
CUSTOM_DATAPACKS_DIR: str | None = None

# Backup folder created inside your `.minecraft` directory for replaced / safe-deleted files.
BACKUP_FOLDER_NAME = "MCM_BACKUPS"

# Concurrency limits (kept moderate to stay polite to public API rate limits).
SCAN_WORKERS = 4      # Parallel local disk & hashing threads
NET_WORKERS = 8       # Parallel API metadata/file-list threads
DOWNLOAD_WORKERS = 6  # Parallel file download threads

USER_AGENT = "MinecraftContentManager/1.0 (https://github.com)"
LOADER_TO_CF_ID: dict[str, int] = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_ID_TO_LOADER: dict[int, str] = {v: k for k, v in LOADER_TO_CF_ID.items()}
CF_RELEASE_TYPES: dict[int, str] = {1: "release", 2: "beta", 3: "alpha"}
CF_HASH_ALGOS: dict[int, str] = {1: "sha1", 2: "md5"}


# ==============================================================================
# TERMINAL COLORS & DISPLAY HELPERS
# ==============================================================================
class Color:
    """ANSI escape sequences for color-coded terminal output."""

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"

    GREEN = "\033[92m"    # Update available / Modrinth / Success
    YELLOW = "\033[93m"   # Compatible + update / Warnings / Manual download
    RED = "\033[91m"      # No update yet / Delete / Errors / Exit
    CYAN = "\033[96m"     # Already up to date / Headers / Local search
    BLUE = "\033[94m"     # Links / Download search
    MAGENTA = "\033[95m"  # Alpha badge / CurseForge accent
    GRAY = "\033[90m"     # Secondary metadata / Unknown files


@dataclass(frozen=True)
class ContentConfig:
    """Describes how a single Minecraft content category is scanned, searched, and updated."""

    key: str
    label: str
    singular: str
    directory: Path
    backup_root: Path
    mc_version: str
    extensions: tuple[str, ...]
    accent_color: str
    modrinth_url_segment: str
    modrinth_search_facets: tuple[str, ...]
    modrinth_loaders: tuple[str, ...]
    curseforge_class_id: int
    curseforge_loader_id: int | None
    curseforge_loader_name: str | None
    check_dependencies: bool
    allow_version_fallback: bool


@dataclass(frozen=True)
class AppSettings:
    """Resolved runtime settings for the current session."""

    minecraft_dir: Path
    backup_root: Path
    mc_version: str
    modrinth_loader: str
    curseforge_loader_id: int
    content_types: tuple[ContentConfig, ...]


def enable_windows_ansi() -> None:
    """Enable virtual terminal processing on Windows so ANSI colors render cleanly."""
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def c(text: str, *styles: str) -> str:
    """Wrap text in one or more ANSI style codes."""
    return "".join(styles) + str(text) + Color.RESET


def format_release_badge(release_type: str) -> str:
    """Return a color-coded [RELEASE] / [BETA] / [ALPHA] badge."""
    rt = release_type.lower()
    if rt == "release":
        return c("[RELEASE]", Color.GREEN, Color.BOLD)
    if rt == "beta":
        return c("[BETA]", Color.YELLOW, Color.BOLD)
    if rt == "alpha":
        return c("[ALPHA]", Color.MAGENTA, Color.BOLD)
    return c(f"[{rt.upper()}]", Color.GRAY)


def format_downloads(count: int) -> str:
    """Format large download counts compactly (e.g., 1.4M, 82.5K)."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def truncate(text: str, max_len: int = 80) -> str:
    """Collapse whitespace and trim long descriptions to fit one terminal line."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def normalize_id(value: str) -> str:
    """Strip punctuation and case so mod IDs and slugs can be matched loosely."""
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


def print_section_header(title: str, count: int, color: str, subtitle: str = "") -> None:
    """Print a styled horizontal rule section header."""
    bar = "─" * 68
    print(f"\n{c(bar, color)}")
    line = f" {title} ({count})"
    if subtitle:
        line += f"  {c('• ' + subtitle, Color.DIM)}"
    print(c(line, color, Color.BOLD))
    print(c(bar, color))


# ==============================================================================
# AUTO-DETECTION & STARTUP SETUP
# ==============================================================================
def detect_minecraft_dir() -> Path:
    """
    Locate the local `.minecraft` directory automatically across Windows, macOS, and Linux.
    Prompts the user only if no standard installation directory is found.
    """
    if CUSTOM_MINECRAFT_DIR:
        return Path(CUSTOM_MINECRAFT_DIR).expanduser()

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
    print(c("\n  [!] Could not auto-detect your .minecraft folder.", Color.YELLOW, Color.BOLD))
    print(c(f"      Default path: {default_path}", Color.GRAY))

    while True:
        try:
            raw = input(
                c("  Paste your .minecraft folder path (or press Enter to use default): ", Color.BOLD)
            ).strip().strip('"').strip("'")
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)

        if not raw:
            return default_path

        chosen = Path(raw).expanduser()
        if chosen.exists() and chosen.is_dir():
            return chosen
        print(c(f"  Folder not found: {chosen}. Try again or press Enter for default.", Color.YELLOW))


def resolve_datapacks_dir(minecraft_dir: Path) -> Path:
    """
    Resolve the datapacks directory inside `.minecraft`.
    Checks CUSTOM_DATAPACKS_DIR, then common global datapack folders, defaulting to `datapacks`.
    """
    if CUSTOM_DATAPACKS_DIR:
        return Path(CUSTOM_DATAPACKS_DIR).expanduser()

    for name in ("datapacks", "all_datapacks", "global_packs"):
        candidate = minecraft_dir / name
        if candidate.exists() and candidate.is_dir():
            return candidate

    return minecraft_dir / "datapacks"


def build_content_types(
    minecraft_dir: Path,
    backup_root: Path,
    mc_version: str,
    modrinth_loader: str,
    cf_loader_id: int,
) -> tuple[ContentConfig, ...]:
    """Construct the four isolated category definitions using resolved runtime settings."""
    mods_dir = minecraft_dir / "mods"
    resourcepacks_dir = minecraft_dir / "resourcepacks"
    datapacks_dir = resolve_datapacks_dir(minecraft_dir)
    shaderpacks_dir = minecraft_dir / "shaderpacks"

    return (
        ContentConfig(
            key="mods",
            label="Mods",
            singular="Mod",
            directory=mods_dir,
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".jar",),
            accent_color=Color.GREEN,
            modrinth_url_segment="mod",
            modrinth_search_facets=("project_type:mod", f"categories:{modrinth_loader}"),
            modrinth_loaders=(modrinth_loader,),
            curseforge_class_id=6,
            curseforge_loader_id=cf_loader_id,
            curseforge_loader_name=modrinth_loader,
            check_dependencies=True,
            allow_version_fallback=False,
        ),
        ContentConfig(
            key="resourcepacks",
            label="Resource Packs",
            singular="Resource Pack",
            directory=resourcepacks_dir,
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=Color.YELLOW,
            modrinth_url_segment="resourcepack",
            modrinth_search_facets=("project_type:resourcepack",),
            modrinth_loaders=("minecraft",),
            curseforge_class_id=12,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=True,
        ),
        ContentConfig(
            key="datapacks",
            label="Data Packs",
            singular="Data Pack",
            directory=datapacks_dir,
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=Color.CYAN,
            modrinth_url_segment="datapack",
            modrinth_search_facets=("categories:datapack",),
            modrinth_loaders=("datapack",),
            curseforge_class_id=6945,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=False,
        ),
        ContentConfig(
            key="shaderpacks",
            label="Shader Packs",
            singular="Shader Pack",
            directory=shaderpacks_dir,
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=Color.MAGENTA,
            modrinth_url_segment="shader",
            modrinth_search_facets=("project_type:shader",),
            modrinth_loaders=("iris", "optifine", "vanilla"),
            curseforge_class_id=6552,
            curseforge_loader_id=None,
            curseforge_loader_name=None,
            check_dependencies=False,
            allow_version_fallback=True,
        ),
    )


def resolve_startup_settings() -> AppSettings:
    """
    Resolve Minecraft directory, version, and mod loader at launch.
    If TARGET_MC_VERSION or MODRINTH_LOADER are left as None in CONFIGURATION,
    prompts interactively so first-time users can run the script immediately.
    """
    minecraft_dir = detect_minecraft_dir()
    backup_root = minecraft_dir / BACKUP_FOLDER_NAME
    prompted = False

    # 1. Target Minecraft version
    mc_version = (TARGET_MC_VERSION or "").strip()
    if not mc_version:
        prompted = True
        print("\n" + c("═" * 68, Color.CYAN, Color.BOLD))
        print(c("  MINECRAFT CONTENT MANAGER — QUICK SETUP", Color.CYAN, Color.BOLD))
        print(c(f"  Detected Minecraft folder: {minecraft_dir}", Color.GRAY))
        print(c("═" * 68, Color.CYAN, Color.BOLD))
        while not mc_version:
            try:
                mc_version = input(
                    c("  Target Minecraft version (e.g. 1.21.4, 26.3): ", Color.BOLD)
                ).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                sys.exit(0)
            if not mc_version:
                print(c("  Please enter a Minecraft version string.", Color.YELLOW))

    # 2. Mod loader (auto-syncs Modrinth loader name and CurseForge loader ID)
    loader = (MODRINTH_LOADER or "").strip().lower()
    cf_loader_id = CURSEFORGE_LOADER_ID

    if loader and loader not in LOADER_TO_CF_ID:
        print(c(f"  [!] Unknown MODRINTH_LOADER '{loader}'. Expected: fabric, neoforge, forge, quilt.", Color.RED))
        loader = ""
    if cf_loader_id is not None and cf_loader_id not in CF_ID_TO_LOADER:
        print(c(f"  [!] Unknown CURSEFORGE_LOADER_ID '{cf_loader_id}'. Expected: 1, 4, 5, or 6.", Color.RED))
        cf_loader_id = None

    if loader and cf_loader_id is None:
        cf_loader_id = LOADER_TO_CF_ID[loader]
    elif not loader and cf_loader_id is not None:
        loader = CF_ID_TO_LOADER[cf_loader_id]

    if not loader or cf_loader_id is None:
        prompted = True
        loader_options = [("1", "fabric", 4), ("2", "neoforge", 6), ("3", "forge", 1), ("4", "quilt", 5)]
        print(f"\n  Select your mod loader:")
        print(
            f"    {c('[1]', Color.GREEN, Color.BOLD)} Fabric   "
            f"{c('[2]', Color.YELLOW, Color.BOLD)} NeoForge   "
            f"{c('[3]', Color.BLUE, Color.BOLD)} Forge   "
            f"{c('[4]', Color.MAGENTA, Color.BOLD)} Quilt"
        )
        while not loader or cf_loader_id is None:
            try:
                pick = input(c("  Loader (1-4): ", Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                sys.exit(0)
            matched = next((opt for opt in loader_options if pick in (opt[0], opt[1])), None)
            if matched:
                loader, cf_loader_id = matched[1], matched[2]
            else:
                print(c("  Invalid choice. Enter 1-4 (or loader name).", Color.YELLOW))

    if prompted:
        print(
            c(
                "\n  Tip: Set TARGET_MC_VERSION and MODRINTH_LOADER in CONFIGURATION to skip setup next time.",
                Color.DIM,
            )
        )

    if not CURSEFORGE_API_KEY:
        print(
            c(
                "  Tip: CurseForge API key is empty (Modrinth still works!). "
                "Get a free key at https://console.curseforge.com/",
                Color.GRAY,
            )
        )

    content_types = build_content_types(minecraft_dir, backup_root, mc_version, loader, cf_loader_id)
    return AppSettings(
        minecraft_dir=minecraft_dir,
        backup_root=backup_root,
        mc_version=mc_version,
        modrinth_loader=loader,
        curseforge_loader_id=cf_loader_id,
        content_types=content_types,
    )


# ==============================================================================
# HTTP, DOWNLOAD & HASHING UTILITIES
# ==============================================================================
def safe_url(url: str) -> str:
    """Percent-encode spaces or special characters in CDN download paths."""
    parts = urllib.parse.urlsplit(url)
    encoded_path = urllib.parse.quote(
        urllib.parse.unquote(parts.path),
        safe="/:@!$&'()*+,;=-._~",
    )
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, encoded_path, parts.query, parts.fragment)
    )


def http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Send an HTTP request and parse its JSON response."""
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} for {url}: {body[:200]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error for {url}: {e.reason}") from e


def download_file(
    url: str,
    temp_path: Path,
    expected_hash: str | None = None,
    hash_algo: str | None = None,
) -> None:
    """
    Stream a remote file to a temporary `.part` path and verify its checksum.
    Cleans up `temp_path` automatically if the transfer or hash verification fails.
    """
    req = urllib.request.Request(safe_url(url), headers={"User-Agent": USER_AGENT})
    hasher = hashlib.new(hash_algo) if (expected_hash and hash_algo) else None

    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(temp_path, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                if hasher:
                    hasher.update(chunk)
    except Exception as err:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Download failed: {err}") from err

    if hasher and expected_hash:
        actual = hasher.hexdigest().lower()
        if actual != expected_hash.lower():
            temp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum mismatch ({hash_algo})")


def compute_curseforge_fingerprint(raw_bytes: bytes) -> int:
    """
    Compute CurseForge's custom MurmurHash2 fingerprint (32-bit, seed=1).
    CurseForge strips ASCII whitespace bytes (tab, LF, CR, space) prior to hashing.
    """
    filtered = raw_bytes.translate(None, b"\t\n\r ")
    length = len(filtered)
    m = 0x5BD1E995
    mask = 0xFFFFFFFF
    h = (1 ^ length) & mask

    num_blocks = length // 4
    if num_blocks:
        # Unpack 4-byte unsigned integers in C via array('I') for faster hashing on large zips.
        arr = array("I")
        if arr.itemsize == 4:
            arr.frombytes(memoryview(filtered)[: num_blocks * 4])
            if sys.byteorder != "little":
                arr.byteswap()
            for k in arr:
                k = (k * m) & mask
                k ^= k >> 24
                k = (k * m) & mask
                h = ((h * m) & mask) ^ k
        else:
            for (k,) in struct.iter_unpack("<I", memoryview(filtered)[: num_blocks * 4]):
                k = (k * m) & mask
                k ^= k >> 24
                k = (k * m) & mask
                h = ((h * m) & mask) ^ k

    # Mix remaining 1–3 trailing bytes.
    rem_idx = num_blocks * 4
    rem = length & 3
    if rem == 3:
        h ^= filtered[rem_idx + 2] << 16
    if rem >= 2:
        h ^= filtered[rem_idx + 1] << 8
    if rem >= 1:
        h ^= filtered[rem_idx]
        h = (h * m) & mask

    # Final avalanche mix.
    h ^= h >> 13
    h = (h * m) & mask
    h ^= h >> 15
    return h


# ==============================================================================
# LOCAL FOLDER SCANNER
# ==============================================================================
def is_generic_version(version: str) -> bool:
    """Return True if an item only has a fallback version label (e.g. 'zip' or 'pack_format X')."""
    return version in ("zip", "unknown") or version.startswith("pack_format ")


def read_item_metadata(file_path: Path, cfg: ContentConfig) -> tuple[str, str, str, list[str]]:
    """
    Read display name, internal ID, version, and provided IDs from a local archive.
    Reads only the tiny metadata JSON inside the zip/jar rather than the full archive.
    """
    stem = file_path.stem

    if cfg.key == "mods":
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                names = set(zf.namelist())
                if "fabric.mod.json" in names:
                    meta = json.loads(zf.read("fabric.mod.json").decode("utf-8-sig"))
                    mod_id = str(meta.get("id") or stem)
                    name = str(meta.get("name") or mod_id)
                    version = str(meta.get("version") or "unknown")
                    raw_provides = meta.get("provides") or []
                    provides = (
                        [str(p) for p in raw_provides] if isinstance(raw_provides, list) else []
                    )
                    return name, mod_id, version, provides

                if "quilt.mod.json" in names:
                    meta = json.loads(zf.read("quilt.mod.json").decode("utf-8-sig"))
                    ql = meta.get("quilt_loader") or {}
                    mod_id = str(ql.get("id") or stem)
                    name = str((ql.get("metadata") or {}).get("name") or mod_id)
                    version = str(ql.get("version") or "unknown")
                    raw_provides = ql.get("provides") or []
                    provides = [
                        str(p["id"] if isinstance(p, dict) and "id" in p else p)
                        for p in raw_provides
                    ] if isinstance(raw_provides, list) else []
                    return name, mod_id, version, provides
        except Exception:
            pass
        return stem, stem, "unknown", []

    if cfg.key in ("resourcepacks", "datapacks"):
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                meta = json.loads(zf.read("pack.mcmeta").decode("utf-8-sig"))
                pack_info = meta.get("pack") or {}
                fmt = pack_info.get("pack_format") or pack_info.get("min_format")
                version = f"pack_format {fmt}" if fmt is not None else "zip"
                return stem, stem, version, []
        except Exception:
            return stem, stem, "zip", []

    return stem, stem, "zip", []


def build_item_entry(
    file_path: Path,
    cfg: ContentConfig,
    compute_hashes: bool = False,
) -> dict[str, Any]:
    """Create the standardized dict representing one installed file."""
    name, item_id, version, provides = read_item_metadata(file_path, cfg)
    sha512: str | None = None
    cf_fp: int | None = None

    # Hashing is skipped during lightweight menu loads and computed only during update checks.
    if compute_hashes:
        raw = file_path.read_bytes()
        sha512 = hashlib.sha512(raw).hexdigest()
        cf_fp = compute_curseforge_fingerprint(raw)

    return {
        "path": file_path,
        "filename": file_path.name,
        "name": name,
        "item_id": item_id,
        "provides": provides,
        "installed_version": version,
        "sha512": sha512,
        "cf_fingerprint": cf_fp,
        "modrinth": None,
        "curseforge": None,
        "updated_via": None,
    }


def list_matching_files(cfg: ContentConfig) -> list[Path]:
    """Return sorted file paths in `cfg.directory` matching the category's extensions."""
    if not cfg.directory.exists():
        return []
    return sorted(
        (
            p
            for p in cfg.directory.iterdir()
            if p.is_file() and p.suffix.lower() in cfg.extensions
        ),
        key=lambda p: p.name.lower(),
    )


def count_local_files(cfg: ContentConfig) -> int:
    """Count matching local files in a category folder without opening them."""
    return len(list_matching_files(cfg))


def scan_local_items(cfg: ContentConfig, compute_hashes: bool = False) -> list[dict[str, Any]]:
    """Scan all matching files in a category folder concurrently."""
    files = list_matching_files(cfg)
    if not files:
        return []

    workers = min(SCAN_WORKERS, len(files))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda p: build_item_entry(p, cfg, compute_hashes), files))


def find_installed_item(
    items: list[dict[str, Any]],
    platform: str,
    project_id: str | int | None = None,
    slug: str | None = None,
    title: str | None = None,
) -> dict[str, Any] | None:
    """
    Detect whether a Modrinth/CurseForge project is already installed locally.
    Checks exact platform project IDs first, then falls back to normalized IDs/names/provides
    so cross-platform installs (e.g., Fabric API from CurseForge vs. Modrinth) still match.
    """
    if project_id is not None:
        id_key = "project_id" if platform == "modrinth" else "mod_id"
        for item in items:
            info = item.get(platform)
            if info and info.get(id_key) == project_id:
                return item

    norm_targets = {normalize_id(v) for v in (slug or "", title or "") if normalize_id(v)}
    if norm_targets:
        for item in items:
            if normalize_id(item["item_id"]) in norm_targets:
                return item
            if normalize_id(item["name"]) in norm_targets:
                return item
            if any(normalize_id(p) in norm_targets for p in item.get("provides", [])):
                return item

    return None


# ==============================================================================
# PLATFORM API UPDATE CHECKERS (MODRINTH + CURSEFORGE)
# ==============================================================================
def check_modrinth(items: list[dict[str, Any]], cfg: ContentConfig) -> None:
    """
    Batch-check all local files against Modrinth using SHA-512 hashes.
    Runs the 'identify installed file' and 'fetch latest compatible build' calls in parallel.
    """
    if not items:
        return

    hashes = [it["sha512"] for it in items]

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_known = pool.submit(
            http_json,
            "https://api.modrinth.com/v2/version_files",
            "POST",
            {"hashes": hashes, "algorithm": "sha512"},
        )
        fut_update = pool.submit(
            http_json,
            "https://api.modrinth.com/v2/version_files/update",
            "POST",
            {
                "hashes": hashes,
                "algorithm": "sha512",
                "loaders": list(cfg.modrinth_loaders),
                "game_versions": [cfg.mc_version],
            },
        )
        known_map = fut_known.result()
        update_map = fut_update.result()

    for item in items:
        h = item["sha512"]
        known_ver = known_map.get(h)
        latest_ver = update_map.get(h)

        # Replace generic 'zip' / 'unknown' / 'pack_format' labels with the real Modrinth version.
        if known_ver and is_generic_version(item["installed_version"]):
            ver_num = known_ver.get("version_number")
            if ver_num:
                item["installed_version"] = str(ver_num)

        known_loaders = set(known_ver.get("loaders", [])) if known_ver else set()
        installed_compat = bool(
            known_ver
            and cfg.mc_version in known_ver.get("game_versions", [])
            and any(ldr in known_loaders for ldr in cfg.modrinth_loaders)
        )

        if latest_ver:
            files = latest_ver.get("files", [])
            primary = next((f for f in files if f.get("primary")), files[0] if files else {})
            latest_hash = primary.get("hashes", {}).get("sha512")
            project_id = latest_ver["project_id"]
            version_id = latest_ver["id"]

            if latest_hash == h:
                status = "up_to_date"
            elif installed_compat:
                status = "compatible_needs_update"
            else:
                status = "update_available"

            item["modrinth"] = {
                "project_id": project_id,
                "status": status,
                "installed_compat": installed_compat,
                "latest_version": latest_ver.get("version_number", "unknown"),
                "release_type": latest_ver.get("version_type", "release"),
                "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}/version/{version_id}",
                "download_url": primary.get("url"),
                "download_filename": primary.get("filename"),
                "hash_value": latest_hash,
                "hash_algo": "sha512" if latest_hash else None,
            }
        elif known_ver:
            project_id = known_ver["project_id"]
            item["modrinth"] = {
                "project_id": project_id,
                "status": "up_to_date" if installed_compat else "no_update",
                "installed_compat": installed_compat,
                "url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}",
            }


def check_curseforge(items: list[dict[str, Any]], cfg: ContentConfig, api_key: str) -> list[str]:
    """
    Batch-match local files to CurseForge via MurmurHash2 fingerprints, then query
    compatible files concurrently for all matched projects. Returns non-fatal warnings.
    """
    warnings: list[str] = []
    if not items or not api_key:
        return warnings

    cf_headers = {"x-api-key": api_key}
    fingerprints = [it["cf_fingerprint"] for it in items]

    # Step 1: Identify installed files via CurseForge's batch fingerprint endpoint (gameId=432).
    fp_resp = http_json(
        "https://api.curseforge.com/v1/fingerprints/432",
        method="POST",
        payload={"fingerprints": fingerprints},
        headers=cf_headers,
    )
    exact_matches = fp_resp.get("data", {}).get("exactMatches", [])
    fp_to_match = {
        match["file"]["fileFingerprint"]: match
        for match in exact_matches
        if "file" in match and "fileFingerprint" in match["file"]
    }

    if not fp_to_match:
        return warnings

    # Step 2: Fetch project names and website URLs in a single batch call.
    mod_ids = list({match["file"]["modId"] for match in fp_to_match.values()})
    mods_resp = http_json(
        "https://api.curseforge.com/v1/mods",
        method="POST",
        payload={"modIds": mod_ids},
        headers=cf_headers,
    )
    project_meta = {
        proj["id"]: {
            "name": proj.get("name"),
            "url": proj.get("links", {}).get(
                "websiteUrl", f"https://www.curseforge.com/projects/{proj['id']}"
            ),
        }
        for proj in mods_resp.get("data", [])
    }

    # Step 3: Query latest compatible files for each project in parallel.
    query_params: dict[str, Any] = {
        "gameVersion": cfg.mc_version,
        "pageSize": 10,
    }
    if cfg.curseforge_loader_id is not None:
        query_params["modLoaderType"] = cfg.curseforge_loader_id
    query = urllib.parse.urlencode(query_params)

    def fetch_cf_files(mod_id: int) -> tuple[int, list[dict[str, Any]] | None, str | None]:
        try:
            resp = http_json(
                f"https://api.curseforge.com/v1/mods/{mod_id}/files?{query}",
                headers=cf_headers,
            )
            return mod_id, resp.get("data", []), None
        except RuntimeError as err:
            return mod_id, None, str(err)

    files_by_mod_id: dict[int, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=min(NET_WORKERS, len(mod_ids))) as pool:
        for mod_id, files, err in pool.map(fetch_cf_files, mod_ids):
            if err:
                warnings.append(f"CurseForge lookup skipped for project {mod_id}: {err}")
            else:
                files_by_mod_id[mod_id] = files or []

    # Step 4: Attach update status to each matched local item.
    for item in items:
        match = fp_to_match.get(item["cf_fingerprint"])
        if not match:
            continue

        installed_file = match["file"]
        mod_id = installed_file["modId"]
        if mod_id not in files_by_mod_id:
            continue

        if is_generic_version(item["installed_version"]):
            disp = installed_file.get("displayName") or installed_file.get("fileName")
            if disp:
                item["installed_version"] = str(disp)

        meta = project_meta.get(mod_id, {})
        if item["name"] == item["path"].stem and meta.get("name"):
            item["name"] = str(meta["name"])

        installed_file_id = installed_file["id"]
        base_url = meta.get("url") or f"https://www.curseforge.com/projects/{mod_id}"

        installed_versions = [str(v).lower() for v in installed_file.get("gameVersions", [])]
        if cfg.curseforge_loader_name:
            installed_compat = (
                cfg.mc_version.lower() in installed_versions
                and cfg.curseforge_loader_name.lower() in installed_versions
            )
        else:
            installed_compat = cfg.mc_version.lower() in installed_versions

        files = list(files_by_mod_id[mod_id])
        if files:
            files.sort(key=lambda f: f.get("fileDate", ""), reverse=True)
            latest = files[0]

            if latest["id"] == installed_file_id:
                status = "up_to_date"
            elif installed_compat:
                status = "compatible_needs_update"
            else:
                status = "update_available"

            # Prefer SHA-1 over MD5 when both hashes are provided by CurseForge.
            hash_value, hash_algo = None, None
            for h_obj in latest.get("hashes", []):
                algo = CF_HASH_ALGOS.get(h_obj.get("algo") or 0)
                if algo and h_obj.get("value"):
                    hash_value, hash_algo = h_obj["value"], algo
                    if algo == "sha1":
                        break

            item["curseforge"] = {
                "mod_id": mod_id,
                "status": status,
                "installed_compat": installed_compat,
                "latest_version": latest.get("displayName") or latest.get("fileName", "unknown"),
                "release_type": CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
                "url": f"{base_url}/files/{latest['id']}",
                "download_url": latest.get("downloadUrl"),
                "download_filename": latest.get("fileName"),
                "hash_value": hash_value,
                "hash_algo": hash_algo,
            }
        else:
            item["curseforge"] = {
                "mod_id": mod_id,
                "status": "up_to_date" if installed_compat else "no_update",
                "installed_compat": installed_compat,
                "url": f"{base_url}/files",
            }

    return warnings


def run_update_check(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Scan and hash the category folder, query Modrinth & CurseForge in parallel, and print a report."""
    start_time = time.perf_counter()
    print(c(f"\nScanning {cfg.directory}...", Color.CYAN))

    items = scan_local_items(cfg, compute_hashes=True)
    cat_state["items"] = items
    cat_state["loaded"] = True

    if not items:
        cat_state["checked"] = True
        ext_list = "/".join(cfg.extensions)
        if not cfg.directory.exists():
            print(c(f"Folder does not exist yet: {cfg.directory}", Color.YELLOW))
            print(
                c(
                    f"It will be created automatically when you download a {cfg.singular.lower()}.\n",
                    Color.GRAY,
                )
            )
        else:
            print(c(f"No {ext_list} files found in {cfg.directory.name}{os.sep}.\n", Color.YELLOW))
        return

    print(
        c(
            f"Checking {len(items)} {cfg.label.lower()} on Modrinth & CurseForge in parallel...",
            Color.CYAN,
        )
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mr = pool.submit(check_modrinth, items, cfg)
        fut_cf = (
            pool.submit(check_curseforge, items, cfg, CURSEFORGE_API_KEY)
            if CURSEFORGE_API_KEY
            else None
        )

        try:
            fut_mr.result()
        except RuntimeError as err:
            print(c(f"Warning: Modrinth check failed ({err})", Color.RED))

        if fut_cf:
            try:
                for warn in fut_cf.result():
                    print(c(f"  [!] {warn}", Color.GRAY))
            except RuntimeError as err:
                print(c(f"Warning: CurseForge check failed ({err})", Color.RED))
        else:
            print(
                c(
                    "Skipping CurseForge (no API key configured — get one at https://console.curseforge.com/).",
                    Color.YELLOW,
                )
            )

    cat_state["checked"] = True
    elapsed = time.perf_counter() - start_time
    print(c(f"Scan finished in {elapsed:.1f}s.", Color.GRAY))
    print_report(items, cfg)


# ==============================================================================
# CATEGORIZATION & COLORED REPORT
# ==============================================================================
def has_platform_update(info: dict[str, Any] | None) -> bool:
    """Return True if a platform record indicates a newer file is available."""
    return bool(info and info["status"] in ("update_available", "compatible_needs_update"))


def get_item_bucket(item: dict[str, Any]) -> str:
    """Map an item's combined Modrinth + CurseForge results into one report bucket."""
    sources = [s for s in (item["modrinth"], item["curseforge"]) if s]
    if not sources:
        return "unknown"

    has_newer = any(has_platform_update(s) for s in sources)
    installed_compat = any(s.get("installed_compat") for s in sources)
    is_up_to_date = any(s["status"] == "up_to_date" for s in sources)

    if has_newer and installed_compat:
        return "compatible_needs_update"
    if has_newer:
        return "update_available"
    if is_up_to_date:
        return "up_to_date"
    return "no_update"


def categorize_items(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group items into the five color-coded buckets and sort each alphabetically."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "update_available": [],         # GREEN
        "compatible_needs_update": [],  # YELLOW
        "up_to_date": [],               # CYAN
        "no_update": [],                # RED
        "unknown": [],                  # GRAY
    }

    for item in items:
        buckets[get_item_bucket(item)].append(item)

    for key in buckets:
        buckets[key].sort(key=lambda m: m["name"].lower())

    return buckets


def print_update_entries(items: list[dict[str, Any]], accent_color: str) -> None:
    """Print detailed platform links for items with available updates."""
    if not items:
        print(c("  (none)", Color.GRAY))
        return

    for item in items:
        header = (
            f"  ● {c(item['name'], accent_color, Color.BOLD)}  "
            f"{c('installed: ' + item['installed_version'], Color.GRAY)}  "
            f"{c('(' + item['filename'] + ')', Color.DIM)}"
        )
        print(header)

        for label, key in (("Modrinth  ", "modrinth"), ("CurseForge", "curseforge")):
            info = item[key]
            if has_platform_update(info):
                badge = format_release_badge(info["release_type"])
                print(
                    f"      {c(label, Color.BOLD)}: "
                    f"{c(info['latest_version'], accent_color)} {badge}  "
                    f"{c(info['url'], Color.BLUE)}"
                )


def print_report(items: list[dict[str, Any]], cfg: ContentConfig) -> None:
    """Render the full readiness dashboard and color-coded status sections."""
    buckets = categorize_items(items)
    total = len(items)
    ready_count = (
        len(buckets["update_available"])
        + len(buckets["compatible_needs_update"])
        + len(buckets["up_to_date"])
    )
    pct = int((ready_count / total) * 100) if total else 0
    bar_filled = int(24 * ready_count / total) if total else 0
    progress_bar = c("█" * bar_filled, Color.GREEN) + c("░" * (24 - bar_filled), Color.GRAY)

    scope_tag = f" ({cfg.modrinth_loaders[0].upper()})" if cfg.key == "mods" else ""

    print("\n" + c("═" * 68, cfg.accent_color, Color.BOLD))
    print(
        c(
            f"  MINECRAFT {cfg.mc_version}{scope_tag} • {cfg.label.upper()} UPDATE REPORT",
            cfg.accent_color,
            Color.BOLD,
        )
    )
    print(c(f"  Folder: {cfg.directory}", Color.GRAY))
    print(c("═" * 68, cfg.accent_color, Color.BOLD))

    print(
        f"  {cfg.mc_version} Readiness : [{progress_bar}] "
        f"{c(f'{ready_count}/{total} ({pct}%)', Color.BOLD)}"
    )
    print(
        f"  Summary        : "
        f"{c(str(len(buckets['update_available'])) + ' Updates', Color.GREEN, Color.BOLD)}  |  "
        f"{c(str(len(buckets['compatible_needs_update'])) + ' Compat+Update', Color.YELLOW, Color.BOLD)}  |  "
        f"{c(str(len(buckets['up_to_date'])) + ' Up-to-Date', Color.CYAN, Color.BOLD)}  |  "
        f"{c(str(len(buckets['no_update'])) + ' No ' + cfg.mc_version + ' Yet', Color.RED, Color.BOLD)}  |  "
        f"{c(str(len(buckets['unknown'])) + ' Unknown', Color.GRAY)}"
    )

    # 1. GREEN: Update Available
    print_section_header(
        "UPDATES AVAILABLE",
        len(buckets["update_available"]),
        Color.GREEN,
        f"New {cfg.mc_version} build ready to download",
    )
    print_update_entries(buckets["update_available"], Color.GREEN)

    # 2. YELLOW: Compatible with target version, newer update available
    print_section_header(
        f"COMPATIBLE WITH {cfg.mc_version} — NEEDS UPDATE",
        len(buckets["compatible_needs_update"]),
        Color.YELLOW,
        f"Current file works on {cfg.mc_version}, newer version available",
    )
    print_update_entries(buckets["compatible_needs_update"], Color.YELLOW)

    # 3. CYAN: Already on the latest target version build
    print_section_header(
        f"ALREADY UP TO DATE FOR {cfg.mc_version}",
        len(buckets["up_to_date"]),
        Color.CYAN,
        "No action needed",
    )
    if not buckets["up_to_date"]:
        print(c("  (none)", Color.GRAY))
    else:
        for item in buckets["up_to_date"]:
            print(
                f"  ✓ {c(item['name'], Color.CYAN, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}"
            )

    # 4. RED: Waiting for developer release
    print_section_header(
        f"NO {cfg.mc_version} UPDATE YET",
        len(buckets["no_update"]),
        Color.RED,
        "No updates released yet by the dev",
    )
    if not buckets["no_update"]:
        print(c("  (none)", Color.GRAY))
    else:
        for item in buckets["no_update"]:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            link_str = c(links[0], Color.GRAY) if links else ""
            print(
                f"  ✗ {c(item['name'], Color.RED, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}  {link_str}"
            )

    # 5. GRAY: Not matched on Modrinth or CurseForge
    if buckets["unknown"]:
        print_section_header(
            "NOT FOUND ON MODRINTH / CURSEFORGE",
            len(buckets["unknown"]),
            Color.GRAY,
            "Custom, local, or external download",
        )
        for item in buckets["unknown"]:
            print(f"  ? {c(item['name'], Color.GRAY)}  {c('(' + item['filename'] + ')', Color.DIM)}")

    print()


# ==============================================================================
# FEATURE: SEARCH LOCAL FOLDER (PER CATEGORY)
# ==============================================================================
def filter_local_items(items: list[dict[str, Any]], raw_query: str) -> list[dict[str, Any]]:
    """Filter local items by display name, mod ID, filename, or version ('all' returns all)."""
    q = raw_query.lower()
    if q == "all":
        return sorted(items, key=lambda m: m["name"].lower())

    return sorted(
        (
            m
            for m in items
            if q in m["name"].lower()
            or q in m["item_id"].lower()
            or q in m["filename"].lower()
            or q in m["installed_version"].lower()
        ),
        key=lambda m: m["name"].lower(),
    )


def search_installed_items(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Interactive search across files currently installed in `cfg.directory`."""
    items: list[dict[str, Any]] = cat_state["items"]
    is_checked: bool = cat_state["checked"]

    status_display = {
        "update_available": ("UPDATE AVAILABLE", Color.GREEN),
        "compatible_needs_update": ("COMPATIBLE - UPDATE AVAILABLE", Color.YELLOW),
        "up_to_date": ("UP TO DATE", Color.CYAN),
        "no_update": (f"NO {cfg.mc_version} UPDATE YET", Color.RED),
        "unknown": ("NOT LISTED / LOCAL", Color.GRAY),
    }

    print("\n" + c("═" * 68, Color.CYAN, Color.BOLD))
    print(
        c(
            f"  SEARCH LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            Color.CYAN,
            Color.BOLD,
        )
    )
    print(c("═" * 68, Color.CYAN, Color.BOLD))

    if not items:
        print(c(f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} yet.\n", Color.YELLOW))
        return

    while True:
        try:
            raw_query = input(
                c("  Search name/id/file ('all' to list all, Enter to go back): ", Color.BOLD)
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not raw_query:
            print()
            return

        matches = filter_local_items(items, raw_query)
        print_section_header(
            f"{cfg.label.upper()} MATCHES FOR \"{raw_query}\"",
            len(matches),
            Color.CYAN,
            f"Folder: {cfg.directory.name}{os.sep}",
        )

        if not matches:
            print(c(f"  No installed {cfg.label.lower()} matched that search.\n", Color.YELLOW))
            continue

        for item in matches:
            if not is_checked and not item["modrinth"] and not item["curseforge"]:
                badge_text, color = "NOT CHECKED YET", Color.GRAY
            else:
                badge_text, color = status_display[get_item_bucket(item)]

            print(
                f"  ● {c(item['name'], color, Color.BOLD)}  "
                f"{c(f'[{badge_text}]', color, Color.BOLD)}"
            )

            id_part = f"{c('ID:', Color.DIM)} {item['item_id']}  |  " if cfg.key == "mods" else ""
            print(
                f"      {id_part}"
                f"{c('Version:', Color.DIM)} {item['installed_version']}  |  "
                f"{c('File:', Color.DIM)} {item['filename']}"
            )

            for label, key in (("Modrinth  ", "modrinth"), ("CurseForge", "curseforge")):
                info = item[key]
                if not info:
                    continue
                if has_platform_update(info):
                    rel = format_release_badge(info["release_type"])
                    print(
                        f"      {c(label, Color.BOLD)}: "
                        f"{c(info['latest_version'], color)} {rel}  "
                        f"{c(info['url'], Color.BLUE)}"
                    )
                elif info.get("url"):
                    print(f"      {c(label, Color.DIM)}: {c(info['url'], Color.GRAY)}")

        print()


# ==============================================================================
# FEATURE: DELETE LOCAL FILES (PER CATEGORY)
# ==============================================================================
def parse_selection_indices(raw: str, max_num: int) -> list[int] | None:
    """
    Parse user number selections into deduplicated 1-based indices.
    Supports single items ('2'), lists ('1,3,5' or '1 3 5'), and ranges ('2-4').
    """
    tokens = raw.replace(",", " ").split()
    if not tokens:
        return None

    indices: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if "-" in token:
            parts = token.split("-")
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                return None
            start, end = int(parts[0]), int(parts[1])
            if start < 1 or end > max_num or start > end:
                return None
            for num in range(start, end + 1):
                if num not in seen:
                    seen.add(num)
                    indices.append(num)
        elif token.isdigit():
            num = int(token)
            if not (1 <= num <= max_num):
                return None
            if num not in seen:
                seen.add(num)
                indices.append(num)
        else:
            return None

    return indices


def delete_installed_items(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """
    Interactively filter and delete one or more local files inside `cfg.directory`.
    Offers Safe Delete (move to MCM_BACKUPS) or Permanent Delete (`unlink`).
    """
    items: list[dict[str, Any]] = cat_state["items"]

    print("\n" + c("═" * 68, Color.RED, Color.BOLD))
    print(
        c(
            f"  DELETE LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            Color.RED,
            Color.BOLD,
        )
    )
    print(c("═" * 68, Color.RED, Color.BOLD))

    if not items:
        print(
            c(
                f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} to delete.\n",
                Color.YELLOW,
            )
        )
        return

    while True:
        if not items:
            print(
                c(
                    f"  All {cfg.label.lower()} in {cfg.directory.name}{os.sep} have been removed.\n",
                    Color.YELLOW,
                )
            )
            return

        try:
            raw_query = input(
                c("  Filter name/id/file ('all' to list all, Enter to go back): ", Color.BOLD)
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not raw_query:
            print()
            return

        matches = filter_local_items(items, raw_query)
        print_section_header(
            f"{cfg.label.upper()} MATCHES FOR \"{raw_query}\"",
            len(matches),
            Color.RED,
            f"Folder: {cfg.directory.name}{os.sep}",
        )

        if not matches:
            print(c(f"  No installed {cfg.label.lower()} matched that filter.\n", Color.YELLOW))
            continue

        for idx, item in enumerate(matches, start=1):
            print(
                f"  {c(f'[{idx:>2}]', Color.RED, Color.BOLD)} "
                f"{c(item['name'], Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}  "
                f"{c('(' + item['filename'] + ')', Color.DIM)}"
            )

        print()
        try:
            pick = input(
                c(
                    "  Enter number(s) to delete (e.g. 1 or 1,3,5 or 2-4), 's' to search again, Enter to go back: ",
                    Color.BOLD,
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
                c(
                    f"  Invalid selection. Use numbers 1-{len(matches)}, comma-separated or ranges.\n",
                    Color.YELLOW,
                )
            )
            continue

        selected = [matches[i - 1] for i in indices]

        print(c(f"\n  Selected {len(selected)} file(s) for deletion:", Color.RED, Color.BOLD))
        for item in selected:
            print(
                f"    ✗ {c(item['name'], Color.RED, Color.BOLD)}  "
                f"{c('(' + item['filename'] + ')', Color.GRAY)}"
            )

        print(
            f"\n  {c('[b]', Color.YELLOW, Color.BOLD)} Safe delete (move to {cfg.backup_root.name}{os.sep})"
            f"   |   {c('[p]', Color.RED, Color.BOLD)} Permanent delete"
            f"   |   {c('[n]', Color.GRAY, Color.BOLD)} Cancel"
        )

        try:
            mode = input(c("  Choose delete mode (b/p/n): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if mode not in ("b", "p"):
            print(c("  Cancelled.\n", Color.GRAY))
            continue

        backup_dir: Path | None = None
        if mode == "b":
            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            backup_dir = cfg.backup_root / f"{cfg.key}_deleted_{timestamp}"
            backup_dir.mkdir(parents=True, exist_ok=True)

        deleted_ids: set[int] = set()
        print()
        for item in selected:
            file_path: Path = item["path"]
            if not file_path.exists():
                print(
                    f"  ! {c(item['filename'], Color.YELLOW)}  "
                    f"{c('already missing on disk (removed from list)', Color.GRAY)}"
                )
                deleted_ids.add(id(item))
                continue

            try:
                if mode == "b" and backup_dir is not None:
                    shutil.move(str(file_path), str(backup_dir / file_path.name))
                    print(
                        f"  ✓ {c(item['name'], Color.YELLOW, Color.BOLD)}  "
                        f"{c('MOVED TO BACKUP', Color.YELLOW)}  "
                        f"{c('(' + item['filename'] + ')', Color.DIM)}"
                    )
                else:
                    file_path.unlink()
                    print(
                        f"  ✓ {c(item['name'], Color.RED, Color.BOLD)}  "
                        f"{c('PERMANENTLY DELETED', Color.RED)}  "
                        f"{c('(' + item['filename'] + ')', Color.DIM)}"
                    )
                deleted_ids.add(id(item))
            except OSError as err:
                print(
                    f"  ✗ {c(item['name'], Color.RED, Color.BOLD)}  "
                    f"{c(f'Could not delete ({err}) — close Minecraft if it is running', Color.RED)}"
                )

        # Keep in-memory state synced immediately so menu counts and searches update.
        if deleted_ids:
            items[:] = [it for it in items if id(it) not in deleted_ids]

        if backup_dir and backup_dir.exists():
            if any(backup_dir.iterdir()):
                print(c(f"\n  Backed up deleted file(s) to: {backup_dir}", Color.GRAY))
            else:
                backup_dir.rmdir()

        print()


# ==============================================================================
# FEATURE: SEARCH & DOWNLOAD NEW CONTENT (PER CATEGORY + AUTO DEPENDENCIES)
# ==============================================================================
def search_modrinth_catalog(
    query: str,
    cfg: ContentConfig,
    limit: int = 6,
    ignore_version: bool = False,
) -> list[dict[str, Any]]:
    """Search Modrinth strictly within the active category's project type/facets."""
    facets: list[list[str]] = [[facet] for facet in cfg.modrinth_search_facets]
    if not ignore_version:
        facets.append([f"versions:{cfg.mc_version}"])

    params = urllib.parse.urlencode({"query": query, "limit": limit, "facets": json.dumps(facets)})
    resp = http_json(f"https://api.modrinth.com/v2/search?{params}")

    results = []
    for hit in resp.get("hits", []):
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
    cfg: ContentConfig,
    api_key: str,
    limit: int = 6,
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
    }
    if not ignore_version:
        param_dict["gameVersion"] = cfg.mc_version
    if cfg.curseforge_loader_id is not None:
        param_dict["modLoaderType"] = cfg.curseforge_loader_id

    params = urllib.parse.urlencode(param_dict)
    resp = http_json(
        f"https://api.curseforge.com/v1/mods/search?{params}",
        headers={"x-api-key": api_key},
    )

    results = []
    for item in resp.get("data", []):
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
                "url": item.get("links", {}).get(
                    "websiteUrl", f"https://www.curseforge.com/projects/{item['id']}"
                ),
                "ignore_version": ignore_version,
            }
        )
    return results


def fetch_latest_install_file(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    cfg: ContentConfig,
    pinned_version_id: str | None = None,
    ignore_version: bool = False,
) -> dict[str, Any] | None:
    """Resolve the newest compatible downloadable file and any required mod dependencies."""
    default_ext = cfg.extensions[0]

    if platform == "modrinth":
        param_dict: dict[str, str] = {"loaders": json.dumps(list(cfg.modrinth_loaders))}
        if not ignore_version:
            param_dict["game_versions"] = json.dumps([cfg.mc_version])

        params = urllib.parse.urlencode(param_dict)
        versions = http_json(f"https://api.modrinth.com/v2/project/{project_id}/version?{params}")

        latest = None
        if versions:
            versions.sort(key=lambda v: v.get("date_published", ""), reverse=True)
            latest = versions[0]
        elif pinned_version_id:
            try:
                latest = http_json(f"https://api.modrinth.com/v2/version/{pinned_version_id}")
            except RuntimeError:
                latest = None

        if not latest:
            return None

        files = latest.get("files", [])
        if not files:
            return None

        primary = next((f for f in files if f.get("primary")), files[0])
        sha512 = primary.get("hashes", {}).get("sha512")
        raw_deps = (
            [
                {
                    "project_id": d.get("project_id"),
                    "version_id": d.get("version_id"),
                }
                for d in latest.get("dependencies", [])
                if d.get("dependency_type") == "required"
            ]
            if cfg.check_dependencies
            else []
        )

        return {
            "platform": "modrinth",
            "project_id": project_id,
            "name": item_name,
            "version_label": latest.get("version_number", "unknown"),
            "release_type": latest.get("version_type", "release"),
            "game_versions": latest.get("game_versions", []),
            "filename": Path(primary.get("filename") or f"{item_name}{default_ext}").name,
            "download_url": primary.get("url"),
            "page_url": f"https://modrinth.com/{cfg.modrinth_url_segment}/{project_id}/version/{latest['id']}",
            "hash_value": sha512,
            "hash_algo": "sha512" if sha512 else None,
            "raw_deps": raw_deps,
        }

    # CurseForge
    cf_params: dict[str, Any] = {"pageSize": 10}
    if not ignore_version:
        cf_params["gameVersion"] = cfg.mc_version
    if cfg.curseforge_loader_id is not None:
        cf_params["modLoaderType"] = cfg.curseforge_loader_id

    resp = http_json(
        f"https://api.curseforge.com/v1/mods/{project_id}/files?{urllib.parse.urlencode(cf_params)}",
        headers={"x-api-key": CURSEFORGE_API_KEY},
    )
    files = resp.get("data", [])
    if not files:
        return None

    files.sort(key=lambda f: f.get("fileDate", ""), reverse=True)
    latest = files[0]

    hash_value, hash_algo = None, None
    for h_obj in latest.get("hashes", []):
        algo = CF_HASH_ALGOS.get(h_obj.get("algo") or 0)
        if algo and h_obj.get("value"):
            hash_value, hash_algo = h_obj["value"], algo
            if algo == "sha1":
                break

    raw_deps = (
        [
            {"project_id": d.get("modId"), "version_id": None}
            for d in latest.get("dependencies", [])
            if d.get("relationType") == 3 and d.get("modId") is not None
        ]
        if cfg.check_dependencies
        else []
    )
    return {
        "platform": "curseforge",
        "project_id": project_id,
        "name": item_name,
        "version_label": latest.get("displayName") or latest.get("fileName", "unknown"),
        "release_type": CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
        "game_versions": latest.get("gameVersions", []),
        "filename": Path(latest.get("fileName") or f"{item_name}{default_ext}").name,
        "download_url": latest.get("downloadUrl"),
        "page_url": f"{base_url}/files/{latest['id']}",
        "hash_value": hash_value,
        "hash_algo": hash_algo,
        "raw_deps": raw_deps,
    }


def resolve_required_dependencies(
    root_file_info: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Walk the required dependency graph breadth-first (handling transitive dependencies).
    Checks the local mods folder first so already-installed libraries are never duplicated.

    Returns `(installed_deps, missing_deps, unavailable_deps)`.
    """
    if not cfg.check_dependencies:
        return [], [], []

    platform = root_file_info["platform"]
    visited: set[str | int] = {root_file_info["project_id"]}
    pending_raw = list(root_file_info.get("raw_deps", []))

    installed_deps: list[dict[str, Any]] = []
    missing_deps: list[dict[str, Any]] = []
    unavailable_deps: list[dict[str, Any]] = []

    while pending_raw:
        batch_specs: list[dict[str, Any]] = []
        version_only_ids: list[str] = []

        for dep in pending_raw:
            pid = dep.get("project_id")
            vid = dep.get("version_id")
            if pid is None and vid and platform == "modrinth":
                version_only_ids.append(vid)
            elif pid is not None and pid not in visited:
                visited.add(pid)
                batch_specs.append({"project_id": pid, "version_id": vid})

        pending_raw = []

        # Resolve Modrinth dependencies that specify only a version_id without project_id.
        if version_only_ids and platform == "modrinth":
            try:
                v_params = urllib.parse.urlencode({"ids": json.dumps(version_only_ids)})
                v_list = http_json(f"https://api.modrinth.com/v2/versions?{v_params}")
                for v_obj in v_list:
                    pid = v_obj.get("project_id")
                    if pid and pid not in visited:
                        visited.add(pid)
                        batch_specs.append({"project_id": pid, "version_id": v_obj.get("id")})
            except RuntimeError:
                pass

        if not batch_specs:
            break

        # Batch-fetch project metadata (titles, slugs, URLs) for the current dependency wave.
        meta_by_id: dict[str | int, dict[str, str]] = {}
        ids_list = [spec["project_id"] for spec in batch_specs]

        if platform == "modrinth":
            try:
                p_params = urllib.parse.urlencode({"ids": json.dumps(ids_list)})
                projects = http_json(f"https://api.modrinth.com/v2/projects?{p_params}")
                for proj in projects:
                    slug = proj.get("slug") or proj["id"]
                    meta_by_id[proj["id"]] = {
                        "name": proj.get("title") or slug,
                        "slug": slug,
                        "url": f"https://modrinth.com/mod/{slug}",
                    }
            except RuntimeError:
                pass
        else:
            try:
                resp = http_json(
                    "https://api.curseforge.com/v1/mods",
                    method="POST",
                    payload={"modIds": ids_list},
                    headers={"x-api-key": CURSEFORGE_API_KEY},
                )
                for proj in resp.get("data", []):
                    meta_by_id[proj["id"]] = {
                        "name": proj.get("name") or f"Project {proj['id']}",
                        "slug": proj.get("slug") or str(proj["id"]),
                        "url": proj.get("links", {}).get(
                            "websiteUrl", f"https://www.curseforge.com/projects/{proj['id']}"
                        ),
                    }
            except RuntimeError:
                pass

        # Separate already-installed dependencies from missing ones.
        missing_specs: list[dict[str, Any]] = []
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

            local_match = find_installed_item(
                items, platform, project_id=pid, slug=meta["slug"], title=meta["name"]
            )
            if local_match:
                installed_deps.append({"name": meta["name"], "local_item": local_match})
            else:
                missing_specs.append(spec)

        if not missing_specs:
            continue

        # Fetch downloadable file metadata for all missing dependencies in parallel.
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
            except RuntimeError as err:
                return spec, None, str(err)

        loader_name = cfg.modrinth_loaders[0]
        with ThreadPoolExecutor(max_workers=min(NET_WORKERS, len(missing_specs))) as pool:
            for spec, dep_file, err in pool.map(fetch_one_dep, missing_specs):
                meta = spec["meta"]
                if err or not dep_file:
                    unavailable_deps.append(
                        {
                            "name": meta["name"],
                            "reason": err or f"No {cfg.mc_version} {loader_name} build found",
                            "url": meta["url"],
                        }
                    )
                    continue

                # Queue any transitive dependencies required by this dependency.
                if dep_file.get("raw_deps"):
                    pending_raw.extend(dep_file["raw_deps"])

                if not dep_file.get("download_url"):
                    unavailable_deps.append(
                        {
                            "name": meta["name"],
                            "reason": "Direct API download disabled by author on CurseForge",
                            "url": dep_file["page_url"],
                        }
                    )
                else:
                    missing_deps.append(dep_file)

    return installed_deps, missing_deps, unavailable_deps


def install_files_batch(
    batch: list[dict[str, Any]],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
) -> None:
    """Download a batch of new files concurrently into `cfg.directory` with atomic swap & backup."""
    if not batch:
        return

    cfg.directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_dir = cfg.backup_root / f"{cfg.key}_install_overwrite_{timestamp}"
    backup_used = False

    def download_one(file_spec: dict[str, Any]) -> tuple[dict[str, Any], Path | None, str | None]:
        temp_path = cfg.directory / f"{file_spec['filename']}.part"
        try:
            download_file(
                file_spec["download_url"],
                temp_path,
                expected_hash=file_spec.get("hash_value"),
                hash_algo=file_spec.get("hash_algo"),
            )
            return file_spec, temp_path, None
        except Exception as err:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            return file_spec, None, str(err)

    print()
    workers = min(DOWNLOAD_WORKERS, len(batch))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(download_one, spec) for spec in batch]
        for idx, fut in enumerate(as_completed(futures), start=1):
            spec, temp_path, err = fut.result()
            platform = spec["platform"]
            platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"

            if err or not temp_path:
                print(
                    f"  [{idx}/{len(batch)}] {c(spec['name'], Color.BOLD)} "
                    f"{c('FAILED ✗', Color.RED, Color.BOLD)}  {c(err or 'Unknown error', Color.GRAY)}"
                )
                continue

            dest_path = cfg.directory / spec["filename"]
            try:
                if dest_path.exists():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dest_path), str(backup_dir / dest_path.name))
                    backup_used = True

                os.replace(str(temp_path), str(dest_path))

                # Register newly installed item in memory so local search/delete see it immediately.
                new_entry = build_item_entry(dest_path, cfg, compute_hashes=False)
                if is_generic_version(new_entry["installed_version"]):
                    new_entry["installed_version"] = spec["version_label"]
                new_entry["updated_via"] = f"Installed ({platform_label})"

                platform_record = {
                    "status": "up_to_date",
                    "installed_compat": True,
                    "latest_version": spec["version_label"],
                    "release_type": spec["release_type"],
                    "url": spec["page_url"],
                }
                if platform == "modrinth":
                    platform_record["project_id"] = spec["project_id"]
                    new_entry["modrinth"] = platform_record
                else:
                    platform_record["mod_id"] = spec["project_id"]
                    new_entry["curseforge"] = platform_record

                items[:] = [m for m in items if m["path"] != dest_path]
                items.append(new_entry)

                print(
                    f"  [{idx}/{len(batch)}] {c(spec['name'], Color.GREEN, Color.BOLD)}  "
                    f"{c('INSTALLED ✓', Color.GREEN, Color.BOLD)}  "
                    f"{c('(' + spec['filename'] + ')', Color.DIM)}"
                )
            except Exception as fs_err:
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)
                print(
                    f"  [{idx}/{len(batch)}] {c(spec['name'], Color.BOLD)} "
                    f"{c('FAILED ✗', Color.RED, Color.BOLD)}  {c(str(fs_err), Color.GRAY)}"
                )

    if backup_used:
        print(c(f"  Overwritten files backed up to: {backup_dir}", Color.GRAY))
    print()


def install_search_result(
    result: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
) -> None:
    """Preview release info and dependencies for a search hit, then install if confirmed."""
    platform = result["platform"]
    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    accent = Color.GREEN if platform == "modrinth" else Color.MAGENTA
    ignore_ver = bool(result.get("ignore_version"))

    ver_desc = "latest" if ignore_ver else f"MC {cfg.mc_version}"
    extra = " & checking dependencies" if cfg.check_dependencies else ""
    print(
        c(
            f"\n  Fetching {ver_desc} {cfg.singular.lower()} file{extra} "
            f"for {result['name']} on {platform_label}...",
            Color.CYAN,
        )
    )

    try:
        file_info = fetch_latest_install_file(
            platform,
            result["id"],
            result["name"],
            result["url"],
            cfg,
            ignore_version=ignore_ver,
        )
    except RuntimeError as err:
        print(c(f"  [!] Failed to fetch release info: {err}\n", Color.RED))
        return

    if not file_info:
        print(
            c(
                f"  [!] No downloadable {cfg.singular.lower()} file found for {result['name']}.\n",
                Color.RED,
            )
        )
        return

    installed_deps, missing_deps, unavailable_deps = resolve_required_dependencies(
        file_info, items, cfg
    )

    badge = format_release_badge(file_info["release_type"])
    print(
        f"  {cfg.singular:<9}: {c(result['name'], accent, Color.BOLD)} "
        f"by {c(result['author'], Color.GRAY)}"
    )
    print(f"  Version  : {c(file_info['version_label'], accent)} {badge}")
    if ignore_ver and file_info.get("game_versions"):
        gv_preview = ", ".join(str(v) for v in file_info["game_versions"][:6])
        print(f"  Tagged MC: {c(gv_preview, Color.YELLOW)}")
    print(f"  File     : {c(file_info['filename'], Color.BOLD)}")
    print(f"  Folder   : {c(str(cfg.directory), Color.GRAY)}")
    print(f"  Page     : {c(file_info['page_url'], Color.BLUE)}")

    if cfg.check_dependencies:
        total_deps = len(installed_deps) + len(missing_deps) + len(unavailable_deps)
        if total_deps:
            print(f"\n  {c(f'Required Dependencies ({total_deps}):', Color.BOLD)}")
            for dep in installed_deps:
                local = dep["local_item"]
                print(
                    f"    {c('✓', Color.CYAN, Color.BOLD)} {c(dep['name'], Color.CYAN)}  "
                    f"{c('already installed (' + local['installed_version'] + ')', Color.GRAY)}"
                )
            for dep in missing_deps:
                dep_badge = format_release_badge(dep["release_type"])
                print(
                    f"    {c('+', Color.GREEN, Color.BOLD)} {c(dep['name'], Color.GREEN, Color.BOLD)}  "
                    f"{c(dep['version_label'], Color.GREEN)} {dep_badge}  "
                    f"{c('MISSING — will install automatically', Color.YELLOW)}"
                )
            for dep in unavailable_deps:
                print(
                    f"    {c('!', Color.RED, Color.BOLD)} {c(dep['name'], Color.RED, Color.BOLD)}  "
                    f"{c(dep['reason'], Color.GRAY)}"
                )
                print(f"        {c(dep['url'], Color.BLUE)}")
        else:
            print(f"  Deps     : {c('None required', Color.GRAY)}")

    if not file_info["download_url"]:
        print(
            c(
                "\n  [!] Direct API download is disabled by the author on CurseForge.",
                Color.YELLOW,
                Color.BOLD,
            )
        )
        print(f"      Download manually here: {c(file_info['page_url'], Color.BLUE)}\n")
        return

    dest_path = cfg.directory / file_info["filename"]
    if dest_path.exists():
        print(
            c(
                f"\n  [!] {dest_path.name} already exists in {cfg.directory.name}{os.sep} (will back up first).",
                Color.YELLOW,
            )
        )

    try:
        if missing_deps:
            dep_word = "dependency" if len(missing_deps) == 1 else "dependencies"
            prompt = (
                f"\n  Install {result['name']} + {len(missing_deps)} missing {dep_word}? "
                f"(y = install all / o = {cfg.singular.lower()} only / n = cancel): "
            )
        else:
            prompt = (
                f"\n  Download and install {result['name']} into {cfg.directory.name}{os.sep}? (y/n): "
            )
        confirm = input(c(prompt, Color.BOLD)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return

    if confirm in ("y", "yes"):
        install_files_batch([file_info] + missing_deps, items, cfg)
    elif confirm in ("o", "only") and missing_deps:
        install_files_batch([file_info], items, cfg)
    else:
        print(c("  Cancelled.\n", Color.GRAY))


def run_catalog_search(
    query: str,
    cfg: ContentConfig,
    ignore_version: bool = False,
) -> list[dict[str, Any]]:
    """Query Modrinth and CurseForge catalogs concurrently for one category."""
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mr = pool.submit(search_modrinth_catalog, query, cfg, 6, ignore_version)
        fut_cf = (
            pool.submit(search_curseforge_catalog, query, cfg, CURSEFORGE_API_KEY, 6, ignore_version)
            if CURSEFORGE_API_KEY
            else None
        )

        try:
            results.extend(fut_mr.result())
        except RuntimeError as err:
            print(c(f"  [!] Modrinth search failed: {err}", Color.RED))

        if fut_cf:
            try:
                results.extend(fut_cf.result())
            except RuntimeError as err:
                print(c(f"  [!] CurseForge search failed: {err}", Color.RED))
        else:
            print(
                c(
                    "  [!] Skipping CurseForge search (no API key — get one at https://console.curseforge.com/).",
                    Color.YELLOW,
                )
            )

    return results


def search_and_install_category(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Interactive catalog search & direct downloader locked to `cfg`'s category."""
    items: list[dict[str, Any]] = cat_state["items"]
    scope_desc = (
        f"MC {cfg.mc_version} • {cfg.modrinth_loaders[0].upper()}"
        if cfg.key == "mods"
        else f"MC {cfg.mc_version}"
    )

    print("\n" + c("═" * 68, Color.BLUE, Color.BOLD))
    print(
        c(
            f"  SEARCH & DOWNLOAD NEW {cfg.label.upper()} ({scope_desc})",
            Color.BLUE,
            Color.BOLD,
        )
    )
    print(c(f"  Install folder: {cfg.directory}", Color.GRAY))
    print(c("═" * 68, Color.BLUE, Color.BOLD))

    while True:
        try:
            query = input(
                c(
                    f"  Enter {cfg.singular.lower()} name to search Modrinth & CurseForge (Enter to go back): ",
                    Color.BOLD,
                )
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not query:
            print()
            return

        print(c(f"\n  Searching {cfg.label} on Modrinth & CurseForge for \"{query}\"...", Color.CYAN))
        results = run_catalog_search(query, cfg, ignore_version=False)
        used_fallback = False

        # Resource packs & shaders often work across minor versions even without an explicit tag.
        if not results and cfg.allow_version_fallback:
            print(
                c(
                    f"  No {cfg.label.lower()} explicitly tagged for MC {cfg.mc_version} matched \"{query}\".",
                    Color.YELLOW,
                )
            )
            try:
                fb = input(
                    c("  Search across all Minecraft versions instead? (y/n): ", Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if fb in ("y", "yes"):
                used_fallback = True
                results = run_catalog_search(query, cfg, ignore_version=True)

        if not results:
            print(c(f"  No {cfg.label.lower()} found matching \"{query}\".\n", Color.YELLOW))
            continue

        subtitle = (
            f"{cfg.label} only • all MC versions"
            if used_fallback
            else f"{cfg.label} only • MC {cfg.mc_version}"
        )
        print_section_header(
            f"{cfg.label.upper()} RESULTS FOR \"{query}\"",
            len(results),
            Color.BLUE,
            subtitle,
        )

        for idx, res in enumerate(results, start=1):
            is_mr = res["platform"] == "modrinth"
            plat_badge = (
                c("[Modrinth]", Color.GREEN, Color.BOLD)
                if is_mr
                else c("[CurseForge]", Color.MAGENTA, Color.BOLD)
            )
            already_installed = (
                find_installed_item(
                    items, res["platform"], project_id=res["id"], slug=res["slug"], title=res["name"]
                )
                is not None
            )
            inst_badge = f" {c('[INSTALLED]', Color.CYAN, Color.BOLD)}" if already_installed else ""
            dl_str = format_downloads(res["downloads"])

            print(
                f"  {c(f'[{idx:>2}]', Color.BOLD)} {plat_badge} "
                f"{c(res['name'], Color.BOLD)}{inst_badge}  "
                f"{c('by ' + res['author'] + ' • ' + dl_str + ' downloads', Color.GRAY)}"
            )
            if res["summary"]:
                print(f"       {c(truncate(res['summary'], 74), Color.DIM)}")

        print()
        while True:
            try:
                pick = input(
                    c(
                        f"  Pick a number (1-{len(results)}) to download, 's' to search again, or Enter to go back: ",
                        Color.BOLD,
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
                break
            if pick.isdigit() and 1 <= int(pick) <= len(results):
                install_search_result(results[int(pick) - 1], items, cfg)
            else:
                print(
                    c(
                        f"  Invalid selection. Enter 1-{len(results)}, 's', or press Enter.",
                        Color.YELLOW,
                    )
                )


# ==============================================================================
# FEATURE: AUTO-UPDATER (PARALLEL DOWNLOADS, PER CATEGORY)
# ==============================================================================
def update_items_from_platform(
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    platform: str,
) -> None:
    """
    Download all available updates for `cfg` from the chosen platform ('modrinth' or 'curseforge').
    Old files are moved to a timestamped subfolder inside MCM_BACKUPS before replacement.
    """
    if not cat_state["checked"]:
        run_update_check(cfg, cat_state)

    items: list[dict[str, Any]] = cat_state["items"]
    if not items:
        return

    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    other_platform = "curseforge" if platform == "modrinth" else "modrinth"
    other_label = "CurseForge" if platform == "modrinth" else "Modrinth"
    accent = Color.GREEN if platform == "modrinth" else Color.MAGENTA

    to_update = sorted(
        (m for m in items if has_platform_update(m[platform])),
        key=lambda m: m["name"].lower(),
    )
    already_latest: list[dict[str, Any]] = []
    no_dev_update: list[dict[str, Any]] = []
    other_platform_only: list[dict[str, Any]] = []
    failed_or_manual: list[tuple[dict[str, Any], str, str]] = []
    updated_ok: list[tuple[dict[str, Any], str]] = []

    print("\n" + c("═" * 68, accent, Color.BOLD))
    print(
        c(
            f"  UPDATING {cfg.label.upper()} WITH {platform_label.upper()} (MC {cfg.mc_version})",
            accent,
            Color.BOLD,
        )
    )
    print(c("═" * 68, accent, Color.BOLD))

    backup_dir: Path | None = None
    if to_update:
        cfg.directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_dir = cfg.backup_root / f"{cfg.key}_{platform}_{timestamp}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        print(c(f"  Old files will be backed up to: {backup_dir}\n", Color.GRAY))

        download_queue: list[tuple[dict[str, Any], str, str]] = []
        default_ext = cfg.extensions[0]
        for item in to_update:
            info = item[platform]
            dl_url = info.get("download_url")
            dl_filename = Path(info.get("download_filename") or f"{item['name']}{default_ext}").name
            if not dl_url:
                badge = format_release_badge(info["release_type"])
                print(
                    f"  [!] {c(item['name'], Color.BOLD)} "
                    f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                    f"{c('MANUAL DOWNLOAD REQUIRED', Color.YELLOW, Color.BOLD)}"
                )
                failed_or_manual.append(
                    (
                        item,
                        "Third-party downloads disabled by author on CurseForge",
                        info["url"],
                    )
                )
            else:
                download_queue.append((item, dl_url, dl_filename))

        def download_task(
            task: tuple[dict[str, Any], str, str],
        ) -> tuple[dict[str, Any], Path | None, Path, str | None]:
            item, dl_url, dl_filename = task
            info = item[platform]
            dest_path = cfg.directory / dl_filename
            temp_path = cfg.directory / f"{dl_filename}.part"
            try:
                download_file(
                    dl_url,
                    temp_path,
                    expected_hash=info.get("hash_value"),
                    hash_algo=info.get("hash_algo"),
                )
                return item, temp_path, dest_path, None
            except Exception as err:
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)
                return item, None, dest_path, str(err)

        if download_queue:
            total_dl = len(download_queue)
            workers = min(DOWNLOAD_WORKERS, total_dl)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(download_task, task) for task in download_queue]
                for idx, fut in enumerate(as_completed(futures), start=1):
                    item, temp_path, dest_path, err = fut.result()
                    info = item[platform]
                    badge = format_release_badge(info["release_type"])

                    if err or not temp_path:
                        print(
                            f"  [{idx}/{total_dl}] {c(item['name'], Color.BOLD)} "
                            f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                            f"{c('FAILED ✗', Color.RED, Color.BOLD)}"
                        )
                        failed_or_manual.append((item, err or "Download failed", info["url"]))
                        continue

                    try:
                        old_path: Path = item["path"]
                        if old_path.exists():
                            shutil.move(str(old_path), str(backup_dir / old_path.name))

                        os.replace(str(temp_path), str(dest_path))

                        new_name, new_id, new_ver, new_provides = read_item_metadata(dest_path, cfg)
                        if is_generic_version(new_ver):
                            new_ver = info["latest_version"]

                        # Refresh in-memory state so chaining Modrinth -> CurseForge avoids duplicates.
                        item["path"] = dest_path
                        item["filename"] = dest_path.name
                        item["name"] = new_name
                        item["item_id"] = new_id
                        item["provides"] = new_provides
                        item["installed_version"] = new_ver
                        item["sha512"] = None
                        item["cf_fingerprint"] = None
                        item["updated_via"] = platform_label
                        info["status"] = "up_to_date"
                        info["installed_compat"] = True
                        if item[other_platform]:
                            item[other_platform]["status"] = "up_to_date"
                            item[other_platform]["installed_compat"] = True

                        print(
                            f"  [{idx}/{total_dl}] {c(item['name'], Color.BOLD)} "
                            f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                            f"{c('UPDATED ✓', Color.GREEN, Color.BOLD)}"
                        )
                        updated_ok.append((item, info["latest_version"]))
                    except Exception as fs_err:
                        if temp_path.exists():
                            temp_path.unlink(missing_ok=True)
                        print(
                            f"  [{idx}/{total_dl}] {c(item['name'], Color.BOLD)} ... "
                            f"{c('FAILED ✗', Color.RED, Color.BOLD)}"
                        )
                        failed_or_manual.append((item, str(fs_err), info["url"]))
    else:
        print(
            c(
                f"  No downloadable {cfg.mc_version} {cfg.label.lower()} updates found on {platform_label}.",
                Color.YELLOW,
            )
        )

    # Classify all remaining items for the post-update summary.
    updated_ids = {id(m) for m, _ in updated_ok}
    failed_ids = {id(m) for m, _, _ in failed_or_manual}

    for item in sorted(items, key=lambda m: m["name"].lower()):
        if id(item) in updated_ids or id(item) in failed_ids:
            continue

        plat_info = item[platform]
        other_info = item[other_platform]

        if (plat_info and plat_info["status"] == "up_to_date") or (
            other_info and other_info["status"] == "up_to_date"
        ):
            already_latest.append(item)
        elif has_platform_update(other_info):
            other_platform_only.append(item)
        else:
            no_dev_update.append(item)

    print_section_header(
        f"UPDATED {cfg.label.upper()} VIA {platform_label.upper()}",
        len(updated_ok),
        Color.GREEN,
        f"Saved to {cfg.directory.name}{os.sep}",
    )
    if not updated_ok:
        print(c("  (none)", Color.GRAY))
    else:
        for item, new_ver in sorted(updated_ok, key=lambda x: x[0]["name"].lower()):
            print(
                f"  ✓ {c(item['name'], Color.GREEN, Color.BOLD)}  "
                f"{c('-> ' + new_ver, Color.GRAY)}  {c('(' + item['filename'] + ')', Color.DIM)}"
            )

    if failed_or_manual:
        print_section_header(
            "SKIPPED / MANUAL DOWNLOAD NEEDED",
            len(failed_or_manual),
            Color.YELLOW,
            "Download these in your browser",
        )
        for item, reason, url in failed_or_manual:
            print(f"  ! {c(item['name'], Color.YELLOW, Color.BOLD)}  {c(reason, Color.GRAY)}")
            print(f"      {c(url, Color.BLUE)}")

    if other_platform_only:
        print_section_header(
            f"AVAILABLE ON {other_label.upper()} INSTEAD",
            len(other_platform_only),
            Color.YELLOW,
            f"Not on {platform_label} — run the {other_label} update option",
        )
        for item in other_platform_only:
            other_info = item[other_platform]
            print(
                f"  → {c(item['name'], Color.YELLOW, Color.BOLD)}  "
                f"{c(other_info['latest_version'], Color.GRAY)}  "
                f"{c(other_info['url'], Color.BLUE)}"
            )

    print_section_header(
        f"NO {cfg.mc_version} UPDATES RELEASED YET BY THE DEV",
        len(no_dev_update),
        Color.RED,
        f"Remaining {cfg.label.lower()} waiting for a developer release",
    )
    if not no_dev_update:
        print(c(f"  (none — all {cfg.label.lower()} are ready!)", Color.GREEN))
    else:
        for item in no_dev_update:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            note = (
                c(links[0], Color.GRAY)
                if links
                else c("(not listed on Modrinth/CurseForge)", Color.DIM)
            )
            print(
                f"  ✗ {c(item['name'], Color.RED, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}  {note}"
            )

    if already_latest:
        print_section_header(
            f"ALREADY UP TO DATE FOR {cfg.mc_version}",
            len(already_latest),
            Color.CYAN,
            "No update needed",
        )
        for item in already_latest:
            tag = (
                c(f" [updated via {item['updated_via']}]", Color.DIM)
                if item["updated_via"]
                else ""
            )
            print(
                f"  ✓ {c(item['name'], Color.CYAN, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}{tag}"
            )

    # Clean up the timestamped backup directory if no files ended up being moved.
    if backup_dir and backup_dir.exists() and not any(backup_dir.iterdir()):
        backup_dir.rmdir()

    print()


# ==============================================================================
# INTERACTIVE MENUS (MAIN HUB -> DEDICATED CATEGORY WORKSPACES)
# ==============================================================================
def ensure_category_loaded(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Lazily read lightweight metadata for a category the first time its menu is opened."""
    if not cat_state["loaded"]:
        cat_state["items"] = scan_local_items(cfg, compute_hashes=False)
        cat_state["loaded"] = True


def run_category_menu(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Display the dedicated workspace menu for a single content category."""
    ensure_category_loaded(cfg, cat_state)

    while True:
        items: list[dict[str, Any]] = cat_state["items"]
        checked: bool = cat_state["checked"]

        if checked:
            mr_count = sum(1 for m in items if has_platform_update(m["modrinth"]))
            cf_count = sum(1 for m in items if has_platform_update(m["curseforge"]))
            mr_badge = (
                c(f"{mr_count} available", Color.GREEN, Color.BOLD)
                if mr_count
                else c("0 available", Color.GRAY)
            )
            if not CURSEFORGE_API_KEY:
                cf_badge = c("API key not set", Color.RED)
            elif cf_count:
                cf_badge = c(f"{cf_count} available", Color.MAGENTA, Color.BOLD)
            else:
                cf_badge = c("0 available", Color.GRAY)
            check_badge = c("re-scan & refresh", Color.GRAY)
        else:
            mr_badge = c("checks updates first", Color.GRAY)
            cf_badge = (
                c("API key not set", Color.RED)
                if not CURSEFORGE_API_KEY
                else c("checks updates first", Color.GRAY)
            )
            check_badge = c("Modrinth + CurseForge", Color.YELLOW)

        print(c("─" * 68, cfg.accent_color))
        print(
            c(
                f"  {cfg.label.upper()} MANAGER  (MC {cfg.mc_version} • {cfg.directory.name}{os.sep})",
                cfg.accent_color,
                Color.BOLD,
            )
        )
        print(c("─" * 68, cfg.accent_color))
        print(
            f"  {c('[1]', Color.YELLOW, Color.BOLD)} "
            f"Check for {c('Updates', Color.YELLOW, Color.BOLD)}                  ({check_badge})"
        )
        print(
            f"  {c('[2]', Color.GREEN, Color.BOLD)} "
            f"Update with {c('Modrinth', Color.GREEN, Color.BOLD)}               ({mr_badge})"
        )
        print(
            f"  {c('[3]', Color.MAGENTA, Color.BOLD)} "
            f"Update with {c('CurseForge', Color.MAGENTA, Color.BOLD)}             ({cf_badge})"
        )
        print(
            f"  {c('[4]', Color.CYAN, Color.BOLD)} "
            f"Search Local {c(f'{cfg.label:<22}', Color.CYAN, Color.BOLD)} ({c(f'{len(items)} installed', Color.GRAY)})"
        )
        print(
            f"  {c('[5]', Color.BLUE, Color.BOLD)} "
            f"Download New {c(f'{cfg.label:<22}', Color.BLUE, Color.BOLD)} ({c(f'{cfg.label} only • {cfg.mc_version}', Color.GRAY)})"
        )
        print(
            f"  {c('[6]', Color.RED, Color.BOLD)} "
            f"Delete Local {c(f'{cfg.label:<22}', Color.RED, Color.BOLD)} ({c(f'{len(items)} installed', Color.GRAY)})"
        )
        print(f"  {c('[7]', Color.GRAY, Color.BOLD)} Back to Main Menu")
        print()

        try:
            choice = input(c("  Select an option (1-7): ", Color.BOLD)).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if choice == "1":
            run_update_check(cfg, cat_state)
        elif choice == "2":
            update_items_from_platform(cfg, cat_state, "modrinth")
        elif choice == "3":
            if not CURSEFORGE_API_KEY:
                print(
                    c(
                        "\n  [!] CurseForge API key is missing. Get a free key at "
                        "https://console.curseforge.com/ and add it to CURSEFORGE_API_KEY.\n",
                        Color.RED,
                        Color.BOLD,
                    )
                )
                continue
            update_items_from_platform(cfg, cat_state, "curseforge")
        elif choice == "4":
            search_installed_items(cfg, cat_state)
        elif choice == "5":
            search_and_install_category(cfg, cat_state)
        elif choice == "6":
            delete_installed_items(cfg, cat_state)
        elif choice == "7":
            print()
            return
        else:
            print(c("\n  Invalid choice. Please enter 1-7.\n", Color.YELLOW))


def run_main_menu(settings: AppSettings) -> None:
    """Top-level hub for selecting between Mods, Resource Packs, Data Packs, and Shaders."""
    states: dict[str, dict[str, Any]] = {
        cfg.key: {"items": [], "loaded": False, "checked": False}
        for cfg in settings.content_types
    }

    while True:
        print("\n" + c("═" * 68, Color.CYAN, Color.BOLD))
        print(
            c(
                f"  MINECRAFT {settings.mc_version} ({settings.modrinth_loader.upper()}) CONTENT MANAGER",
                Color.CYAN,
                Color.BOLD,
            )
        )
        print(c(f"  Root: {settings.minecraft_dir}", Color.GRAY))
        print(c(f"  Backups: {settings.backup_root.name}{os.sep}", Color.GRAY))
        print(c("═" * 68, Color.CYAN, Color.BOLD))

        for idx, cfg in enumerate(settings.content_types, start=1):
            st = states[cfg.key]
            count = len(st["items"]) if st["loaded"] else count_local_files(cfg)
            if st["checked"]:
                upd = sum(
                    1
                    for m in st["items"]
                    if has_platform_update(m["modrinth"]) or has_platform_update(m["curseforge"])
                )
                extra = (
                    f"  •  {c(f'{upd} update(s)', Color.GREEN, Color.BOLD)}"
                    if upd
                    else f"  •  {c('checked', Color.CYAN)}"
                )
            else:
                extra = ""

            folder_note = (
                c(f"{cfg.directory.name}{os.sep}", Color.DIM)
                if cfg.directory.exists()
                else c(f"{cfg.directory.name}{os.sep} (new)", Color.YELLOW)
            )
            print(
                f"  {c(f'[{idx}]', cfg.accent_color, Color.BOLD)} "
                f"{c(f'{cfg.label:<15}', cfg.accent_color, Color.BOLD)} "
                f"({c(f'{count:>2} local', Color.GRAY)})  {folder_note}{extra}"
            )

        print(f"  {c('[5]', Color.RED, Color.BOLD)} Exit")
        print()

        try:
            choice = input(c("  Select a category (1-5): ", Color.BOLD)).strip()
        except (KeyboardInterrupt, EOFError):
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            return

        if choice in ("1", "2", "3", "4"):
            cfg = settings.content_types[int(choice) - 1]
            print()
            run_category_menu(cfg, states[cfg.key])
        elif choice == "5":
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            return
        else:
            print(c("\n  Invalid choice. Please enter 1, 2, 3, 4, or 5.", Color.YELLOW))


# ==============================================================================
# ENTRY POINT
# ==============================================================================
def main() -> None:
    enable_windows_ansi()
    settings = resolve_startup_settings()
    run_main_menu(settings)


if __name__ == "__main__":
    main()