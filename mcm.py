"""
Minecraft Content Manager (MCM) — Modrinth + CurseForge CLI
===========================================================
A zero-dependency Python 3.10+ command-line manager for Minecraft:
  - Mods (.jar)                — Fabric, NeoForge, Forge, Quilt + dependency resolution
  - Resource Packs (.zip/dir)  — with version fallback search & pack_format metadata
  - Data Packs (.zip/dir)      — per-world saves discovery + global pack folder support
  - Shader Packs (.zip/dir)    — Iris, OptiFine, Canvas, Vanilla + version fallback search

Features:
  - Auto-detects your `.minecraft` folder on Windows, macOS, and Linux
  - Discovers Minecraft worlds under `saves/` for per-world Data Pack management
  - Reads `fabric.mod.json`, `quilt.mod.json`, `META-INF/neoforge.mods.toml`,
    `META-INF/mods.toml` (including multi-mod JARs), and `pack.mcmeta`
  - Exact file matching via streaming SHA-512 (Modrinth) and MurmurHash2 (CurseForge)
  - Batch-chunked API requests, parallel lookups, and multi-threaded downloads
  - Integrity-checked downloads (hash + Content-Length + ZIP/JAR archive validation)
  - Transactional batch installs & atomic updates with automatic backup rollback
  - Collision-safe timestamped backups inside `MCM_BACKUPS`
  - Release-channel preference (`release`, `beta`, `alpha`)
  - Safe ANSI color & Unicode handling on Windows, macOS, Linux, and redirected output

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
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

# ==============================================================================
# CONFIGURATION
# ==============================================================================
# SIDENOTE (Target Minecraft Version):
#   Set this to your Minecraft version string (e.g., "1.21.4", "1.20.1", "26.3").
#   Leave as None to be prompted automatically when you launch the script.
TARGET_MC_VERSION: str | None = None

# SIDENOTE (Modrinth Mod Loader):
#   Set this to your mod loader: "fabric", "neoforge", "forge", or "quilt".
#   Leave as None to be prompted automatically when you launch the script
#   (you can also skip loader selection if you only manage packs/shaders).
MODRINTH_LOADER: str | None = None

# SIDENOTE (CurseForge Mod Loader ID):
#   Valid IDs: 1 = Forge, 4 = Fabric, 5 = Quilt, 6 = NeoForge.
#   Leave as None to auto-match MODRINTH_LOADER (or be prompted on launch).
CURSEFORGE_LOADER_ID: int | None = None

# SIDENOTE (Release Channel Preference):
#   "release" = stable releases only (recommended)
#   "beta"    = releases and betas
#   "alpha"   = releases, betas, and alphas
RELEASE_CHANNEL: str = "release"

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
#   (e.g., r"C:\...\saves\MyWorld\datapacks"), paste that path below.
CUSTOM_MINECRAFT_DIR: str | None = None
CUSTOM_DATAPACKS_DIR: str | None = None

# Backup folder created inside your `.minecraft` directory for replaced / safe-deleted files.
BACKUP_FOLDER_NAME = "MCM_BACKUPS"

# Concurrency limits (kept moderate to stay polite to public API rate limits).
SCAN_WORKERS = 4      # Parallel local disk & hashing threads
NET_WORKERS = 8       # Parallel API metadata/file-list threads
DOWNLOAD_WORKERS = 6  # Parallel file download threads

# Batch / pagination sizes to avoid URL-length or API payload limits.
MODRINTH_HASH_CHUNK = 100
MODRINTH_ID_CHUNK = 50
CF_FINGERPRINT_CHUNK = 100
CF_MOD_ID_CHUNK = 50
SEARCH_PAGE_SIZE = 8

# Streaming buffer size (1 MiB) so huge packs don't spike memory usage.
HASH_CHUNK_BYTES = 1024 * 1024
CF_IN_MEMORY_LIMIT = 8 * 1024 * 1024

USER_AGENT = "MinecraftContentManager/1.1 (https://github.com/NotImamul/MCM-Tool)"
LOADER_TO_CF_ID: dict[str, int] = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_ID_TO_LOADER: dict[int, str] = {v: k for k, v in LOADER_TO_CF_ID.items()}
CF_RELEASE_TYPES: dict[int, str] = {1: "release", 2: "beta", 3: "alpha"}
CF_HASH_ALGOS: dict[int, str] = {1: "sha1", 2: "md5"}
CHANNEL_ALLOWED_TYPES: dict[str, tuple[str, ...]] = {
    "release": ("release",),
    "beta": ("release", "beta"),
    "alpha": ("release", "beta", "alpha"),
}
SHADER_MODRINTH_LOADERS: tuple[str, ...] = ("iris", "optifine", "canvas", "vanilla")
MC_VERSION_RE = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)?(?:[-_.]?(?:pre|rc|snapshot)[-_.]?\d+)?|\d{2}w\d{2}[a-z])$",
    re.IGNORECASE,
)
_WINDOWS_BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_INVALID_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


# ==============================================================================
# TERMINAL COLORS, ENCODING & DISPLAY HELPERS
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


_USE_COLOR = False
_USE_UNICODE = True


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
    allow_directories: bool = False
    release_channel: str = "release"


@dataclass
class AppSettings:
    """Resolved runtime settings for the current session."""

    minecraft_dir: Path
    backup_root: Path
    mc_version: str
    modrinth_loader: str | None
    curseforge_loader_id: int | None
    release_channel: str
    content_types: list[ContentConfig]
    datapack_targets: list[tuple[str, Path]]


def enable_windows_ansi() -> bool:
    """Enable virtual terminal processing on Windows so ANSI colors render cleanly."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle in (0, -1):
            return False
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                return True
    except Exception:
        pass
    return bool(os.environ.get("WT_SESSION") or os.environ.get("ANSICON"))


def init_terminal() -> None:
    """Detect whether ANSI color codes and Unicode box/glyph symbols are safe to emit."""
    global _USE_COLOR, _USE_UNICODE

    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    no_color = os.environ.get("NO_COLOR") is not None
    is_dumb = os.environ.get("TERM", "").lower() == "dumb"
    ansi_ok = enable_windows_ansi()
    _USE_COLOR = is_tty and not no_color and not is_dumb and ansi_ok

    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "═─●✓✗█░•→".encode(enc)
        _USE_UNICODE = True
    except (LookupError, UnicodeEncodeError):
        _USE_UNICODE = False


def g(unicode_text: str, ascii_fallback: str) -> str:
    """Return Unicode glyph when stdout encoding supports it, else ASCII fallback."""
    return unicode_text if _USE_UNICODE else ascii_fallback


def term_width(default: int = 68) -> int:
    """Return a sensible border width clamped to the current terminal."""
    try:
        cols = shutil.get_terminal_size((default, 24)).columns
    except Exception:
        cols = default
    return max(40, min(cols, 88))


def rule(heavy: bool = False) -> str:
    """Build a terminal-width horizontal divider line."""
    ch = g("═", "=") if heavy else g("─", "-")
    return ch * term_width()


def c(text: str, *styles: str) -> str:
    """Wrap text in one or more ANSI style codes when color output is enabled."""
    s = str(text)
    if not _USE_COLOR or not styles:
        return s
    return "".join(styles) + s + Color.RESET


def format_release_badge(release_type: str) -> str:
    """Return a color-coded [RELEASE] / [BETA] / [ALPHA] badge."""
    rt = (release_type or "release").lower()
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
    return cleaned[: max(1, max_len - 3)].rstrip() + "..."


def normalize_id(value: str) -> str:
    """
    Canonicalize project IDs and slugs while keeping word separators distinct.
    `fabric_api` and `fabric-api` match; `abc-def` and `abcdef` stay distinct.
    """
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return cleaned


def parse_positive_int(token: str, max_digits: int = 9) -> int | None:
    """Safely parse a bounded ASCII positive integer without Unicode or overflow crashes."""
    if not token or len(token) > max_digits:
        return None
    if not (token.isascii() and token.isdigit()):
        return None
    val = int(token)
    return val if val >= 1 else None


def sanitize_filename(filename: str, fallback: str = "download.bin") -> str:
    """Strip directory components and unsafe characters from a remote/backup filename."""
    base = Path((filename or "").replace("\\", "/")).name
    base = _WINDOWS_BAD_CHARS_RE.sub("_", base).strip(" .")
    if not base or base in (".", ".."):
        return fallback
    return base


def same_path(a: Path, b: Path) -> bool:
    """Compare two filesystem paths safely, respecting Windows case-insensitivity."""
    try:
        ra = os.path.normcase(str(a.resolve()))
        rb = os.path.normcase(str(b.resolve()))
    except OSError:
        ra = os.path.normcase(os.path.abspath(str(a)))
        rb = os.path.normcase(os.path.abspath(str(b)))
    return ra == rb


def chunked(seq: list[Any], size: int) -> list[list[Any]]:
    """Split a list into non-empty chunks of at most `size` elements."""
    if size <= 0:
        return [seq] if seq else []
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def get_allowed_release_types(channel: str) -> tuple[str, ...]:
    """Map a release channel name to allowed Modrinth/CurseForge release types."""
    return CHANNEL_ALLOWED_TYPES.get((channel or "release").lower(), ("release",))


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime if valid."""
    if not value:
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def print_section_header(title: str, count: int, color: str, subtitle: str = "") -> None:
    """Print a styled horizontal rule section header."""
    bar = rule(heavy=False)
    sep = g("•", "|")
    print(f"\n{c(bar, color)}")
    line = f" {title} ({count})"
    if subtitle:
        line += f"  {c(f'{sep} {subtitle}', Color.DIM)}"
    print(c(line, color, Color.BOLD))
    print(c(bar, color))


# ==============================================================================
# AUTO-DETECTION, BACKUPS & STARTUP SETUP
# ==============================================================================
def create_unique_backup_dir(backup_root: Path, prefix: str) -> Path:
    """Create a collision-free timestamped directory inside `backup_root`."""
    backup_root.mkdir(parents=True, exist_ok=True)
    safe_prefix = sanitize_filename(prefix, "backup")
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
    base = f"{safe_prefix}_{timestamp}"
    for attempt in range(1, 10000):
        name = base if attempt == 1 else f"{base}_{attempt}"
        candidate = backup_root / name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise OSError(f"Could not create a unique backup folder inside {backup_root}")


def unique_backup_path(backup_dir: Path, filename: str) -> Path:
    """Allocate a non-colliding file/folder path inside `backup_dir`."""
    safe_name = sanitize_filename(filename, "backup_item")
    candidate = backup_dir / safe_name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for attempt in range(2, 10000):
        alt = backup_dir / f"{stem}_{attempt}{suffix}"
        if not alt.exists():
            return alt
    raise OSError(f"Could not allocate unique backup name for {safe_name}")


def cleanup_empty_dir(path: Path | None) -> None:
    """Remove an empty directory without failing an already-completed operation."""
    if not path:
        return
    try:
        if path.exists() and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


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


def discover_datapack_targets(minecraft_dir: Path) -> list[tuple[str, Path]]:
    """
    Discover available datapack directories:
      - Custom override (if set)
      - Modded global pack folders (`global_packs`, `all_datapacks`) before plain `datapacks`
      - Individual Minecraft worlds under `saves/<WorldName>/datapacks`
    """
    if CUSTOM_DATAPACKS_DIR:
        custom = Path(CUSTOM_DATAPACKS_DIR).expanduser()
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
) -> ContentConfig:
    """Construct the Mods category configuration."""
    effective_loader = modrinth_loader or "fabric"
    effective_cf = cf_loader_id if cf_loader_id is not None else LOADER_TO_CF_ID.get(effective_loader)
    return ContentConfig(
        key="mods",
        label="Mods",
        singular="Mod",
        directory=minecraft_dir / "mods",
        backup_root=backup_root,
        mc_version=mc_version,
        extensions=(".jar",),
        accent_color=Color.GREEN,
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
) -> list[ContentConfig]:
    """Construct the four isolated category definitions using resolved runtime settings."""
    dp_dir = datapacks_dir or resolve_datapacks_dir(minecraft_dir)

    return [
        build_mods_config(
            minecraft_dir, backup_root, mc_version, modrinth_loader, cf_loader_id, release_channel
        ),
        ContentConfig(
            key="resourcepacks",
            label="Resource Packs",
            singular="Resource Pack",
            directory=minecraft_dir / "resourcepacks",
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
            allow_directories=True,
            release_channel=release_channel,
        ),
        ContentConfig(
            key="datapacks",
            label="Data Packs",
            singular="Data Pack",
            directory=dp_dir,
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
            allow_directories=True,
            release_channel=release_channel,
        ),
        ContentConfig(
            key="shaderpacks",
            label="Shader Packs",
            singular="Shader Pack",
            directory=minecraft_dir / "shaderpacks",
            backup_root=backup_root,
            mc_version=mc_version,
            extensions=(".zip",),
            accent_color=Color.MAGENTA,
            modrinth_url_segment="shader",
            modrinth_search_facets=("project_type:shader",),
            modrinth_loaders=SHADER_MODRINTH_LOADERS,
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
        f"    {c('[1]', Color.GREEN, Color.BOLD)} Fabric   "
        f"{c('[2]', Color.YELLOW, Color.BOLD)} NeoForge   "
        f"{c('[3]', Color.BLUE, Color.BOLD)} Forge   "
        f"{c('[4]', Color.MAGENTA, Color.BOLD)} Quilt"
    )
    prompt = (
        "  Loader (1-4, or Enter to skip for packs/shaders only): "
        if allow_skip
        else "  Loader (1-4): "
    )
    while True:
        try:
            pick = input(c(prompt, Color.BOLD)).strip().lower()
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
        print(c(msg, Color.YELLOW))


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

    if loader and loader not in LOADER_TO_CF_ID:
        print(
            c(
                f"  [!] Unknown MODRINTH_LOADER '{loader}'. Expected: fabric, neoforge, forge, quilt.",
                Color.RED,
            )
        )
        loader = None
    if cf_loader_id is not None and cf_loader_id not in CF_ID_TO_LOADER:
        print(
            c(
                f"  [!] Unknown CURSEFORGE_LOADER_ID '{cf_loader_id}'. Expected: 1, 4, 5, or 6.",
                Color.RED,
            )
        )
        cf_loader_id = None

    # Reject contradictory loader configurations instead of downloading mixed-loader jars.
    if loader and cf_loader_id is not None and LOADER_TO_CF_ID[loader] != cf_loader_id:
        cf_name = CF_ID_TO_LOADER[cf_loader_id]
        print(
            c(
                f"  [!] Conflicting loader config: MODRINTH_LOADER='{loader}' "
                f"vs CURSEFORGE_LOADER_ID={cf_loader_id} ({cf_name}).",
                Color.RED,
                Color.BOLD,
            )
        )
        print(c("      Please choose one consistent loader for this session.", Color.YELLOW))
        loader, cf_loader_id = prompt_for_loader(allow_skip=allow_skip)
        return loader, cf_loader_id, True

    if loader and cf_loader_id is None:
        cf_loader_id = LOADER_TO_CF_ID[loader]
    elif not loader and cf_loader_id is not None:
        loader = CF_ID_TO_LOADER[cf_loader_id]

    if loader is None and cf_loader_id is None:
        loader, cf_loader_id = prompt_for_loader(allow_skip=allow_skip)
        return loader, cf_loader_id, True

    return loader, cf_loader_id, False


def resolve_release_channel(raw_channel: str | None) -> str:
    """Validate RELEASE_CHANNEL and fall back safely to 'release' if invalid."""
    ch = (raw_channel or "release").strip().lower()
    if ch not in CHANNEL_ALLOWED_TYPES:
        print(
            c(
                f"  [!] Unknown RELEASE_CHANNEL '{raw_channel}'. Using 'release'.",
                Color.YELLOW,
            )
        )
        return "release"
    return ch


def is_plausible_mc_version(version: str) -> bool:
    """Check whether a string resembles a Minecraft version (release, snapshot, pre, rc)."""
    return bool(MC_VERSION_RE.match((version or "").strip()))


def resolve_startup_settings() -> AppSettings:
    """
    Resolve Minecraft directory, version, mod loader, and release channel at launch.
    Prompts interactively when TARGET_MC_VERSION or loader settings are unset.
    """
    minecraft_dir = detect_minecraft_dir()
    backup_root = minecraft_dir / BACKUP_FOLDER_NAME
    release_channel = resolve_release_channel(RELEASE_CHANNEL)
    prompted = False

    # 1. Target Minecraft version
    mc_version = (TARGET_MC_VERSION or "").strip()
    if not mc_version:
        prompted = True
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print(c("  MINECRAFT CONTENT MANAGER — QUICK SETUP", Color.CYAN, Color.BOLD))
        print(c(f"  Detected Minecraft folder: {minecraft_dir}", Color.GRAY))
        print(c(rule(heavy=True), Color.CYAN, Color.BOLD))
        while not mc_version:
            try:
                candidate = input(
                    c("  Target Minecraft version (e.g. 1.21.4, 26.3): ", Color.BOLD)
                ).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                sys.exit(0)
            if not candidate:
                print(c("  Please enter a Minecraft version string.", Color.YELLOW))
                continue
            if not is_plausible_mc_version(candidate):
                print(
                    c(
                        f"  [!] '{candidate}' doesn't look like a standard Minecraft version.",
                        Color.YELLOW,
                    )
                )
                try:
                    confirm = input(
                        c(f"      Use '{candidate}' anyway? (y/n): ", Color.BOLD)
                    ).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    sys.exit(0)
                if confirm not in ("y", "yes"):
                    continue
            mc_version = candidate

    # 2. Mod loader (optional when user only manages packs/shaders)
    loader, cf_loader_id, loader_prompted = resolve_loader_config(
        MODRINTH_LOADER, CURSEFORGE_LOADER_ID, allow_skip=True
    )
    if loader_prompted:
        prompted = True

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

    datapack_targets = discover_datapack_targets(minecraft_dir)
    dp_dir = datapack_targets[0][1] if datapack_targets else (minecraft_dir / "datapacks")

    content_types = build_content_types(
        minecraft_dir, backup_root, mc_version, loader, cf_loader_id, release_channel, dp_dir
    )
    return AppSettings(
        minecraft_dir=minecraft_dir,
        backup_root=backup_root,
        mc_version=mc_version,
        modrinth_loader=loader,
        curseforge_loader_id=cf_loader_id,
        release_channel=release_channel,
        content_types=content_types,
        datapack_targets=datapack_targets,
    )


# ==============================================================================
# HTTP, DOWNLOAD, ARCHIVE VALIDATION & HASHING UTILITIES
# ==============================================================================
def safe_url(url: str) -> str:
    """
    Percent-encode unsafe characters in CDN download paths without decoding
    already-valid percent escapes (preserves `%2F`, `%2B`, `%20`, etc.).
    """
    parts = urllib.parse.urlsplit(url)
    normalized_path = _INVALID_PCT_RE.sub("%25", parts.path)
    encoded_path = urllib.parse.quote(
        normalized_path,
        safe="/:@!$&'()*+,;=-._~%",
    )
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, encoded_path, parts.query, parts.fragment)
    )


def http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> Any:
    """Send an HTTP request and parse its JSON response safely."""
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        text = raw.decode("utf-8")
        return json.loads(text)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} for {url}: {body[:200]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error for {url}: {e.reason}") from e
    except (TimeoutError, socket.timeout) as e:
        raise RuntimeError(f"Request timed out for {url}: {e}") from e
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RuntimeError(f"Invalid JSON response from {url}: {e}") from e
    except OSError as e:
        raise RuntimeError(f"Connection error for {url}: {e}") from e


def validate_archive_file(path: Path, verify_crc: bool = False) -> None:
    """Validate that a downloaded `.jar`/`.zip` file is a readable, non-corrupt archive."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if not names:
                raise RuntimeError("Downloaded archive is empty")
            if verify_crc:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise RuntimeError(f"Corrupt archive entry: {bad_member}")
    except zipfile.BadZipFile as err:
        raise RuntimeError(f"Invalid archive file: {err}") from err
    except OSError as err:
        raise RuntimeError(f"Could not validate downloaded archive: {err}") from err


