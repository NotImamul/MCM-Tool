"""MCM core module: config."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

TARGET_MC_VERSION: str | None = None


MODRINTH_LOADER: str | None = None


CURSEFORGE_LOADER_ID: int | None = None


RELEASE_CHANNEL: str = "release"


CURSEFORGE_API_KEY: str = os.environ.get("CURSEFORGE_API_KEY", "").strip()


CUSTOM_MINECRAFT_DIR: str | None = None


CUSTOM_DATAPACKS_DIR: str | None = None


BACKUP_FOLDER_NAME = "MCM_BACKUPS"


SCAN_WORKERS = 4      # Parallel local disk & hashing threads


NET_WORKERS = 8       # Parallel API metadata/file-list threads


DOWNLOAD_WORKERS = 6  # Parallel file download threads


MODRINTH_HASH_CHUNK = 100


MODRINTH_ID_CHUNK = 50


CF_FINGERPRINT_CHUNK = 100


CF_MOD_ID_CHUNK = 50


SEARCH_PAGE_SIZE = 8


HASH_CHUNK_BYTES = 1024 * 1024


CF_IN_MEMORY_LIMIT = 8 * 1024 * 1024


MCM_VERSION = "2.0.0"

USER_AGENT = f"MinecraftContentManager/{MCM_VERSION} (https://github.com/NotImamul/MCM-Tool)"


LOADER_TO_CF_ID: dict[str, int] = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}


CF_ID_TO_LOADER: dict[int, str] = {v: k for k, v in LOADER_TO_CF_ID.items()}


CF_RELEASE_TYPES: dict[int, str] = {1: "release", 2: "beta", 3: "alpha"}


CF_HASH_ALGOS: dict[int, str] = {1: "sha1", 2: "md5"}


CHANNEL_ALLOWED_TYPES: dict[str, tuple[str, ...]] = {
    "release": ("release",),
    "beta": ("release", "beta"),
    "alpha": ("release", "beta", "alpha"),
    "latest": ("release", "beta", "alpha"),
}


SHADER_MODRINTH_LOADERS: tuple[str, ...] = ("iris", "optifine", "canvas", "vanilla")


MC_VERSION_RE = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)?(?:[-_.]?(?:pre|rc|snapshot)[-_.]?\d+)?|\d{2}w\d{2}[a-z])$",
    re.IGNORECASE,
)


_WINDOWS_BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


_INVALID_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


MCM_CONFIG_FILENAME = "mcm_config.json"


BACKUP_MANIFEST_FILENAME = "mcm_manifest.json"


LOCKFILE_FILENAME = "mcm.lock.json"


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
    config_data: dict[str, Any] = field(default_factory=dict)
    instance_name: str | None = None
    _was_prompted: bool = False


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