def make_unique_temp_path(directory: Path, filename: str) -> Path:
    """Create a guaranteed-unique temporary `.part` path inside `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = sanitize_filename(filename, "download")[:60]
    fd, raw_path = tempfile.mkstemp(prefix=f".mcm_{stem}_", suffix=".part", dir=str(directory))
    os.close(fd)
    return Path(raw_path)


def download_file(
    url: str,
    temp_path: Path,
    expected_hash: str | None = None,
    hash_algo: str | None = None,
    validate_zip: bool = True,
) -> None:
    """
    Stream a remote file to `temp_path`, checking Content-Length, cryptographic hash
    (when supplied), and archive integrity for `.zip`/`.jar` files.
    Always removes `temp_path` on failure.
    """
    req = urllib.request.Request(safe_url(url), headers={"User-Agent": USER_AGENT})
    hasher = hashlib.new(hash_algo) if (expected_hash and hash_algo) else None
    bytes_written = 0
    content_length: int | None = None

    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(temp_path, "wb") as out:
            raw_len = resp.headers.get("Content-Length")
            if raw_len and raw_len.strip().isascii() and raw_len.strip().isdigit():
                content_length = int(raw_len.strip())
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                bytes_written += len(chunk)
                if hasher:
                    hasher.update(chunk)
    except Exception as err:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Download failed: {err}") from err

    if bytes_written == 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("Download produced an empty file")

    if content_length is not None and bytes_written != content_length:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Incomplete download ({bytes_written}/{content_length} bytes)"
        )

    verified_hash = False
    if hasher and expected_hash:
        actual = hasher.hexdigest().lower()
        if actual != expected_hash.lower():
            temp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum mismatch ({hash_algo})")
        verified_hash = True

    if validate_zip:
        try:
            # Run full CRC test when no cryptographic hash was available.
            validate_archive_file(temp_path, verify_crc=not verified_hash)
        except RuntimeError:
            temp_path.unlink(missing_ok=True)
            raise


def _murmur2_mix_bytes(filtered_len: int, chunks_iter: Any) -> int:
    """Core 32-bit MurmurHash2 (seed=1) mixer consuming arbitrary byte chunks."""
    m = 0x5BD1E995
    mask = 0xFFFFFFFF
    h = (1 ^ filtered_len) & mask
    carry = b""

    for chunk in chunks_iter:
        if not chunk:
            continue
        data = carry + chunk
        n_blocks = len(data) // 4
        if n_blocks:
            block_bytes = n_blocks * 4
            mv = memoryview(data)[:block_bytes]
            arr = array("I")
            if arr.itemsize == 4:
                arr.frombytes(mv)
                if sys.byteorder != "little":
                    arr.byteswap()
                for k in arr:
                    k = (k * m) & mask
                    k ^= k >> 24
                    k = (k * m) & mask
                    h = ((h * m) & mask) ^ k
            else:
                for (k,) in struct.iter_unpack("<I", mv):
                    k = (k * m) & mask
                    k ^= k >> 24
                    k = (k * m) & mask
                    h = ((h * m) & mask) ^ k
            carry = data[block_bytes:]
        else:
            carry = data

    rem = len(carry)
    if rem == 3:
        h ^= carry[2] << 16
    if rem >= 2:
        h ^= carry[1] << 8
    if rem >= 1:
        h ^= carry[0]
        h = (h * m) & mask

    h ^= h >> 13
    h = (h * m) & mask
    h ^= h >> 15
    return h


def compute_curseforge_fingerprint(raw_bytes: bytes) -> int:
    """
    Compute CurseForge's custom MurmurHash2 fingerprint (32-bit, seed=1).
    CurseForge strips ASCII whitespace bytes (tab, LF, CR, space) prior to hashing.
    """
    filtered = raw_bytes.translate(None, b"\t\n\r ")
    return _murmur2_mix_bytes(len(filtered), (filtered,))


def hash_local_file(
    file_path: Path,
    compute_sha512: bool = True,
    compute_cf_fingerprint: bool = False,
) -> tuple[str | None, int | None]:
    """
    Hash a local file using bounded memory (1 MiB streaming chunks).
    Computes CurseForge's MurmurHash2 only when requested.
    """
    if not compute_sha512 and not compute_cf_fingerprint:
        return None, None

    sha512_hasher = hashlib.sha512() if compute_sha512 else None
    cf_fp: int | None = None

    file_size = file_path.stat().st_size
    if compute_cf_fingerprint and file_size <= CF_IN_MEMORY_LIMIT:
        raw = file_path.read_bytes()
        if sha512_hasher:
            sha512_hasher.update(raw)
        cf_fp = compute_curseforge_fingerprint(raw)
        return (sha512_hasher.hexdigest() if sha512_hasher else None), cf_fp

    filtered_len = 0
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            if sha512_hasher:
                sha512_hasher.update(chunk)
            if compute_cf_fingerprint:
                filtered_len += len(chunk.translate(None, b"\t\n\r "))

    if compute_cf_fingerprint:
        def _filtered_chunks() -> Any:
            with open(file_path, "rb") as fh2:
                while True:
                    c_raw = fh2.read(HASH_CHUNK_BYTES)
                    if not c_raw:
                        break
                    yield c_raw.translate(None, b"\t\n\r ")

        cf_fp = _murmur2_mix_bytes(filtered_len, _filtered_chunks())

    return (sha512_hasher.hexdigest() if sha512_hasher else None), cf_fp


def compute_file_hash(file_path: Path, algo: str) -> str:
    """Compute a streaming digest (`sha1`, `md5`, or `sha512`) for collision disambiguation."""
    hasher = hashlib.new(algo)
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


# ==============================================================================
# ARCHIVE & FOLDER METADATA PARSERS (FABRIC, QUILT, FORGE, NEOFORGE, PACKS)
# ==============================================================================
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


def read_item_metadata(file_path: Path, cfg: ContentConfig) -> dict[str, Any]:
    """
    Read display name, internal ID(s), version, pack format info, and any archive error
    from a local archive or pack directory without extracting the full archive.
    """
    stem = file_path.name if file_path.is_dir() else file_path.stem
    result: dict[str, Any] = {
        "name": stem,
        "item_id": stem,
        "version": "folder" if file_path.is_dir() else ("unknown" if cfg.key == "mods" else "zip"),
        "provides": [],
        "mod_entries": [],
        "pack_formats": None,
        "meta_error": None,
    }

    if file_path.is_dir():
        if cfg.key in ("resourcepacks", "datapacks"):
            mcmeta = file_path / "pack.mcmeta"
            if mcmeta.exists():
                try:
                    meta = json.loads(mcmeta.read_text(encoding="utf-8-sig"))
                    pack_info = meta.get("pack") or {}
                    result["pack_formats"] = extract_pack_format_label(pack_info)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
                    result["meta_error"] = f"Invalid pack.mcmeta: {err}"
        return result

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
                    result.update(
                        name=name,
                        item_id=mod_id,
                        version=version,
                        provides=provides,
                        mod_entries=[{"id": mod_id, "name": name, "version": version}],
                    )
                    return result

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
                    meta = json.loads(zf.read("pack.mcmeta").decode("utf-8-sig"))
                    pack_info = meta.get("pack") or {}
                    result["pack_formats"] = extract_pack_format_label(pack_info)
        except (zipfile.BadZipFile, OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
            result["meta_error"] = f"Corrupt or invalid pack archive: {err}"
        return result

    # Shader packs: verify ZIP header is readable.
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            _ = zf.namelist()
    except (zipfile.BadZipFile, OSError) as err:
        result["meta_error"] = f"Corrupt or invalid shader archive: {err}"
    return result


# ==============================================================================
# LOCAL FOLDER SCANNER & LIVE SYNC
# ==============================================================================
def _is_matching_local_entry(path: Path, cfg: ContentConfig) -> bool:
    """Return True if a filesystem entry belongs to `cfg`'s content category."""
    if path.is_file():
        return path.suffix.lower() in cfg.extensions
    if cfg.allow_directories and path.is_dir():
        if cfg.key in ("resourcepacks", "datapacks"):
            return (path / "pack.mcmeta").is_file()
        if cfg.key == "shaderpacks":
            return (path / "shaders").is_dir()
    return False


def list_matching_files(cfg: ContentConfig) -> list[Path]:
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


def _file_signature(path: Path) -> tuple[bool, int, int] | None:
    """Return a lightweight `(is_dir, size, mtime_ns)` fingerprint for change detection."""
    try:
        st = path.stat()
        return (path.is_dir(), st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def build_item_entry(
    file_path: Path,
    cfg: ContentConfig,
    compute_hashes: bool = False,
    compute_cf_fingerprint: bool | None = None,
) -> dict[str, Any]:
    """Create the standardized dict representing one installed file or pack directory."""
    is_dir = file_path.is_dir()
    meta = read_item_metadata(file_path, cfg)
    sha512: str | None = None
    cf_fp: int | None = None
    scan_error: str | None = None
    sig = _file_signature(file_path)

    want_cf = bool(CURSEFORGE_API_KEY) if compute_cf_fingerprint is None else compute_cf_fingerprint
    if compute_hashes and not is_dir:
        try:
            sha512, cf_fp = hash_local_file(
                file_path, compute_sha512=True, compute_cf_fingerprint=want_cf
            )
        except OSError as err:
            scan_error = f"Could not read/hash file: {err}"

    return {
        "path": file_path,
        "filename": file_path.name,
        "is_dir": is_dir,
        "name": meta["name"],
        "item_id": meta["item_id"],
        "provides": meta["provides"],
        "mod_entries": meta["mod_entries"],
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


def count_local_files(cfg: ContentConfig) -> int:
    """Count matching local files/packs in a category folder without opening archives."""
    return len(list_matching_files(cfg))


def scan_local_items(
    cfg: ContentConfig,
    compute_hashes: bool = False,
    compute_cf_fingerprint: bool | None = None,
) -> list[dict[str, Any]]:
    """Scan all matching files/packs in a category folder concurrently."""
    files = list_matching_files(cfg)
    if not files:
        return []

    workers = min(SCAN_WORKERS, len(files))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(
            pool.map(
                lambda p: build_item_entry(p, cfg, compute_hashes, compute_cf_fingerprint),
                files,
            )
        )


def sync_category_items(cfg: ContentConfig, cat_state: dict[str, Any]) -> bool:
    """
    Detect external additions, removals, or modifications on disk since the last scan.
    Preserves platform check results for unchanged items. Returns True if anything changed.
    """
    if not cat_state["loaded"]:
        cat_state["items"] = scan_local_items(cfg, compute_hashes=False)
        cat_state["loaded"] = True
        return True

    disk_paths = list_matching_files(cfg)
    disk_map: dict[str, tuple[Path, tuple[bool, int, int] | None]] = {}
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

    slug_norm = normalize_id(slug or "")
    title_low = (title or "").strip().lower()

    # Exact canonical ID/provides match (keeps `abc-def` != `abcdef`).
    if slug_norm:
        for item in items:
            if normalize_id(item["item_id"]) == slug_norm:
                return item, "id"
            if any(normalize_id(p) == slug_norm for p in item.get("provides", [])):
                return item, "id"
            if any(normalize_id(m.get("id", "")) == slug_norm for m in item.get("mod_entries", [])):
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
        targets = [t for t in (slug_norm, normalize_id(title or "")) if t]
        for item in items:
            stem_norm = normalize_id(Path(item["filename"]).stem)
            for tgt in targets:
                if _stem_has_version_suffix(stem_norm, tgt):
                    return item, "probable_stem"

    return None, ""


# ==============================================================================
# PLATFORM API UPDATE CHECKERS (MODRINTH + CURSEFORGE)
# ==============================================================================
def _pick_modrinth_file(version_obj: dict[str, Any]) -> dict[str, Any]:
    """Return the primary file record from a Modrinth version object (or first file)."""
    files = version_obj.get("files") or []
    return next((f for f in files if f.get("primary")), files[0] if files else {})


def _extract_cf_hash(file_obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract preferred checksum (SHA-1 over MD5) from a CurseForge file record."""
    hash_value, hash_algo = None, None
    for h_obj in file_obj.get("hashes") or []:
        algo = CF_HASH_ALGOS.get(h_obj.get("algo") or 0)
        if algo and h_obj.get("value"):
            hash_value, hash_algo = str(h_obj["value"]).lower(), algo
            if algo == "sha1":
                break
    return hash_value, hash_algo


def _extract_modrinth_deps(version_obj: dict[str, Any], cfg: ContentConfig) -> list[dict[str, Any]]:
    """Extract required dependencies from a Modrinth version object."""
    if not cfg.check_dependencies:
        return []
    return [
        {"project_id": d.get("project_id"), "version_id": d.get("version_id")}
        for d in (version_obj.get("dependencies") or [])
        if d.get("dependency_type") == "required"
    ]


def _extract_cf_deps(file_obj: dict[str, Any], cfg: ContentConfig) -> list[dict[str, Any]]:
    """Extract required dependencies (relationType=3) from a CurseForge file object."""
    if not cfg.check_dependencies:
        return []
    return [
        {"project_id": d.get("modId"), "version_id": None}
        for d in (file_obj.get("dependencies") or [])
        if d.get("relationType") == 3
    ]


def _is_cf_file_compatible(file_obj: dict[str, Any], cfg: ContentConfig) -> bool:
    """Check whether a CurseForge file's gameVersions tag matches `cfg`."""
    versions_low = {str(v).lower() for v in (file_obj.get("gameVersions") or [])}
    if cfg.mc_version.lower() not in versions_low:
        return False
    if cfg.curseforge_loader_name and cfg.curseforge_loader_name.lower() not in versions_low:
        return False
    return True


def _is_modrinth_version_compatible(version_obj: dict[str, Any], cfg: ContentConfig) -> bool:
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
    Pick the newest version respecting `channel` (`release` / `beta` / `alpha`).
    Returns `(chosen_version_or_None, used_unstable_fallback)`.
    """
    if not versions:
        return None, False

    allowed = set(get_allowed_release_types(channel))
    preferred = [v for v in versions if str(type_getter(v) or "release").lower() in allowed]
    if preferred:
        preferred.sort(key=lambda v: v.get(date_key) or "", reverse=True)
        return preferred[0], False

    if allow_unstable_fallback:
        ranked = sorted(versions, key=lambda v: v.get(date_key) or "", reverse=True)
        return ranked[0], True

    return None, False


def check_modrinth(
    items: list[dict[str, Any]], cfg: ContentConfig
) -> tuple[bool, list[str], dict[int, dict[str, Any]]]:
    """
    Batch-check local files against Modrinth using SHA-512 hashes (chunked).
    Returns `(fully_succeeded, warnings, results_by_item_id)` without mutating shared
    item fields concurrently across platform threads.
    """
    warnings: list[str] = []
    results: dict[int, dict[str, Any]] = {}
    hashable = [it for it in items if not it.get("is_dir") and it.get("sha512")]
    if not hashable:
        return True, warnings, results

    hashes = list({it["sha512"] for it in hashable})
    hash_chunks = chunked(hashes, MODRINTH_HASH_CHUNK)
    allowed_types = list(get_allowed_release_types(cfg.release_channel))

    known_map: dict[str, Any] = {}
    update_map: dict[str, Any] = {}
    known_ok = True
    update_ok = True

    def _fetch_known(h_chunk: list[str]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            resp = http_json(
                "https://api.modrinth.com/v2/version_files",
                "POST",
                {"hashes": h_chunk, "algorithm": "sha512"},
            )
            return resp if isinstance(resp, dict) else {}, None
        except Exception as err:
            return None, str(err)

    def _fetch_update(h_chunk: list[str]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            resp = http_json(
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

    with ThreadPoolExecutor(max_workers=min(NET_WORKERS, max(2, len(hash_chunks) * 2))) as pool:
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
                    vers = http_json(f"https://api.modrinth.com/v2/project/{pid}/version?{params}")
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

            with ThreadPoolExecutor(max_workers=min(NET_WORKERS, len(unmatched_pids))) as pool:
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

            if is_same_version or is_latest_file:
                status = "up_to_date"
            elif installed_compat:
                status = "compatible_needs_update"
            else:
                status = "update_available"

            results[id(item)] = {
                "project_id": project_id,
                "version_id": version_id,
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
                digest_cache[ha] = compute_file_hash(file_path, ha)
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
    items: list[dict[str, Any]], cfg: ContentConfig, api_key: str
) -> tuple[bool, list[str], dict[int, dict[str, Any]]]:
    """
    Batch-match local files to CurseForge via MurmurHash2 fingerprints (chunked),
    disambiguate collisions, and query compatible files concurrently.
    Returns `(fully_succeeded, warnings, results_by_item_id)`.
    """
    warnings: list[str] = []
    results: dict[int, dict[str, Any]] = {}
    hashable = [it for it in items if not it.get("is_dir") and it.get("cf_fingerprint") is not None]
    if not hashable or not api_key:
        return True, warnings, results

    cf_headers = {"x-api-key": api_key}
    fingerprints = list({it["cf_fingerprint"] for it in hashable})
    fp_to_matches: dict[int, list[dict[str, Any]]] = {}
    fp_ok = True

    # Step 1: Chunked batch fingerprint lookup (gameId=432).
    for fp_chunk in chunked(fingerprints, CF_FINGERPRINT_CHUNK):
        try:
            fp_resp = http_json(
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
    for id_chunk in chunked(mod_ids, CF_MOD_ID_CHUNK):
        try:
            mods_resp = http_json(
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
            resp = http_json(
                f"https://api.curseforge.com/v1/mods/{mod_id}/files?{query}",
                headers=cf_headers,
            )
            return mod_id, resp.get("data") or [], None
        except Exception as err:
            return mod_id, None, str(err)

    files_by_mod_id: dict[int, list[dict[str, Any]]] = {}
    files_ok = True
    with ThreadPoolExecutor(max_workers=min(NET_WORKERS, len(mod_ids))) as pool:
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
        installed_dt = parse_iso_datetime(installed_file.get("fileDate"))
        base_url = meta.get("url") or f"https://www.curseforge.com/projects/{mod_id}"
        installed_compat = _is_cf_file_compatible(installed_file, cfg)

        compat_files = [
            f for f in files_by_mod_id[mod_id] if _is_cf_file_compatible(f, cfg)
        ] or list(files_by_mod_id[mod_id])

        latest, _ = _select_best_version(
            compat_files,
            "fileDate",
            lambda f: CF_RELEASE_TYPES.get(f.get("releaseType") or 1, "release"),
            cfg.release_channel,
            allow_unstable_fallback=False,
        )

        if latest:
            latest_id = latest["id"]
            latest_dt = parse_iso_datetime(latest.get("fileDate"))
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
                "status": status,
                "installed_compat": installed_compat,
                "matched_version": str(disp) if disp else None,
                "matched_name": str(meta["name"]) if meta.get("name") else None,
                "latest_version": latest.get("displayName") or latest.get("fileName", "unknown"),
                "release_type": CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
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
                "status": "up_to_date" if installed_compat else "no_update",
                "installed_compat": installed_compat,
                "matched_version": str(disp) if disp else None,
                "matched_name": str(meta["name"]) if meta.get("name") else None,
                "game_versions": installed_file.get("gameVersions", []),
                "url": f"{base_url}/files",
                "installed_deps": _extract_cf_deps(installed_file, cfg),
            }

    return (fp_ok and files_ok), warnings, results


def run_update_check(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Scan and hash the category folder, query Modrinth & CurseForge in parallel, and print a report."""
    start_time = time.perf_counter()
    print(c(f"\nScanning {cfg.directory}...", Color.CYAN))

    items = scan_local_items(cfg, compute_hashes=True, compute_cf_fingerprint=bool(CURSEFORGE_API_KEY))
    cat_state["items"] = items
    cat_state["loaded"] = True
    cat_state["mr_error"] = None
    cat_state["cf_error"] = None

    if not items:
        cat_state["checked"] = True
        cat_state["mr_checked"] = True
        cat_state["cf_checked"] = bool(CURSEFORGE_API_KEY)
        ext_list = "/".join(cfg.extensions)
        if cfg.directory.exists() and not cfg.directory.is_dir():
            print(c(f"Path exists but is not a folder: {cfg.directory}\n", Color.RED))
        elif not cfg.directory.exists():
            print(c(f"Folder does not exist yet: {cfg.directory}", Color.YELLOW))
            print(
                c(
                    f"It will be created automatically when you download a {cfg.singular.lower()}.\n",
                    Color.GRAY,
                )
            )
        else:
            extra = " or pack folders" if cfg.allow_directories else ""
            print(c(f"No {ext_list} files{extra} found in {cfg.directory.name}{os.sep}.\n", Color.YELLOW))
        return

    hashable_count = sum(1 for it in items if not it.get("is_dir") and it.get("sha512"))
    scan_errs = [it for it in items if it.get("scan_error")]
    if scan_errs:
        print(c(f"  [!] {len(scan_errs)} file(s) could not be read or hashed.", Color.YELLOW))

    print(
        c(
            f"Checking {hashable_count} {cfg.label.lower()} on Modrinth & CurseForge "
            f"(channel: {cfg.release_channel})...",
            Color.CYAN,
        )
    )

    mr_ok, mr_warnings, mr_results = False, [], {}
    cf_ok, cf_warnings, cf_results = (not CURSEFORGE_API_KEY), [], {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mr = pool.submit(check_modrinth, items, cfg)
        fut_cf = (
            pool.submit(check_curseforge, items, cfg, CURSEFORGE_API_KEY)
            if CURSEFORGE_API_KEY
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
        else:
            print(
                c(
                    "Skipping CurseForge (no API key configured — get one at https://console.curseforge.com/).",
                    Color.YELLOW,
                )
            )

    for warn in mr_warnings:
        print(c(f"  [!] {warn}", Color.RED if not mr_ok else Color.GRAY))
    for warn in cf_warnings:
        print(c(f"  [!] {warn}", Color.RED if not cf_ok else Color.GRAY))

    # Merge results deterministically on the main thread (eliminates concurrent field races).
    for item in items:
        item["modrinth"] = mr_results.get(id(item))
        item["curseforge"] = cf_results.get(id(item))

        if is_generic_version(item["installed_version"]):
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
    cat_state["cf_checked"] = cf_ok if CURSEFORGE_API_KEY else False
    cat_state["mr_error"] = "; ".join(mr_warnings) if not mr_ok else None
    cat_state["cf_error"] = "; ".join(cf_warnings) if (CURSEFORGE_API_KEY and not cf_ok) else None
    cat_state["checked"] = mr_ok and (cf_ok if CURSEFORGE_API_KEY else True)

    elapsed = time.perf_counter() - start_time
    print(c(f"Scan finished in {elapsed:.1f}s.", Color.GRAY))
    print_report(items, cfg, cat_state)


# ==============================================================================
# CATEGORIZATION & COLORED REPORT
# ==============================================================================
def has_platform_update(info: dict[str, Any] | None) -> bool:
    """Return True if a platform record indicates a newer file is available."""
    return bool(info and info["status"] in ("update_available", "compatible_needs_update"))


def has_auto_update(info: dict[str, Any] | None) -> bool:
    """Return True if a platform record has an automatically downloadable update."""
    return info is not None and has_platform_update(info) and bool(info.get("download_url"))


def get_item_bucket(item: dict[str, Any], cat_state: dict[str, Any] | None = None) -> str:
    """Map an item's combined Modrinth + CurseForge results into one report bucket."""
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
        parts.append(c("[BAD ARCHIVE]", Color.RED, Color.BOLD))
    if item.get("scan_error"):
        parts.append(c("[READ ERROR]", Color.RED, Color.BOLD))
    return ("  " + " ".join(parts)) if parts else ""


def print_update_entries(items: list[dict[str, Any]], accent_color: str) -> None:
    """Print detailed platform links for items with available updates."""
    if not items:
        print(c("  (none)", Color.GRAY))
        return

    dot = g("●", "*")
    for item in items:
        header = (
            f"  {dot} {c(item['name'], accent_color, Color.BOLD)}  "
            f"{c('installed: ' + item['installed_version'], Color.GRAY)}  "
            f"{c('(' + item['filename'] + ')', Color.DIM)}"
            f"{_format_item_extra_tags(item)}"
        )
        print(header)

        for label, key in (("Modrinth  ", "modrinth"), ("CurseForge", "curseforge")):
            info = item[key]
            if not info:
                continue
            if has_platform_update(info):
                badge = format_release_badge(info["release_type"])
                manual_tag = (
                    "" if info.get("download_url") else f" {c('[MANUAL]', Color.YELLOW, Color.BOLD)}"
                )
                print(
                    f"      {c(label, Color.BOLD)}: "
                    f"{c(info['latest_version'], accent_color)} {badge}{manual_tag}  "
                    f"{c(info['url'], Color.BLUE)}"
                )
            elif info.get("status") == "up_to_date":
                print(f"      {c(label, Color.DIM)}: {c('up to date here', Color.CYAN)}")


def print_report(
    items: list[dict[str, Any]], cfg: ContentConfig, cat_state: dict[str, Any] | None = None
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
    bar_w = max(12, min(24, term_width() - 44))
    bar_filled = int(bar_w * ready_count / total) if total else 0
    fill_ch, empty_ch = g("█", "#"), g("░", ".")
    progress_bar = c(fill_ch * bar_filled, Color.GREEN) + c(
        empty_ch * (bar_w - bar_filled), Color.GRAY
    )

    sep = g("•", "|")
    scope_tag = f" ({cfg.modrinth_loaders[0].upper()})" if cfg.key == "mods" else ""

    print("\n" + c(rule(heavy=True), cfg.accent_color, Color.BOLD))
    print(
        c(
            f"  MINECRAFT {cfg.mc_version}{scope_tag} {sep} {cfg.label.upper()} REPORT "
            f"[{cfg.release_channel.upper()}]",
            cfg.accent_color,
            Color.BOLD,
        )
    )
    print(c(f"  Folder: {cfg.directory}", Color.GRAY))
    print(c(rule(heavy=True), cfg.accent_color, Color.BOLD))

    print(
        f"  {cfg.mc_version} Readiness : [{progress_bar}] "
        f"{c(f'{ready_count}/{total} ({pct}%)', Color.BOLD)}"
    )
    summary_parts = [
        c(f"{len(buckets['update_available'])} Updates", Color.GREEN, Color.BOLD),
        c(f"{len(buckets['compatible_needs_update'])} Compat+Update", Color.YELLOW, Color.BOLD),
        c(f"{len(buckets['up_to_date'])} Up-to-Date", Color.CYAN, Color.BOLD),
        c(f"{len(buckets['no_update'])} No {cfg.mc_version} Yet", Color.RED, Color.BOLD),
    ]
    if buckets["lookup_failed"]:
        summary_parts.append(c(f"{len(buckets['lookup_failed'])} Check Failed", Color.RED))
    if buckets["unknown"]:
        summary_parts.append(c(f"{len(buckets['unknown'])} Unknown", Color.GRAY))
    if buckets["local_folder"]:
        summary_parts.append(c(f"{len(buckets['local_folder'])} Folder Pack", Color.GRAY))
    print("  Summary        : " + "  |  ".join(summary_parts))

    chk, cross = g("✓", "+"), g("✗", "x")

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
                f"  {chk} {c(item['name'], Color.CYAN, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}{_format_item_extra_tags(item)}"
            )

    # 4. RED: Waiting for developer release
    print_section_header(
        f"NO {cfg.mc_version} UPDATE YET ({cfg.release_channel.upper()})",
        len(buckets["no_update"]),
        Color.RED,
        "No matching release found yet for this version/channel",
    )
    if not buckets["no_update"]:
        print(c("  (none)", Color.GRAY))
    else:
        for item in buckets["no_update"]:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            link_str = c(links[0], Color.GRAY) if links else ""
            print(
                f"  {cross} {c(item['name'], Color.RED, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}  {link_str}"
                f"{_format_item_extra_tags(item)}"
            )
            fb_hint = (item.get("modrinth") or {}).get("fallback_hint")
            if fb_hint:
                gvs = ", ".join(str(v) for v in (fb_hint.get("game_versions") or [])[:8])
                print(
                    f"      {c('Hint:', Color.YELLOW)} latest untagged build {fb_hint['version']} "
                    f"(MC: {gvs or 'untagged'})  {c(fb_hint['url'], Color.BLUE)}"
                )

    # 5. Lookup failures (distinct from genuinely unknown files!)
    if buckets["lookup_failed"]:
        print_section_header(
            "COULD NOT VERIFY (API / READ ERROR)",
            len(buckets["lookup_failed"]),
            Color.RED,
            "Re-run update check when online",
        )
        for item in buckets["lookup_failed"]:
            reason = item.get("scan_error") or "platform API request failed"
            print(
                f"  ! {c(item['name'], Color.RED)}  {c('(' + item['filename'] + ')', Color.DIM)}  "
                f"{c(reason, Color.GRAY)}"
            )

    # 6. GRAY: Not matched on checked platforms
    if buckets["unknown"]:
        sub = (
            "Not on Modrinth (CurseForge skipped — no API key)"
            if not CURSEFORGE_API_KEY
            else "Custom, local, or external download"
        )
        print_section_header(
            "NOT FOUND ON CHECKED PLATFORMS",
            len(buckets["unknown"]),
            Color.GRAY,
            sub,
        )
        for item in buckets["unknown"]:
            print(
                f"  ? {c(item['name'], Color.GRAY)}  {c('(' + item['filename'] + ')', Color.DIM)}"
                f"{_format_item_extra_tags(item)}"
            )

    # 7. Unzipped folder packs
    if buckets["local_folder"]:
        print_section_header(
            "UNZIPPED FOLDER PACKS (LOCAL ONLY)",
            len(buckets["local_folder"]),
            Color.GRAY,
            "Folder-based packs cannot be hash-matched online",
        )
        for item in buckets["local_folder"]:
            print(
                f"  / {c(item['name'], Color.GRAY)}{_format_item_extra_tags(item)}"
            )

    print()


# ==============================================================================
# FEATURE: SEARCH LOCAL FOLDER (PER CATEGORY)
# ==============================================================================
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


def search_installed_items(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Interactive search across files/folders currently installed in `cfg.directory`."""
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]
    is_checked: bool = bool(cat_state.get("checked") or cat_state.get("mr_checked") or cat_state.get("cf_checked"))

    status_display = {
        "update_available": ("UPDATE AVAILABLE", Color.GREEN),
        "compatible_needs_update": ("COMPATIBLE - UPDATE AVAILABLE", Color.YELLOW),
        "up_to_date": ("UP TO DATE", Color.CYAN),
        "no_update": (f"NO {cfg.mc_version} UPDATE YET", Color.RED),
        "lookup_failed": ("COULD NOT VERIFY", Color.RED),
        "local_folder": ("FOLDER PACK", Color.GRAY),
        "unknown": ("NOT LISTED / LOCAL", Color.GRAY),
    }

    print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
    print(
        c(
            f"  SEARCH LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            Color.CYAN,
            Color.BOLD,
        )
    )
    print(c(rule(heavy=True), Color.CYAN, Color.BOLD))

    if not items:
        print(c(f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} yet.\n", Color.YELLOW))
        return

    dot = g("●", "*")
    while True:
        try:
            raw_query = input(
                c(
                    "  Search name/id/file/version ('all' to list all, Enter to go back): ",
                    Color.BOLD,
                )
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
            if item.get("is_dir"):
                badge_text, color = "FOLDER PACK", Color.GRAY
            elif not is_checked and not item["modrinth"] and not item["curseforge"]:
                badge_text, color = "NOT CHECKED YET", Color.GRAY
            else:
                badge_text, color = status_display[get_item_bucket(item, cat_state)]

            print(
                f"  {dot} {c(item['name'], color, Color.BOLD)}  "
                f"{c(f'[{badge_text}]', color, Color.BOLD)}{_format_item_extra_tags(item)}"
            )

            id_part = f"{c('ID:', Color.DIM)} {item['item_id']}  |  " if cfg.key == "mods" else ""
            print(
                f"      {id_part}"
                f"{c('Version:', Color.DIM)} {item['installed_version']}  |  "
                f"{c('File:', Color.DIM)} {item['filename']}"
            )

            if len(item.get("mod_entries") or []) > 1:
                sub_ids = ", ".join(m["id"] for m in item["mod_entries"])
                print(f"      {c('Sub-mods:', Color.DIM)} {sub_ids}")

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
# FEATURE: DELETE LOCAL FILES / PACK FOLDERS (PER CATEGORY)
# ==============================================================================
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
            start = parse_positive_int(parts[0])
            end = parse_positive_int(parts[1])
            if start is None or end is None or start > end or end > max_num:
                return None
            for num in range(start, end + 1):
                if num not in seen:
                    seen.add(num)
                    indices.append(num)
        else:
            num = parse_positive_int(token)
            if num is None or num > max_num:
                return None
            if num not in seen:
                seen.add(num)
                indices.append(num)

    return indices


def delete_installed_items(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """
    Interactively filter and delete one or more local files/folders inside `cfg.directory`.
    Offers Safe Delete (move to collision-safe MCM_BACKUPS folder) or Permanent Delete.
    """
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]

    print("\n" + c(rule(heavy=True), Color.RED, Color.BOLD))
    print(
        c(
            f"  DELETE LOCAL {cfg.label.upper()} ({len(items)} total in {cfg.directory.name}{os.sep})",
            Color.RED,
            Color.BOLD,
        )
    )
    print(c(rule(heavy=True), Color.RED, Color.BOLD))

    if not items:
        print(
            c(
                f"  No {cfg.label.lower()} installed in {cfg.directory.name}{os.sep} to delete.\n",
                Color.YELLOW,
            )
        )
        return

    chk, cross = g("✓", "+"), g("✗", "x")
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
                c("  Filter name/id/file/version ('all' to list all, Enter to go back): ", Color.BOLD)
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

        print(c(f"\n  Selected {len(selected)} item(s) for deletion:", Color.RED, Color.BOLD))
        for item in selected:
            print(
                f"    {cross} {c(item['name'], Color.RED, Color.BOLD)}  "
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
            try:
                backup_dir = create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_deleted")
            except OSError as err:
                print(c(f"  [!] Could not create backup folder: {err}\n", Color.RED))
                continue

        deleted_ids: set[int] = set()
        print()
        for item in selected:
            target_path: Path = item["path"]
            if not target_path.exists():
                print(
                    f"  ! {c(item['filename'], Color.YELLOW)}  "
                    f"{c('already missing on disk (removed from list)', Color.GRAY)}"
                )
                deleted_ids.add(id(item))
                continue

            try:
                if mode == "b" and backup_dir is not None:
                    dest = unique_backup_path(backup_dir, target_path.name)
                    shutil.move(str(target_path), str(dest))
                    print(
                        f"  {chk} {c(item['name'], Color.YELLOW, Color.BOLD)}  "
                        f"{c('MOVED TO BACKUP', Color.YELLOW)}  "
                        f"{c('(' + item['filename'] + ')', Color.DIM)}"
                    )
                else:
                    if target_path.is_dir():
                        shutil.rmtree(target_path)
                    else:
                        target_path.unlink()
                    print(
                        f"  {chk} {c(item['name'], Color.RED, Color.BOLD)}  "
                        f"{c('PERMANENTLY DELETED', Color.RED)}  "
                        f"{c('(' + item['filename'] + ')', Color.DIM)}"
                    )
                deleted_ids.add(id(item))
            except OSError as err:
                print(
                    f"  {cross} {c(item['name'], Color.RED, Color.BOLD)}  "
                    f"{c(f'Could not delete ({err}) — close Minecraft if it is running', Color.RED)}"
                )

        if deleted_ids:
            items[:] = [it for it in items if id(it) not in deleted_ids]

        if backup_dir and backup_dir.exists():
            if any(backup_dir.iterdir()):
                print(c(f"\n  Backed up deleted item(s) to: {backup_dir}", Color.GRAY))
            else:
                cleanup_empty_dir(backup_dir)

        print()


# ==============================================================================
# ATOMIC FILE REPLACEMENT & TRANSACTIONAL BATCH INSTALLER
# ==============================================================================
@dataclass
class _SwapRecord:
    dest_path: Path
    old_path: Path | None
    backup_old: Path | None
    backup_dest: Path | None


def _restore_swap(rec: _SwapRecord) -> list[str]:
    """Best-effort rollback of a single atomic swap."""
    errs: list[str] = []
    try:
        if rec.dest_path.exists():
            rec.dest_path.unlink(missing_ok=True)
    except OSError as err:
        errs.append(f"could not remove {rec.dest_path.name}: {err}")

    if rec.backup_dest and rec.backup_dest.exists():
        try:
            shutil.move(str(rec.backup_dest), str(rec.dest_path))
        except OSError as err:
            errs.append(f"could not restore overwritten {rec.dest_path.name}: {err}")

    if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
        try:
            shutil.move(str(rec.backup_old), str(rec.old_path))
        except OSError as err:
            errs.append(f"could not restore original {rec.old_path.name}: {err}")

    return errs


def atomic_replace_with_backup(
    old_path: Path | None,
    temp_path: Path,
    dest_path: Path,
    backup_dir: Path,
    allow_overwrite_dest: bool = False,
) -> _SwapRecord:
    """
    Replace `old_path` with `temp_path` at `dest_path`, backing up replaced file(s)
    without colliding and automatically restoring backups if replacement fails.
    """
    backup_old: Path | None = None
    backup_dest: Path | None = None

    same_target = old_path is not None and same_path(old_path, dest_path)
    if dest_path.exists() and not same_target and not allow_overwrite_dest:
        raise FileExistsError(
            f"Destination '{dest_path.name}' already exists and belongs to another file"
        )

    try:
        if old_path is not None and old_path.exists():
            backup_old = unique_backup_path(backup_dir, old_path.name)
            shutil.move(str(old_path), str(backup_old))

        if dest_path.exists() and not same_target:
            backup_dest = unique_backup_path(backup_dir, dest_path.name)
            shutil.move(str(dest_path), str(backup_dest))

        os.replace(str(temp_path), str(dest_path))
        return _SwapRecord(
            dest_path=dest_path,
            old_path=old_path,
            backup_old=backup_old,
            backup_dest=backup_dest,
        )
    except Exception:
        temp_path.unlink(missing_ok=True)
        # Restore any files moved out of the way before os.replace failed.
        if backup_dest and backup_dest.exists():
            try:
                shutil.move(str(backup_dest), str(dest_path))
            except OSError:
                pass
        if backup_old and backup_old.exists() and old_path is not None:
            try:
                shutil.move(str(backup_old), str(old_path))
            except OSError:
                pass
        raise


def _check_spec_compatibility(spec: dict[str, Any], cfg: ContentConfig) -> bool:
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


def _build_platform_record_from_spec(spec: dict[str, Any], cfg: ContentConfig) -> dict[str, Any]:
    """Construct a clean, non-stale platform record after installing or updating a file."""
    compat = _check_spec_compatibility(spec, cfg)
    rec: dict[str, Any] = {
        "status": "up_to_date" if compat else "no_update",
        "installed_compat": compat,
        "version_id": spec.get("version_id"),
        "file_id": spec.get("file_id"),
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


# ==============================================================================
# FEATURE: SEARCH & DOWNLOAD NEW CONTENT (PER CATEGORY + AUTO DEPENDENCIES)
# ==============================================================================
def search_modrinth_catalog(
    query: str,
    cfg: ContentConfig,
    limit: int = SEARCH_PAGE_SIZE,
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
    resp = http_json(f"https://api.modrinth.com/v2/search?{params}")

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
    cfg: ContentConfig,
    api_key: str,
    limit: int = SEARCH_PAGE_SIZE,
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
    resp = http_json(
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
    cfg: ContentConfig,
    used_unstable_fallback: bool = False,
) -> dict[str, Any] | None:
    """Build a normalized install spec from a Modrinth version object."""
    files = latest.get("files") or []
    if not files:
        return None
    primary = _pick_modrinth_file(latest)
    sha512 = (primary.get("hashes") or {}).get("sha512")
    default_ext = cfg.extensions[0]
    safe_name = sanitize_filename(primary.get("filename") or f"{item_name}{default_ext}", f"{item_name}{default_ext}")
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
        "raw_deps": _extract_modrinth_deps(latest, cfg),
        "unstable_fallback": used_unstable_fallback,
    }


def fetch_latest_install_file(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    cfg: ContentConfig,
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
            pinned = http_json(f"https://api.modrinth.com/v2/version/{pinned_version_id}")
            if not isinstance(pinned, dict):
                raise RuntimeError(f"Pinned version {pinned_version_id} returned invalid data")
            if pinned.get("project_id") and pinned.get("project_id") != project_id:
                raise RuntimeError(
                    f"Pinned version {pinned_version_id} does not belong to project {project_id}"
                )
            if not ignore_version and not _is_modrinth_version_compatible(pinned, cfg):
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
        versions = http_json(f"https://api.modrinth.com/v2/project/{project_id}/version?{params}")
        latest, used_fb = _select_best_version(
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

    resp = http_json(
        f"https://api.curseforge.com/v1/mods/{project_id}/files?{urllib.parse.urlencode(cf_params)}",
        headers={"x-api-key": CURSEFORGE_API_KEY},
    )
    all_files = resp.get("data") or []
    candidates = (
        [f for f in all_files if _is_cf_file_compatible(f, cfg)] or all_files
        if not ignore_version
        else all_files
    )
    latest, used_fb = _select_best_version(
        candidates,
        "fileDate",
        lambda f: CF_RELEASE_TYPES.get(f.get("releaseType") or 1, "release"),
        cfg.release_channel,
        allow_unstable_fallback=allow_unstable_fallback,
    )
    if not latest:
        return None

    hash_value, hash_algo = _extract_cf_hash(latest)
    raw_name = latest.get("fileName") or f"{item_name}{default_ext}"
    return {
        "platform": "curseforge",
        "project_id": project_id,
        "version_id": None,
        "file_id": latest.get("id"),
        "name": item_name,
        "version_label": latest.get("displayName") or latest.get("fileName", "unknown"),
        "release_type": CF_RELEASE_TYPES.get(latest.get("releaseType") or 1, "release"),
        "game_versions": list(latest.get("gameVersions") or []),
        "loaders": None,
        "filename": sanitize_filename(raw_name, f"{item_name}{default_ext}"),
        "download_url": latest.get("downloadUrl"),
        "page_url": f"{base_url}/files/{latest['id']}",
        "hash_value": hash_value,
        "hash_algo": hash_algo,
        "raw_deps": _extract_cf_deps(latest, cfg),
        "unstable_fallback": used_fb,
    }


def _fetch_local_item_deps(
    local_item: dict[str, Any],
    platform: str,
    cfg: ContentConfig,
) -> list[dict[str, Any]]:
    """
    Retrieve required dependencies for an already-installed mod so transitive chains
    like A -> B (installed) -> C (missing) still resolve C.
    """
    plat_info = local_item.get(platform)
    if plat_info and plat_info.get("installed_deps"):
        return list(plat_info["installed_deps"])

    # If installed from the other platform, reuse its known deps only when same platform matches.
    if platform == "modrinth" and not local_item.get("is_dir"):
        ver_id = (plat_info or {}).get("version_id")
        if ver_id:
            try:
                v_obj = http_json(f"https://api.modrinth.com/v2/version/{ver_id}")
                if isinstance(v_obj, dict):
                    return _extract_modrinth_deps(v_obj, cfg)
            except Exception:
                return []
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = hash_local_file(local_item["path"], compute_sha512=True, compute_cf_fingerprint=False)
                local_item["sha512"] = sha512
            if sha512:
                v_obj = http_json(
                    f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
                )
                if isinstance(v_obj, dict):
                    return _extract_modrinth_deps(v_obj, cfg)
        except Exception:
            return []

    if platform == "curseforge" and plat_info and plat_info.get("mod_id") and plat_info.get("file_id"):
        try:
            resp = http_json(
                f"https://api.curseforge.com/v1/mods/{plat_info['mod_id']}/files/{plat_info['file_id']}",
                headers={"x-api-key": CURSEFORGE_API_KEY},
            )
            f_obj = resp.get("data")
            if isinstance(f_obj, dict):
                return _extract_cf_deps(f_obj, cfg)
        except Exception:
            return []

    return []


def _check_local_dep_compatibility(
    local_item: dict[str, Any],
    platform: str,
    pinned_version_id: str | None,
    cfg: ContentConfig,
) -> tuple[bool, str | None]:
    """
    Verify whether an already-installed dependency satisfies the target MC version,
    loader, and any pinned version constraint.
    Returns `(is_compatible, incompatibility_reason)`.
    """
    plat_info = local_item.get(platform)

    if pinned_version_id and platform == "modrinth":
        known_vid = (plat_info or {}).get("version_id")
        if known_vid:
            if known_vid != pinned_version_id:
                return False, f"installed version ({local_item['installed_version']}) != required pinned version"
            return True, None
        # Verify by hashing just this single local dependency candidate.
        if not local_item.get("is_dir"):
            try:
                sha512 = local_item.get("sha512")
                if not sha512:
                    sha512, _ = hash_local_file(
                        local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                    )
                    local_item["sha512"] = sha512
                if sha512:
                    v_obj = http_json(
                        f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
                    )
                    if isinstance(v_obj, dict) and v_obj.get("id") != pinned_version_id:
                        return False, (
                            f"installed {v_obj.get('version_number', local_item['installed_version'])} "
                            f"does not match pinned requirement"
                        )
            except Exception:
                pass
        return True, None

    if plat_info is not None and plat_info.get("installed_compat") is False:
        return False, f"installed version ({local_item['installed_version']}) is incompatible with MC {cfg.mc_version}"

    # If the mod has never been checked on Modrinth yet, hash this single dep to check MC compatibility.
    if plat_info is None and platform == "modrinth" and not local_item.get("is_dir"):
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if sha512:
                v_obj = http_json(
                    f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
                )
                if isinstance(v_obj, dict) and not _is_modrinth_version_compatible(v_obj, cfg):
                    return False, (
                        f"installed {v_obj.get('version_number', local_item['installed_version'])} "
                        f"is not tagged for MC {cfg.mc_version} / {cfg.modrinth_loaders[0]}"
                    )
        except Exception:
            pass

    return True, None


def resolve_required_dependencies(
    root_file_info: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
    planned_project_ids: set[str | int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Walk the required dependency graph breadth-first:
      - Respects pinned version IDs and detects conflicting version pins
      - Verifies compatibility of already-installed dependencies
      - Traverses transitive dependencies even through ALREADY-INSTALLED dependencies
      - Surfaces missing-ID and lookup errors instead of swallowing them
      - Only queues transitive deps when their parent is downloadable

    Returns `(installed_deps, missing_deps, unavailable_deps)`.
    """
    if not cfg.check_dependencies:
        return [], [], []

    platform = root_file_info["platform"]
    root_pid = root_file_info["project_id"]
    planned = planned_project_ids or set()

    visited_pids: set[str | int] = {root_pid}
    pinned_by_pid: dict[str | int, str | None] = {root_pid: root_file_info.get("version_id")}
    pending_raw = list(root_file_info.get("raw_deps") or [])

    installed_deps: list[dict[str, Any]] = []
    missing_deps: list[dict[str, Any]] = []
    unavailable_deps: list[dict[str, Any]] = []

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
                existing_pin = pinned_by_pid.get(pid)
                if vid and existing_pin and vid != existing_pin:
                    unavailable_deps.append(
                        {
                            "name": str(pid),
                            "reason": f"Conflicting pinned dependency versions required ({existing_pin} vs {vid})",
                            "url": (
                                f"https://modrinth.com/mod/{pid}"
                                if platform == "modrinth"
                                else f"https://www.curseforge.com/projects/{pid}"
                            ),
                        }
                    )
                elif vid and not existing_pin and pid != root_pid:
                    unavailable_deps.append(
                        {
                            "name": str(pid),
                            "reason": f"Pinned version {vid} requested alongside unpinned version of the same mod",
                            "url": (
                                f"https://modrinth.com/mod/{pid}"
                                if platform == "modrinth"
                                else f"https://www.curseforge.com/projects/{pid}"
                            ),
                        }
                    )
                continue

            if pid in planned:
                visited_pids.add(pid)
                pinned_by_pid[pid] = vid
                continue

            visited_pids.add(pid)
            pinned_by_pid[pid] = vid
            batch_specs.append({"project_id": pid, "version_id": vid})

        pending_raw = []

        # Chunked resolution for Modrinth version-only dependency specs.
        if version_only_ids and platform == "modrinth":
            unique_vids = list(dict.fromkeys(version_only_ids))
            resolved_vids: set[str] = set()
            for vid_chunk in chunked(unique_vids, MODRINTH_ID_CHUNK):
                try:
                    v_params = urllib.parse.urlencode({"ids": json.dumps(vid_chunk)})
                    v_list = http_json(f"https://api.modrinth.com/v2/versions?{v_params}")
                    for v_obj in (v_list if isinstance(v_list, list) else []):
                        vid_val = str(v_obj.get("id") or "")
                        resolved_vids.add(vid_val)
                        pid = v_obj.get("project_id")
                        if not pid:
                            continue
                        if pid in visited_pids:
                            existing_pin = pinned_by_pid.get(pid)
                            if vid_val and existing_pin and vid_val != existing_pin:
                                unavailable_deps.append(
                                    {
                                        "name": str(pid),
                                        "reason": f"Conflicting pinned dependency versions ({existing_pin} vs {vid_val})",
                                        "url": f"https://modrinth.com/mod/{pid}",
                                    }
                                )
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
            break

        # Chunked project metadata lookup (never silently discard failures).
        meta_by_id: dict[str | int, dict[str, str]] = {}
        ids_list = [spec["project_id"] for spec in batch_specs]
        meta_err: str | None = None

        if platform == "modrinth":
            for id_chunk in chunked(ids_list, MODRINTH_ID_CHUNK):
                try:
                    p_params = urllib.parse.urlencode({"ids": json.dumps(id_chunk)})
                    projects = http_json(f"https://api.modrinth.com/v2/projects?{p_params}")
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
            for id_chunk in chunked(ids_list, CF_MOD_ID_CHUNK):
                try:
                    resp = http_json(
                        "https://api.curseforge.com/v1/mods",
                        method="POST",
                        payload={"modIds": id_chunk},
                        headers={"x-api-key": CURSEFORGE_API_KEY},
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
                c(
                    f"  [!] Warning: partial metadata lookup failure for dependencies ({meta_err})",
                    Color.YELLOW,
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

            local_match, _ = find_installed_item(
                items, platform, project_id=pid, slug=meta["slug"], title=meta["name"]
            )
            if local_match:
                is_compat, incompat_reason = _check_local_dep_compatibility(
                    local_match, platform, spec.get("version_id"), cfg
                )
                if is_compat:
                    installed_deps.append({"name": meta["name"], "local_item": local_match})
                    installed_to_traverse.append(local_match)
                else:
                    spec["replaces_item"] = local_match
                    spec["incompat_reason"] = incompat_reason
                    missing_specs.append(spec)
            else:
                missing_specs.append(spec)

        # Traverse transitive dependencies even through ALREADY-INSTALLED dependencies (A -> B -> C).
        for local_item in installed_to_traverse:
            trans_deps = _fetch_local_item_deps(local_item, platform, cfg)
            if trans_deps:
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
        with ThreadPoolExecutor(max_workers=min(NET_WORKERS, len(missing_specs))) as pool:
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

                if dep_file.get("raw_deps"):
                    pending_raw.extend(dep_file["raw_deps"])

                missing_deps.append(dep_file)

    return installed_deps, missing_deps, unavailable_deps


def install_files_batch(
    batch: list[dict[str, Any]],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
    require_all: bool = True,
) -> bool:
    """
    Transactionally download and install a batch of files:
      1. Rejects duplicate destination filenames within the same batch
      2. Downloads every file into a guaranteed-unique `.part` temp file
      3. Cleans up all `.part` files on failure or Ctrl+C
      4. If `require_all=True` and any download fails, aborts cleanly without touching disk
      5. Swaps files with collision-safe backups and full batch rollback on commit failure
    Returns True if the batch succeeded.
    """
    if not batch:
        return True

    # Deduplicate by (platform, project_id, filename).
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str | int, str]] = set()
    dest_owners: dict[str, str] = {}
    for spec in batch:
        fname = sanitize_filename(spec["filename"], f"{spec['name']}{cfg.extensions[0]}")
        spec = dict(spec)
        spec["filename"] = fname
        key = (spec["platform"], spec["project_id"], os.path.normcase(fname))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dest_key = os.path.normcase(fname)
        if dest_key in dest_owners:
            print(
                c(
                    f"\n  [!] Filename collision in batch: '{fname}' is claimed by both "
                    f"'{dest_owners[dest_key]}' and '{spec['name']}'. Aborting install.\n",
                    Color.RED,
                    Color.BOLD,
                )
            )
            return False
        dest_owners[dest_key] = spec["name"]
        deduped.append(spec)

    try:
        cfg.directory.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        print(c(f"\n  [!] Could not create folder {cfg.directory}: {err}\n", Color.RED))
        return False

    active_temps: list[Path] = []
    temp_lock = threading.Lock()
    downloaded: list[tuple[dict[str, Any], Path]] = []
    failed: list[tuple[dict[str, Any], str]] = []

    def download_one(file_spec: dict[str, Any]) -> tuple[dict[str, Any], Path | None, str | None]:
        temp_path = make_unique_temp_path(cfg.directory, file_spec["filename"])
        with temp_lock:
            active_temps.append(temp_path)
        try:
            download_file(
                file_spec["download_url"],
                temp_path,
                expected_hash=file_spec.get("hash_value"),
                hash_algo=file_spec.get("hash_algo"),
                validate_zip=file_spec["filename"].lower().endswith((".zip", ".jar")),
            )
            return file_spec, temp_path, None
        except Exception as err:
            temp_path.unlink(missing_ok=True)
            return file_spec, None, str(err)

    print()
    workers = min(DOWNLOAD_WORKERS, len(deduped))
    chk, cross = g("✓", "+"), g("✗", "x")
    aborted = False

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(download_one, spec) for spec in deduped]
            for idx, fut in enumerate(as_completed(futures), start=1):
                spec, temp_path, err = fut.result()
                if err or not temp_path:
                    failed.append((spec, err or "Unknown download error"))
                    print(
                        f"  [{idx}/{len(deduped)}] {c(spec['name'], Color.BOLD)} "
                        f"{c(f'DOWNLOAD FAILED {cross}', Color.RED, Color.BOLD)}  "
                        f"{c(err or 'Unknown error', Color.GRAY)}"
                    )
                else:
                    downloaded.append((spec, temp_path))
                    print(
                        f"  [{idx}/{len(deduped)}] {c(spec['name'], Color.CYAN)}  "
                        f"{c('downloaded & verified', Color.GRAY)}"
                    )
    except (KeyboardInterrupt, BaseException):
        aborted = True
        print(c("\n  [!] Download interrupted — cleaning up temporary files...", Color.YELLOW))
    finally:
        if aborted or (require_all and failed) or not downloaded:
            for tp in active_temps:
                try:
                    tp.unlink(missing_ok=True)
                except OSError:
                    pass

    if aborted:
        return False

    if require_all and failed:
        print(
            c(
                f"\n  [!] Transaction aborted: {len(failed)} file(s) failed to download. "
                "Nothing was modified so your Minecraft setup stays intact.\n",
                Color.RED,
                Color.BOLD,
            )
        )
        return False

    if not downloaded:
        print(c("\n  [!] No files were downloaded.\n", Color.RED))
        return False

    # Commit phase with backup + full rollback on error.
    try:
        backup_dir = create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_install_overwrite")
    except OSError as err:
        for _, tp in downloaded:
            tp.unlink(missing_ok=True)
        print(c(f"\n  [!] Could not create backup folder: {err}\n", Color.RED))
        return False

    swaps: list[_SwapRecord] = []
    committed: list[dict[str, Any]] = []
    commit_error: str | None = None

    for spec, temp_path in downloaded:
        dest_path = cfg.directory / spec["filename"]
        old_path: Path | None = spec.get("replaces_path")
        try:
            rec = atomic_replace_with_backup(
                old_path=old_path,
                temp_path=temp_path,
                dest_path=dest_path,
                backup_dir=backup_dir,
                allow_overwrite_dest=True,
            )
            swaps.append(rec)
            committed.append(spec)
        except Exception as err:
            commit_error = f"{spec['name']}: {err}"
            break

    if commit_error is not None:
        print(c(f"\n  [!] Install failed during file swap ({commit_error}). Rolling back...", Color.RED, Color.BOLD))
        for rec in reversed(swaps):
            for rb_err in _restore_swap(rec):
                print(c(f"      [!] Rollback warning: {rb_err}", Color.RED))
        for _, tp in downloaded:
            tp.unlink(missing_ok=True)
        cleanup_empty_dir(backup_dir)
        print(c("      Original files restored.\n", Color.YELLOW))
        return False

    # Update in-memory list only after every file is committed cleanly.
    for spec in committed:
        dest_path = cfg.directory / spec["filename"]
        old_path = spec.get("replaces_path")
        platform_label = "Modrinth" if spec["platform"] == "modrinth" else "CurseForge"

        new_entry = build_item_entry(dest_path, cfg, compute_hashes=False)
        if is_generic_version(new_entry["installed_version"]):
            new_entry["installed_version"] = spec["version_label"]
        new_entry["updated_via"] = f"Installed ({platform_label})"

        if spec["platform"] == "modrinth":
            new_entry["modrinth"] = _build_platform_record_from_spec(spec, cfg)
            if spec.get("hash_algo") == "sha512":
                new_entry["sha512"] = spec.get("hash_value")
        else:
            new_entry["curseforge"] = _build_platform_record_from_spec(spec, cfg)

        items[:] = [
            m
            for m in items
            if not same_path(m["path"], dest_path)
            and (old_path is None or not same_path(m["path"], old_path))
        ]
        items.append(new_entry)

        compat_note = ""
        if not _check_spec_compatibility(spec, cfg):
            compat_note = f" {c('[UNTAGGED/FALLBACK]', Color.YELLOW, Color.BOLD)}"
        print(
            f"  {chk} {c(spec['name'], Color.GREEN, Color.BOLD)}  "
            f"{c(f'INSTALLED {chk}', Color.GREEN, Color.BOLD)}{compat_note}  "
            f"{c('(' + spec['filename'] + ')', Color.DIM)}"
        )

    backup_used = any(
        (r.backup_old and r.backup_old.exists()) or (r.backup_dest and r.backup_dest.exists())
        for r in swaps
    )
    if backup_used:
        print(c(f"\n  Replaced/overwritten files backed up to: {backup_dir}", Color.GRAY))
    else:
        cleanup_empty_dir(backup_dir)
    print()
    return True


def install_search_result(
    result: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
) -> None:
    """Preview release info, compatibility, and dependencies before installing."""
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
            allow_unstable_fallback=True,
        )
    except Exception as err:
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

    # Prevent accidental duplicate installs of an already-installed project.
    existing, match_kind = find_installed_item(
        items,
        platform,
        project_id=result["id"],
        slug=result["slug"],
        title=result["name"],
        allow_fuzzy_pack_stem=(cfg.key != "mods"),
    )
    if existing and match_kind != "probable_stem":
        print(
            c(
                f"\n  [!] {result['name']} appears to ALREADY BE INSTALLED "
                f"({existing['filename']} — {existing['installed_version']}).",
                Color.YELLOW,
                Color.BOLD,
            )
        )
        file_info["replaces_path"] = existing["path"]
        print(c("      Installing will back up and replace the existing file instead of duplicating it.", Color.GRAY))
    elif existing and match_kind == "probable_stem":
        print(
            c(
                f"\n  [!] Possible existing match found locally: {existing['filename']}",
                Color.YELLOW,
            )
        )

    installed_deps, missing_deps, unavailable_deps = resolve_required_dependencies(
        file_info, items, cfg
    )

    badge = format_release_badge(file_info["release_type"])
    print(
        f"  {cfg.singular:<9}: {c(result['name'], accent, Color.BOLD)} "
        f"by {c(result['author'], Color.GRAY)}"
    )
    print(f"  Version  : {c(file_info['version_label'], accent)} {badge}")
    if file_info.get("unstable_fallback"):
        print(
            c(
                f"  [!] Note : No '{cfg.release_channel}' build found — showing newest available "
                f"'{file_info['release_type']}' build.",
                Color.YELLOW,
            )
        )

    gvs = file_info.get("game_versions") or []
    gv_display = ", ".join(str(v) for v in gvs[:20]) + (f" (+{len(gvs) - 20} more)" if len(gvs) > 20 else "")
    is_compat = _check_spec_compatibility(file_info, cfg)
    if gvs:
        print(f"  Tagged MC: {c(gv_display, Color.CYAN if is_compat else Color.YELLOW)}")
    else:
        print(f"  Tagged MC: {c('(none listed)', Color.YELLOW)}")

    if not is_compat:
        print(
            c(
                f"\n  [!] VERSION WARNING: This file is NOT tagged compatible with MC {cfg.mc_version}!"
                + (" Check pack_format compatibility after installing." if cfg.key != "mods" else " It may crash Minecraft."),
                Color.YELLOW,
                Color.BOLD,
            )
        )

    print(f"  File     : {c(file_info['filename'], Color.BOLD)}")
    print(f"  Folder   : {c(str(cfg.directory), Color.GRAY)}")
    print(f"  Page     : {c(file_info['page_url'], Color.BLUE)}")

    chk = g("✓", "+")
    if cfg.check_dependencies:
        total_deps = len(installed_deps) + len(missing_deps) + len(unavailable_deps)
        if total_deps:
            print(f"\n  {c(f'Required Dependencies ({total_deps}):', Color.BOLD)}")
            for dep in installed_deps:
                local = dep["local_item"]
                print(
                    f"    {c(chk, Color.CYAN, Color.BOLD)} {c(dep['name'], Color.CYAN)}  "
                    f"{c('already installed (' + local['installed_version'] + ')', Color.GRAY)}"
                )
            for dep in missing_deps:
                dep_badge = format_release_badge(dep["release_type"])
                action = (
                    "UPGRADE REQUIRED (incompatible local version)"
                    if dep.get("incompat_reason")
                    else "MISSING — will install automatically"
                )
                print(
                    f"    {c('+', Color.GREEN, Color.BOLD)} {c(dep['name'], Color.GREEN, Color.BOLD)}  "
                    f"{c(dep['version_label'], Color.GREEN)} {dep_badge}  "
                    f"{c(action, Color.YELLOW)}"
                )
            for dep in unavailable_deps:
                print(
                    f"    {c('!', Color.RED, Color.BOLD)} {c(dep['name'], Color.RED, Color.BOLD)}  "
                    f"{c(dep['reason'], Color.GRAY)}"
                )
                if dep.get("url"):
                    print(f"        {c(dep['url'], Color.BLUE)}")
        else:
            print(f"  Deps     : {c('None required', Color.GRAY)}")

    if not file_info["download_url"]:
        reason = (
            "Direct API download is disabled by the author on CurseForge."
            if platform == "curseforge"
            else "No direct download URL was provided by Modrinth."
        )
        print(c(f"\n  [!] {reason}", Color.YELLOW, Color.BOLD))
        print(f"      Download manually here: {c(file_info['page_url'], Color.BLUE)}\n")
        return

    if unavailable_deps:
        print(
            c(
                "\n  [!] WARNING: One or more required dependencies could NOT be resolved or downloaded.",
                Color.RED,
                Color.BOLD,
            )
        )
        print(
            c(
                "      Installing without them may prevent Minecraft from launching.",
                Color.RED,
            )
        )

    dest_path = cfg.directory / file_info["filename"]
    if dest_path.exists() and not file_info.get("replaces_path"):
        print(
            c(
                f"\n  [!] {dest_path.name} already exists in {cfg.directory.name}{os.sep} (will back up first).",
                Color.YELLOW,
            )
        )

    verb = "Replace existing with" if file_info.get("replaces_path") else "Install"
    try:
        if unavailable_deps:
            if missing_deps:
                prompt = (
                    f"\n  Force {verb.lower()} {result['name']} + {len(missing_deps)} available dep(s) "
                    f"WITHOUT {len(unavailable_deps)} unavailable dep(s)? (y = force / n = cancel): "
                )
            else:
                prompt = (
                    f"\n  Force {verb.lower()} {result['name']} WITHOUT {len(unavailable_deps)} "
                    f"missing required dep(s)? (y = force / n = cancel): "
                )
        elif missing_deps:
            dep_word = "dependency" if len(missing_deps) == 1 else "dependencies"
            prompt = (
                f"\n  {verb} {result['name']} + {len(missing_deps)} {dep_word}? "
                f"(y = install all / o = {cfg.singular.lower()} only / n = cancel): "
            )
        else:
            prompt = (
                f"\n  {verb} {result['name']} into {cfg.directory.name}{os.sep}? (y/n): "
            )
        confirm = input(c(prompt, Color.BOLD)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return

    if confirm in ("y", "yes"):
        install_files_batch([file_info] + missing_deps, items, cfg, require_all=True)
    elif confirm in ("o", "only") and missing_deps and not unavailable_deps:
        install_files_batch([file_info], items, cfg, require_all=True)
    else:
        print(c("  Cancelled.\n", Color.GRAY))


def _sort_search_results(results: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Rank combined Modrinth + CurseForge results by relevance first, then downloads."""
    q_low = query.strip().lower()
    q_norm = normalize_id(query)

    def _score(res: dict[str, Any]) -> tuple[int, int]:
        name_low = res["name"].strip().lower()
        slug_norm = normalize_id(res["slug"])
        if name_low == q_low or slug_norm == q_norm:
            tier = 0
        elif name_low.startswith(q_low) or slug_norm.startswith(q_norm):
            tier = 1
        elif q_low in name_low or q_norm in slug_norm:
            tier = 2
        else:
            tier = 3
        return (tier, -res["downloads"])

    return sorted(results, key=_score)


def run_catalog_search(
    query: str,
    cfg: ContentConfig,
    ignore_version: bool = False,
    page: int = 0,
    search_mr: bool = True,
    search_cf: bool = True,
) -> tuple[list[dict[str, Any]], int, int]:
    """
    Query Modrinth and CurseForge catalogs concurrently for one category and page.
    Returns `(combined_sorted_results, modrinth_count, curseforge_count)`.
    """
    mr_results: list[dict[str, Any]] = []
    cf_results: list[dict[str, Any]] = []
    offset = page * SEARCH_PAGE_SIZE

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mr = (
            pool.submit(search_modrinth_catalog, query, cfg, SEARCH_PAGE_SIZE, offset, ignore_version)
            if search_mr
            else None
        )
        fut_cf = (
            pool.submit(
                search_curseforge_catalog,
                query,
                cfg,
                CURSEFORGE_API_KEY,
                SEARCH_PAGE_SIZE,
                offset,
                ignore_version,
            )
            if (search_cf and CURSEFORGE_API_KEY)
            else None
        )

        if fut_mr:
            try:
                mr_results = fut_mr.result()
            except Exception as err:
                print(c(f"  [!] Modrinth search failed: {err}", Color.RED))

        if fut_cf:
            try:
                cf_results = fut_cf.result()
            except Exception as err:
                print(c(f"  [!] CurseForge search failed: {err}", Color.RED))
        elif search_cf and not CURSEFORGE_API_KEY:
            print(
                c(
                    "  [!] Skipping CurseForge search (no API key — get one at https://console.curseforge.com/).",
                    Color.YELLOW,
                )
            )

    combined = _sort_search_results(mr_results + cf_results, query)
    return combined, len(mr_results), len(cf_results)


def search_and_install_category(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Interactive paginated catalog search & transactional downloader locked to `cfg`."""
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]
    scope_desc = (
        f"MC {cfg.mc_version} {g('•', '|')} {cfg.modrinth_loaders[0].upper()}"
        if cfg.key == "mods"
        else f"MC {cfg.mc_version}"
    )

    print("\n" + c(rule(heavy=True), Color.BLUE, Color.BOLD))
    print(c(f"  SEARCH & DOWNLOAD NEW {cfg.label.upper()} ({scope_desc})", Color.BLUE, Color.BOLD))
    print(c(f"  Install folder: {cfg.directory}", Color.GRAY))
    print(c(rule(heavy=True), Color.BLUE, Color.BOLD))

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

        page = 0
        used_fallback = False

        while True:
            print(
                c(
                    f"\n  Searching {cfg.label} (page {page + 1}) for \"{query}\"...",
                    Color.CYAN,
                )
            )
            results, mr_count, cf_count = run_catalog_search(
                query, cfg, ignore_version=used_fallback, page=page
            )

            # Offer version fallback per platform if EITHER active catalog returned zero results on page 1.
            if page == 0 and not used_fallback and cfg.allow_version_fallback:
                mr_empty = mr_count == 0
                cf_empty = bool(CURSEFORGE_API_KEY) and cf_count == 0
                if mr_empty and cf_empty:
                    print(
                        c(
                            f"  No {cfg.label.lower()} tagged for MC {cfg.mc_version} matched \"{query}\".",
                            Color.YELLOW,
                        )
                    )
                    try:
                        fb = input(
                            c("  Search across ALL Minecraft versions instead? (y/n): ", Color.BOLD)
                        ).strip().lower()
                    except (KeyboardInterrupt, EOFError):
                        print()
                        return
                    if fb in ("y", "yes"):
                        used_fallback = True
                        results, mr_count, cf_count = run_catalog_search(
                            query, cfg, ignore_version=True, page=0
                        )
                elif mr_empty or cf_empty:
                    empty_name = "Modrinth" if mr_empty else "CurseForge"
                    try:
                        fb = input(
                            c(
                                f"  {empty_name} had no MC {cfg.mc_version} matches. "
                                f"Also search {empty_name} across all versions? (y/n): ",
                                Color.BOLD,
                            )
                        ).strip().lower()
                    except (KeyboardInterrupt, EOFError):
                        print()
                        return
                    if fb in ("y", "yes"):
                        extra_res, ex_mr, ex_cf = run_catalog_search(
                            query,
                            cfg,
                            ignore_version=True,
                            page=0,
                            search_mr=mr_empty,
                            search_cf=cf_empty,
                        )
                        seen = {(r["platform"], r["id"]) for r in results}
                        for er in extra_res:
                            if (er["platform"], er["id"]) not in seen:
                                results.append(er)
                                seen.add((er["platform"], er["id"]))
                        results = _sort_search_results(results, query)
                        mr_count += ex_mr
                        cf_count += ex_cf

            if not results:
                if page > 0:
                    print(c("  No more results on this page.\n", Color.YELLOW))
                    page -= 1
                    continue
                print(c(f"  No {cfg.label.lower()} found matching \"{query}\".\n", Color.YELLOW))
                break

            sep = g("•", "|")
            ver_tag = "all MC versions" if used_fallback else f"MC {cfg.mc_version}"
            print_section_header(
                f"{cfg.label.upper()} RESULTS FOR \"{query}\" (Page {page + 1})",
                len(results),
                Color.BLUE,
                f"{cfg.label} only {sep} {ver_tag}",
            )

            for idx, res in enumerate(results, start=1):
                is_mr = res["platform"] == "modrinth"
                plat_badge = (
                    c("[Modrinth]", Color.GREEN, Color.BOLD)
                    if is_mr
                    else c("[CurseForge]", Color.MAGENTA, Color.BOLD)
                )
                matched, match_kind = find_installed_item(
                    items,
                    res["platform"],
                    project_id=res["id"],
                    slug=res["slug"],
                    title=res["name"],
                    allow_fuzzy_pack_stem=(cfg.key != "mods"),
                )
                if matched and match_kind == "probable_stem":
                    inst_badge = f" {c('[MAYBE INSTALLED]', Color.YELLOW, Color.BOLD)}"
                elif matched:
                    inst_badge = f" {c('[INSTALLED]', Color.CYAN, Color.BOLD)}"
                else:
                    inst_badge = ""
                fb_badge = (
                    f" {c('[ALL VER]', Color.YELLOW)}" if res.get("ignore_version") else ""
                )
                dl_str = format_downloads(res["downloads"])

                author_meta = f"by {res['author']} {sep} {dl_str} downloads"
                print(
                    f"  {c(f'[{idx:>2}]', Color.BOLD)} {plat_badge} "
                    f"{c(res['name'], Color.BOLD)}{inst_badge}{fb_badge}  "
                    f"{c(author_meta, Color.GRAY)}"
                )
                if res["summary"]:
                    print(f"       {c(truncate(res['summary'], max(40, term_width() - 10)), Color.DIM)}")

            has_next = mr_count == SEARCH_PAGE_SIZE or cf_count == SEARCH_PAGE_SIZE
            nav_hints = []
            if has_next:
                nav_hints.append("'n' next")
            if page > 0:
                nav_hints.append("'p' prev")
            nav_hints.extend(["'s' search again", "Enter back"])
            print()

            stay_on_page = True
            while stay_on_page:
                try:
                    pick = input(
                        c(
                            f"  Pick (1-{len(results)}) to install, {', '.join(nav_hints)}: ",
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
                    stay_on_page = False
                    page = -1
                    break
                if pick == "n" and has_next:
                    page += 1
                    stay_on_page = False
                    break
                if pick == "p" and page > 0:
                    page -= 1
                    stay_on_page = False
                    break

                num = parse_positive_int(pick)
                if num is not None and 1 <= num <= len(results):
                    install_search_result(results[num - 1], items, cfg)
                else:
                    print(
                        c(
                            f"  Invalid selection. Enter 1-{len(results)}, 's', or press Enter.",
                            Color.YELLOW,
                        )
                    )

            if page < 0:
                break


# ==============================================================================
# FEATURE: AUTO-UPDATER (PREVIEW, DEPENDENCY CHECK, ROLLBACK, SAFE BACKUPS)
# ==============================================================================
def update_items_from_platform(
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    platform: str,
) -> None:
    """
    Preview, confirm, resolve required mod dependencies, and atomically apply updates
    from `platform` ('modrinth' or 'curseforge') with collision protection and rollback.
    """
    sync_category_items(cfg, cat_state)
    plat_checked_key = "mr_checked" if platform == "modrinth" else "cf_checked"
    if not cat_state.get(plat_checked_key):
        run_update_check(cfg, cat_state)

    items: list[dict[str, Any]] = cat_state["items"]
    if not items:
        return

    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    other_platform = "curseforge" if platform == "modrinth" else "modrinth"
    other_label = "CurseForge" if platform == "modrinth" else "Modrinth"
    accent = Color.GREEN if platform == "modrinth" else Color.MAGENTA
    chk, cross, arrow = g("✓", "+"), g("✗", "x"), g("→", "->")

    to_update = sorted(
        (m for m in items if has_platform_update(m[platform])),
        key=lambda m: m["name"].lower(),
    )
    already_latest: list[dict[str, Any]] = []
    no_dev_update: list[dict[str, Any]] = []
    other_platform_only: list[dict[str, Any]] = []
    unknown_items: list[dict[str, Any]] = []
    lookup_failed_items: list[dict[str, Any]] = []
    failed_or_manual: list[tuple[dict[str, Any], str, str]] = []
    updated_ok: list[tuple[dict[str, Any], str]] = []

    print("\n" + c(rule(heavy=True), accent, Color.BOLD))
    print(
        c(
            f"  UPDATING {cfg.label.upper()} WITH {platform_label.upper()} "
            f"(MC {cfg.mc_version} • {cfg.release_channel})",
            accent,
            Color.BOLD,
        )
    )
    print(c(rule(heavy=True), accent, Color.BOLD))

    downloadable_queue: list[tuple[dict[str, Any], str, str]] = []
    default_ext = cfg.extensions[0]

    for item in to_update:
        info = item[platform]
        dl_url = info.get("download_url")
        raw_dl_name = info.get("download_filename") or f"{item['name']}{default_ext}"
        dl_filename = sanitize_filename(raw_dl_name, f"{item['name']}{default_ext}")
        if not dl_url:
            badge = format_release_badge(info["release_type"])
            reason = (
                "Third-party downloads disabled by author on CurseForge"
                if platform == "curseforge"
                else "No direct download URL provided by Modrinth"
            )
            print(
                f"  [!] {c(item['name'], Color.BOLD)} "
                f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                f"{c('MANUAL DOWNLOAD REQUIRED', Color.YELLOW, Color.BOLD)}"
            )
            failed_or_manual.append((item, reason, info["url"]))
        else:
            downloadable_queue.append((item, dl_url, dl_filename))

    if downloadable_queue:
        # Check filename collisions BEFORE touching any file on disk.
        claimed_targets: dict[str, dict[str, Any]] = {}
        collision_free_queue: list[tuple[dict[str, Any], str, str]] = []
        existing_by_path = {
            os.path.normcase(str(it["path"].resolve())): it for it in items
        }

        for item, dl_url, dl_filename in downloadable_queue:
            dest_path = cfg.directory / dl_filename
            dest_key = os.path.normcase(str(dest_path.resolve()))
            old_key = os.path.normcase(str(item["path"].resolve()))

            # Collision with another file already in the folder that isn't this item.
            if dest_path.exists() and dest_key != old_key:
                owner = existing_by_path.get(dest_key)
                owner_name = owner["name"] if owner else dest_path.name
                failed_or_manual.append(
                    (
                        item,
                        f"Filename conflict: '{dl_filename}' already belongs to '{owner_name}'",
                        item[platform]["url"],
                    )
                )
                continue

            if dest_key in claimed_targets:
                failed_or_manual.append(
                    (
                        item,
                        f"Batch filename conflict with '{claimed_targets[dest_key]['name']}' ({dl_filename})",
                        item[platform]["url"],
                    )
                )
                continue

            claimed_targets[dest_key] = item
            collision_free_queue.append((item, dl_url, dl_filename))

        downloadable_queue = collision_free_queue

    if downloadable_queue:
        # Resolve required dependencies for mods being updated.
        update_deps: list[dict[str, Any]] = []
        update_unavail_deps: list[dict[str, Any]] = []
        dep_blockers: dict[int, list[dict[str, Any]]] = {}

        if cfg.check_dependencies:
            print(c("\n  Checking required dependencies for updates...", Color.CYAN))
            planned_pids = {
                item[platform]["project_id" if platform == "modrinth" else "mod_id"]
                for item, _, _ in downloadable_queue
            }
            seen_dep_keys: set[tuple[str, str | int]] = set()
            seen_unavail_keys: set[tuple[str, str]] = set()

            for item, _, _ in downloadable_queue:
                info = item[platform]
                root_spec = {
                    "platform": platform,
                    "project_id": info["project_id" if platform == "modrinth" else "mod_id"],
                    "version_id": info.get("version_id"),
                    "page_url": info["url"],
                    "raw_deps": info.get("raw_deps") or [],
                }
                if not root_spec["raw_deps"]:
                    continue
                _, m_deps, u_deps = resolve_required_dependencies(
                    root_spec, items, cfg, planned_project_ids=planned_pids
                )
                for d in m_deps:
                    dk = (d["platform"], d["project_id"])
                    if dk not in seen_dep_keys:
                        seen_dep_keys.add(dk)
                        update_deps.append(d)
                if u_deps:
                    dep_blockers[id(item)] = u_deps
                    for u in u_deps:
                        uk = (u["name"], u["reason"])
                        if uk not in seen_unavail_keys:
                            seen_unavail_keys.add(uk)
                            update_unavail_deps.append(u)

        # Always preview & confirm the batch before modifying any file.
        print(f"\n  {c(f'Planned Updates ({len(downloadable_queue)}):', Color.BOLD)}")
        for item, _, dl_filename in downloadable_queue:
            info = item[platform]
            badge = format_release_badge(info["release_type"])
            blocker = c(" [MISSING DEP]", Color.RED, Color.BOLD) if id(item) in dep_blockers else ""
            print(
                f"    {arrow} {c(item['name'], accent, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)} -> {c(info['latest_version'], accent)} "
                f"{badge}{blocker}  {c('(' + dl_filename + ')', Color.DIM)}"
            )

        if update_deps:
            print(f"\n  {c(f'New / Upgraded Dependencies ({len(update_deps)}):', Color.BOLD)}")
            for dep in update_deps:
                db = format_release_badge(dep["release_type"])
                print(
                    f"    + {c(dep['name'], Color.GREEN, Color.BOLD)}  "
                    f"{c(dep['version_label'], Color.GREEN)} {db}"
                )

        if update_unavail_deps:
            print(f"\n  {c(f'Unavailable Required Dependencies ({len(update_unavail_deps)}):', Color.RED, Color.BOLD)}")
            for u in update_unavail_deps:
                print(f"    ! {c(u['name'], Color.RED, Color.BOLD)}  {c(u['reason'], Color.GRAY)}")
                if u.get("url"):
                    print(f"        {c(u['url'], Color.BLUE)}")

        try:
            if update_unavail_deps:
                prompt = (
                    "\n  Proceed? (y = update safe items only / f = force all incl. missing deps / n = cancel): "
                )
            elif update_deps:
                prompt = (
                    f"\n  Apply {len(downloadable_queue)} update(s) + {len(update_deps)} dep(s)? "
                    "(y = all / o = updates only / n = cancel): "
                )
            else:
                prompt = f"\n  Apply {len(downloadable_queue)} update(s)? (y/n): "
            confirm = input(c(prompt, Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if confirm not in ("y", "yes", "o", "only", "f", "force"):
            print(c("  Cancelled. No files were changed.\n", Color.GRAY))
            return

        install_deps_too = bool(update_deps) and confirm in ("y", "yes", "f", "force")
        if update_unavail_deps and confirm in ("y", "yes"):
            skipped_safe = [
                it for it, _, _ in downloadable_queue if id(it) in dep_blockers
            ]
            for it in skipped_safe:
                failed_or_manual.append(
                    (it, "Skipped due to unavailable required dependency", it[platform]["url"])
                )
            downloadable_queue = [
                t for t in downloadable_queue if id(t[0]) not in dep_blockers
            ]
            # Re-check deps aren't orphaned — only install deps still needed or skip cleanly.
            if not downloadable_queue:
                print(c("\n  No updates remaining after skipping blocked items.\n", Color.YELLOW))
                return

        # Step 1: Ensure directories exist safely.
        try:
            cfg.directory.mkdir(parents=True, exist_ok=True)
            backup_dir = create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_{platform}")
        except OSError as err:
            print(c(f"\n  [!] Could not prepare update/backup directories: {err}\n", Color.RED))
            return

        print(c(f"\n  Old files will be backed up to: {backup_dir}\n", Color.GRAY))

        # Step 2: Install any required dependencies transactionally FIRST.
        if install_deps_too and update_deps:
            print(c("  Installing required dependencies first...", Color.CYAN))
            deps_ok = install_files_batch(update_deps, items, cfg, require_all=True)
            if not deps_ok:
                print(
                    c(
                        "  [!] Aborting updates because required dependencies failed to install.\n",
                        Color.RED,
                        Color.BOLD,
                    )
                )
                cleanup_empty_dir(backup_dir)
                return

        # Step 3: Download updates concurrently to guaranteed-unique temp paths.
        active_temps: list[Path] = []
        temp_lock = threading.Lock()
        aborted = False

        def download_task(
            task: tuple[dict[str, Any], str, str],
        ) -> tuple[dict[str, Any], Path | None, Path, str | None]:
            item, dl_url, dl_filename = task
            info = item[platform]
            dest_path = cfg.directory / dl_filename
            temp_path = make_unique_temp_path(cfg.directory, dl_filename)
            with temp_lock:
                active_temps.append(temp_path)
            try:
                download_file(
                    dl_url,
                    temp_path,
                    expected_hash=info.get("hash_value"),
                    hash_algo=info.get("hash_algo"),
                    validate_zip=dl_filename.lower().endswith((".zip", ".jar")),
                )
                return item, temp_path, dest_path, None
            except Exception as err:
                temp_path.unlink(missing_ok=True)
                return item, None, dest_path, str(err)

        workers = min(DOWNLOAD_WORKERS, len(downloadable_queue))
        downloaded_updates: list[tuple[dict[str, Any], Path, Path]] = []

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(download_task, task) for task in downloadable_queue]
                for idx, fut in enumerate(as_completed(futures), start=1):
                    item, temp_path, dest_path, err = fut.result()
                    info = item[platform]
                    badge = format_release_badge(info["release_type"])
                    if err or not temp_path:
                        print(
                            f"  [{idx}/{len(downloadable_queue)}] {c(item['name'], Color.BOLD)} "
                            f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                            f"{c(f'FAILED {cross}', Color.RED, Color.BOLD)}  {c(err or '', Color.GRAY)}"
                        )
                        failed_or_manual.append((item, err or "Download failed", info["url"]))
                    else:
                        downloaded_updates.append((item, temp_path, dest_path))
        except (KeyboardInterrupt, BaseException):
            aborted = True
            print(c("\n  [!] Update interrupted — cleaning up temporary files...", Color.YELLOW))
        finally:
            if aborted:
                for tp in active_temps:
                    try:
                        tp.unlink(missing_ok=True)
                    except OSError:
                        pass

        if aborted:
            cleanup_empty_dir(backup_dir)
            return

        # Step 4: Atomically commit each update with automatic backup rollback on failure.
        for item, temp_path, dest_path in downloaded_updates:
            info = item[platform]
            badge = format_release_badge(info["release_type"])
            old_path: Path = item["path"]
            try:
                atomic_replace_with_backup(
                    old_path=old_path,
                    temp_path=temp_path,
                    dest_path=dest_path,
                    backup_dir=backup_dir,
                    allow_overwrite_dest=False,
                )

                meta = read_item_metadata(dest_path, cfg)
                new_ver = meta["version"]
                if is_generic_version(new_ver):
                    new_ver = info["latest_version"]

                # Rebuild clean platform metadata (never leave stale hashes/links or fake the other platform!).
                fresh_spec = {
                    "platform": platform,
                    "project_id": info["project_id" if platform == "modrinth" else "mod_id"],
                    "version_id": info.get("version_id"),
                    "file_id": info.get("file_id"),
                    "version_label": info["latest_version"],
                    "release_type": info["release_type"],
                    "game_versions": info.get("game_versions") or [cfg.mc_version],
                    "page_url": info["url"],
                    "hash_value": info.get("hash_value"),
                    "hash_algo": info.get("hash_algo"),
                    "raw_deps": info.get("raw_deps") or [],
                }

                item["path"] = dest_path
                item["filename"] = dest_path.name
                item["name"] = meta["name"]
                item["item_id"] = meta["item_id"]
                item["provides"] = meta["provides"]
                item["mod_entries"] = meta["mod_entries"]
                item["pack_formats"] = meta["pack_formats"]
                item["meta_error"] = meta["meta_error"]
                item["scan_error"] = None
                item["file_sig"] = _file_signature(dest_path)
                item["installed_version"] = new_ver
                item["sha512"] = info.get("hash_value") if info.get("hash_algo") == "sha512" else None
                item["cf_fingerprint"] = None
                item["updated_via"] = platform_label
                item[platform] = _build_platform_record_from_spec(fresh_spec, cfg)
                # Clear the other platform's record because the file on disk has changed.
                item[other_platform] = None

                print(
                    f"  {chk} {c(item['name'], Color.BOLD)} "
                    f"{c('-> ' + info['latest_version'], accent)} {badge} ... "
                    f"{c(f'UPDATED {chk}', Color.GREEN, Color.BOLD)}"
                )
                updated_ok.append((item, info["latest_version"]))
            except Exception as fs_err:
                temp_path.unlink(missing_ok=True)
                print(
                    f"  {cross} {c(item['name'], Color.BOLD)} ... "
                    f"{c(f'FAILED (original preserved) {cross}', Color.RED, Color.BOLD)}"
                )
                failed_or_manual.append((item, str(fs_err), info["url"]))

        cleanup_empty_dir(backup_dir)
    else:
        print(
            c(
                f"  No downloadable {cfg.mc_version} {cfg.label.lower()} updates found on {platform_label}.",
                Color.YELLOW,
            )
        )

    # Classify all remaining items accurately (other-platform updates checked FIRST!).
    updated_ids = {id(m) for m, _ in updated_ok}
    failed_ids = {id(m) for m, _, _ in failed_or_manual}

    for item in sorted(items, key=lambda m: m["name"].lower()):
        if id(item) in updated_ids or id(item) in failed_ids or item.get("is_dir"):
            continue

        plat_info = item[platform]
        other_info = item[other_platform]

        if has_platform_update(other_info):
            other_platform_only.append(item)
        elif (plat_info and plat_info["status"] == "up_to_date") or (
            other_info and other_info["status"] == "up_to_date"
        ):
            already_latest.append(item)
        elif not plat_info and not other_info:
            if item.get("scan_error") or cat_state.get("mr_error") or cat_state.get("cf_error"):
                lookup_failed_items.append(item)
            else:
                unknown_items.append(item)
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
                f"  {chk} {c(item['name'], Color.GREEN, Color.BOLD)}  "
                f"{c('-> ' + new_ver, Color.GRAY)}  {c('(' + item['filename'] + ')', Color.DIM)}"
            )

    if failed_or_manual:
        print_section_header(
            "SKIPPED / MANUAL / CONFLICT",
            len(failed_or_manual),
            Color.YELLOW,
            "Review these items manually",
        )
        for item, reason, url in failed_or_manual:
            print(f"  ! {c(item['name'], Color.YELLOW, Color.BOLD)}  {c(reason, Color.GRAY)}")
            print(f"      {c(url, Color.BLUE)}")

    if other_platform_only:
        print_section_header(
            f"AVAILABLE ON {other_label.upper()} (FROM LAST CHECK)",
            len(other_platform_only),
            Color.YELLOW,
            f"Run the {other_label} update option (re-check if files changed)",
        )
        for item in other_platform_only:
            other_info = item[other_platform]
            print(
                f"  {arrow} {c(item['name'], Color.YELLOW, Color.BOLD)}  "
                f"{c(other_info['latest_version'], Color.GRAY)}  "
                f"{c(other_info['url'], Color.BLUE)}"
            )

    if no_dev_update:
        print_section_header(
            f"NO {cfg.mc_version} UPDATES RELEASED YET ({cfg.release_channel.upper()})",
            len(no_dev_update),
            Color.RED,
            f"Identified {cfg.label.lower()} waiting for a developer release",
        )
        for item in no_dev_update:
            links = [s["url"] for s in (item["modrinth"], item["curseforge"]) if s]
            note = c(links[0], Color.GRAY) if links else ""
            print(
                f"  {cross} {c(item['name'], Color.RED, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}  {note}"
            )

    if lookup_failed_items:
        print_section_header(
            "COULD NOT VERIFY (API / READ ERROR)",
            len(lookup_failed_items),
            Color.RED,
            "Re-run Check for Updates to retry",
        )
        for item in lookup_failed_items:
            print(f"  ! {c(item['name'], Color.RED)}  {c('(' + item['filename'] + ')', Color.DIM)}")

    if unknown_items:
        print_section_header(
            "UNKNOWN / LOCAL FILES (NOT ON CHECKED PLATFORMS)",
            len(unknown_items),
            Color.GRAY,
            "Not identified as waiting for a developer update",
        )
        for item in unknown_items:
            print(f"  ? {c(item['name'], Color.GRAY)}  {c('(' + item['filename'] + ')', Color.DIM)}")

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
                f"  {chk} {c(item['name'], Color.CYAN, Color.BOLD)}  "
                f"{c(item['installed_version'], Color.GRAY)}{tag}"
            )

    print()


# ==============================================================================
# INTERACTIVE MENUS (MAIN HUB -> DEDICATED CATEGORY WORKSPACES)
# ==============================================================================
def ensure_category_loaded(cfg: ContentConfig, cat_state: dict[str, Any]) -> None:
    """Lazily read lightweight metadata and sync changes when a category menu opens."""
    sync_category_items(cfg, cat_state)


def choose_datapack_target(
    settings: AppSettings, current_cfg: ContentConfig
) -> tuple[ContentConfig, bool]:
    """Let the user choose a world's `datapacks/` folder or a global pack folder."""
    targets = discover_datapack_targets(settings.minecraft_dir)
    settings.datapack_targets = targets
    if not targets:
        print(
            c(
                f"\n  [!] No worlds found under {settings.minecraft_dir / 'saves'}. "
                f"Using {current_cfg.directory}.\n"
                "      (Vanilla Minecraft loads datapacks per world under saves/<WorldName>/datapacks.)\n",
                Color.YELLOW,
            )
        )
        return current_cfg, False

    print("\n" + c(rule(heavy=False), Color.CYAN))
    print(c("  SELECT DATA PACK FOLDER / WORLD", Color.CYAN, Color.BOLD))
    print(c(rule(heavy=False), Color.CYAN))
    for idx, (label, path) in enumerate(targets, start=1):
        active = "  " + c("[CURRENT]", Color.GREEN, Color.BOLD) if same_path(path, current_cfg.directory) else ""
        print(
            f"  {c(f'[{idx:>2}]', Color.CYAN, Color.BOLD)} {label}{active}  "
            f"{c(str(path), Color.DIM)}"
        )
    print(f"  {c('[ 0]', Color.GRAY, Color.BOLD)} Keep current ({current_cfg.directory})")
    print()

    while True:
        try:
            pick = input(c(f"  Choose target (0-{len(targets)}): ", Color.BOLD)).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return current_cfg, False
        if not pick or pick == "0":
            return current_cfg, False
        num = parse_positive_int(pick)
        if num is not None and 1 <= num <= len(targets):
            chosen_path = targets[num - 1][1]
            if same_path(chosen_path, current_cfg.directory):
                return current_cfg, False
            return replace(current_cfg, directory=chosen_path), True
        print(c(f"  Invalid choice. Enter 0-{len(targets)}.", Color.YELLOW))


def _format_update_badge(items: list[dict[str, Any]], platform: str, checked: bool) -> str:
    """Format accurate menu badge separating auto-downloadable from manual updates."""
    if platform == "curseforge" and not CURSEFORGE_API_KEY:
        return c("API key not set", Color.RED)
    if not checked:
        return c("checks updates first", Color.GRAY)

    total = sum(1 for m in items if has_platform_update(m[platform]))
    auto = sum(1 for m in items if has_auto_update(m[platform]))
    manual = total - auto
    color = Color.GREEN if platform == "modrinth" else Color.MAGENTA

    if total == 0:
        return c("0 available", Color.GRAY)
    if manual > 0 and auto > 0:
        return c(f"{auto} auto, {manual} manual", color, Color.BOLD)
    if manual > 0:
        return c(f"{manual} manual only", Color.YELLOW, Color.BOLD)
    return c(f"{auto} available", color, Color.BOLD)


def run_category_menu(cfg: ContentConfig, cat_state: dict[str, Any], settings: AppSettings) -> ContentConfig:
    """Display the dedicated workspace menu for a single content category."""
    ensure_category_loaded(cfg, cat_state)

    while True:
        sync_category_items(cfg, cat_state)
        items: list[dict[str, Any]] = cat_state["items"]
        checked: bool = bool(cat_state["checked"])
        mr_badge = _format_update_badge(items, "modrinth", bool(cat_state.get("mr_checked")))
        cf_badge = _format_update_badge(items, "curseforge", bool(cat_state.get("cf_checked")))
        check_badge = (
            c("re-scan & refresh", Color.GRAY)
            if checked
            else c("Modrinth + CurseForge" if CURSEFORGE_API_KEY else "Modrinth", Color.YELLOW)
        )

        sep = g("•", "|")
        folder_label = (
            f"{cfg.directory.parent.name}{os.sep}{cfg.directory.name}{os.sep}"
            if cfg.key == "datapacks" and cfg.directory.name.lower() == "datapacks"
            else f"{cfg.directory.name}{os.sep}"
        )

        print(c(rule(heavy=False), cfg.accent_color))
        print(
            c(
                f"  {cfg.label.upper()} MANAGER  (MC {cfg.mc_version} {sep} {folder_label} {sep} {cfg.release_channel})",
                cfg.accent_color,
                Color.BOLD,
            )
        )
        print(c(rule(heavy=False), cfg.accent_color))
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
            f"Download New {c(f'{cfg.label:<22}', Color.BLUE, Color.BOLD)} ({c(f'{cfg.label} only {sep} {cfg.mc_version}', Color.GRAY)})"
        )
        print(
            f"  {c('[6]', Color.RED, Color.BOLD)} "
            f"Delete Local {c(f'{cfg.label:<22}', Color.RED, Color.BOLD)} ({c(f'{len(items)} installed', Color.GRAY)})"
        )
        if cfg.key == "datapacks":
            print(
                f"  {c('[w]', Color.CYAN, Color.BOLD)} Switch World / Data Pack Folder"
            )
        print(f"  {c('[7]', Color.GRAY, Color.BOLD)} Back to Main Menu")
        print()

        try:
            valid = "1-7, w" if cfg.key == "datapacks" else "1-7"
            choice = input(c(f"  Select an option ({valid}): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return cfg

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
        elif choice == "w" and cfg.key == "datapacks":
            new_cfg, changed = choose_datapack_target(settings, cfg)
            if changed:
                cfg = new_cfg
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
                print(c(f"\n  Switched Data Packs folder to: {cfg.directory}\n", Color.GREEN))
        elif choice == "7":
            print()
            return cfg
        else:
            print(c(f"\n  Invalid choice. Please enter {valid}.\n", Color.YELLOW))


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


def run_main_menu(settings: AppSettings) -> None:
    """Top-level hub for selecting between Mods, Resource Packs, Data Packs, and Shaders."""
    states: dict[str, dict[str, Any]] = {
        cfg.key: _new_category_state() for cfg in settings.content_types
    }
    sep = g("•", "|")

    while True:
        loader_display = (
            settings.modrinth_loader.upper() if settings.modrinth_loader else "PACKS ONLY"
        )
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print(
            c(
                f"  MINECRAFT {settings.mc_version} ({loader_display}) CONTENT MANAGER "
                f"[{settings.release_channel.upper()}]",
                Color.CYAN,
                Color.BOLD,
            )
        )
        print(c(f"  Root: {settings.minecraft_dir}", Color.GRAY))
        print(c(f"  Backups: {settings.backup_root.name}{os.sep}", Color.GRAY))
        print(c(rule(heavy=True), Color.CYAN, Color.BOLD))

        for idx, cfg in enumerate(settings.content_types, start=1):
            st = states[cfg.key]
            if st["loaded"]:
                sync_category_items(cfg, st)
                count = len(st["items"])
            else:
                count = count_local_files(cfg)

            if st["checked"]:
                auto_upd = sum(
                    1
                    for m in st["items"]
                    if has_auto_update(m["modrinth"]) or has_auto_update(m["curseforge"])
                )
                manual_upd = sum(
                    1
                    for m in st["items"]
                    if (has_platform_update(m["modrinth"]) or has_platform_update(m["curseforge"]))
                    and not (has_auto_update(m["modrinth"]) or has_auto_update(m["curseforge"]))
                )
                if auto_upd and manual_upd:
                    extra = f"  {sep}  {c(f'{auto_upd} auto, {manual_upd} manual', Color.GREEN, Color.BOLD)}"
                elif auto_upd:
                    extra = f"  {sep}  {c(f'{auto_upd} update(s)', Color.GREEN, Color.BOLD)}"
                elif manual_upd:
                    extra = f"  {sep}  {c(f'{manual_upd} manual', Color.YELLOW, Color.BOLD)}"
                else:
                    extra = f"  {sep}  {c('checked', Color.CYAN)}"
            elif st.get("mr_error") or st.get("cf_error"):
                extra = f"  {sep}  {c('check error', Color.RED)}"
            else:
                extra = ""

            folder_str = (
                f"{cfg.directory.parent.name}{os.sep}{cfg.directory.name}{os.sep}"
                if cfg.key == "datapacks" and cfg.directory.name.lower() == "datapacks"
                else f"{cfg.directory.name}{os.sep}"
            )
            if cfg.directory.exists() and cfg.directory.is_dir():
                folder_note = c(folder_str, Color.DIM)
            elif cfg.directory.exists():
                folder_note = c(f"{folder_str} (not a dir!)", Color.RED)
            else:
                folder_note = c(f"{folder_str} (new)", Color.YELLOW)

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
            idx = int(choice) - 1
            cfg = settings.content_types[idx]

            # If user skipped loader at startup and now enters Mods, prompt once.
            if cfg.key == "mods" and settings.modrinth_loader is None:
                loader, cf_id = prompt_for_loader(allow_skip=False)
                settings.modrinth_loader = loader
                settings.curseforge_loader_id = cf_id
                cfg = build_mods_config(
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
            if cfg.key == "datapacks" and not CUSTOM_DATAPACKS_DIR:
                targets = discover_datapack_targets(settings.minecraft_dir)
                if len(targets) > 1 and not states[cfg.key]["loaded"]:
                    new_cfg, changed = choose_datapack_target(settings, cfg)
                    if changed:
                        cfg = new_cfg
                        settings.content_types[idx] = cfg

            print()
            updated_cfg = run_category_menu(cfg, states[cfg.key], settings)
            settings.content_types[idx] = updated_cfg
        elif choice == "5":
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            return
        else:
            print(c("\n  Invalid choice. Please enter 1, 2, 3, 4, or 5.", Color.YELLOW))


# ==============================================================================
# ENTRY POINT
# ==============================================================================
def main() -> None:
    init_terminal()
    settings = resolve_startup_settings()
    run_main_menu(settings)


if __name__ == "__main__":
    main()
