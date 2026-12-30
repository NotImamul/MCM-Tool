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
  - Release-channel preference (`release`, `beta`, `alpha`, `latest`)
  - Create, clone, rename, switch, bookmark, and delete Minecraft instances
  - Safe ANSI color & Unicode handling on Windows, macOS, Linux, and redirected output

Quick Start:
  1. Run: `python mcm.py`
  2. (Optional) Fill in the CONFIGURATION section below to skip the startup prompts.
  3. (Optional) Add a free CurseForge API key from https://console.curseforge.com/
     (Modrinth works automatically with no API key).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import io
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
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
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
#   "latest"  = newest available build regardless of release type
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
    config_data: dict[str, Any] = field(default_factory=dict)
    instance_name: str | None = None
    _was_prompted: bool = False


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
# UI POLISH: BANNER, BREADCRUMBS, SPINNER, PROGRESS BAR, BOXED TABLES & TREE
# ==============================================================================
def _visible_len(text: str) -> int:
    """Return display length ignoring ANSI escape sequences."""
    return len(_ANSI_ESCAPE_RE.sub("", text))


def _pad_visible(text: str, width: int) -> str:
    """Pad `text` on the right with spaces to reach `width` visible columns."""
    pad = max(0, width - _visible_len(text))
    return text + (" " * pad)


def _clip_visible(text: str, width: int) -> str:
    """Truncate plain text cleanly to `width` characters."""
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3].rstrip() + "..."


def format_bytes(num_bytes: int) -> str:
    """Format byte counts concisely (B, KB, MB, GB)."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def print_breadcrumb(*parts: str) -> None:
    """Print a compact navigation breadcrumb bar (e.g., Main > Mods > Search)."""
    arrow = g(" › ", " > ")
    trail = arrow.join(p for p in parts if p)
    print(c(f"  {trail}", Color.DIM))


def print_main_banner(settings: AppSettings, mod_count: int = 0, update_count: int = 0) -> None:
    """Print a compact, narrow-terminal-safe ASCII banner and live status strip."""
    width = term_width()
    sep = g("•", "|")
    loader_disp = (
        settings.modrinth_loader.capitalize() if settings.modrinth_loader else "Packs Only"
    )
    cf_disp = "ON" if CURSEFORGE_API_KEY else "OFF"
    if width >= 56:
        art = [
            "  __  __  ____ __  __ ",
            " |  \\/  |/ ___|  \\/  |",
            " | |\\/| | |   | |\\/| |",
            " | |  | | |___| |  | |",
            " |_|  |_|\\____|_|  |_|  Minecraft Content Manager",
        ]
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        for line in art:
            print(c(_clip_visible(line, width), Color.CYAN, Color.BOLD))
    else:
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print(c("  MCM - Minecraft Content Manager", Color.CYAN, Color.BOLD))

    parts = [
        f"MC {settings.mc_version}",
        loader_disp,
        f"{mod_count} mods",
    ]
    if update_count > 0:
        parts.append(f"{update_count} updates")
    parts.append(f"CF: {cf_disp}")
    parts.append(settings.release_channel)
    if settings.instance_name:
        parts.insert(0, settings.instance_name)
    strip = f" {sep} ".join(parts)
    print(c(f"  {_clip_visible(strip, max(20, width - 2))}", Color.GRAY))
    print(c(rule(heavy=True), Color.CYAN, Color.BOLD))


class Spinner:
    """Threaded Braille/ASCII spinner that cleanly disables itself on non-TTY streams."""

    def __init__(self, message: str) -> None:
        self.message = message
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = bool(getattr(sys.stdout, "isatty", lambda: False)())

    def _run(self) -> None:
        frames = (
            ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
            if _USE_UNICODE
            else ("|", "/", "-", "\\")
        )
        idx = 0
        while not self._stop.is_set():
            frame = frames[idx % len(frames)]
            idx += 1
            text = c(f"\r  {frame} {self.message}", Color.CYAN)
            try:
                sys.stdout.write(text)
                sys.stdout.flush()
            except OSError:
                break
            self._stop.wait(0.08)

    def __enter__(self) -> "Spinner":
        if self._active:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        else:
            print(c(self.message, Color.CYAN))
        return self

    def __exit__(self, *args: object) -> None:
        if self._active:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=0.5)
            clear_w = min(term_width() + 4, len(self.message) + 12)
            try:
                sys.stdout.write("\r" + (" " * clear_w) + "\r")
                sys.stdout.flush()
            except OSError:
                pass


class DownloadProgressTracker:
    """Thread-safe single-line download progress bar (`[████░░░░] 68% 12.4 MB/s 3/5 files`)."""

    def __init__(self, total_files: int) -> None:
        self.total_files = max(1, total_files)
        self.completed_files = 0
        self.bytes_done = 0
        self.bytes_total = 0
        self._known_totals: dict[str, int] = {}
        self._start = time.monotonic()
        self._last_draw = 0.0
        self._lock = threading.Lock()
        self._tty = bool(getattr(sys.stdout, "isatty", lambda: False)())

    def register_total(self, key: str, total_bytes: int) -> None:
        if total_bytes <= 0:
            return
        with self._lock:
            if key not in self._known_totals:
                self._known_totals[key] = total_bytes
                self.bytes_total += total_bytes

    def add_bytes(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self.bytes_done += n
            now = time.monotonic()
            if self._tty and (now - self._last_draw >= 0.08):
                self._last_draw = now
                self._draw_unlocked(now)

    def mark_file_done(self) -> None:
        with self._lock:
            self.completed_files += 1
            if self._tty:
                now = time.monotonic()
                self._last_draw = now
                self._draw_unlocked(now)

    def format_line(self, elapsed: float | None = None) -> str:
        dt = max(0.001, (time.monotonic() - self._start) if elapsed is None else elapsed)
        speed = self.bytes_done / dt
        if self.bytes_total > 0:
            pct = min(100, int((self.bytes_done / self.bytes_total) * 100))
        else:
            pct = min(100, int((self.completed_files / self.total_files) * 100))
        bar_w = max(10, min(20, term_width() - 48))
        filled = int(bar_w * pct / 100)
        fill_ch, empty_ch = g("█", "#"), g("░", ".")
        bar = fill_ch * filled + empty_ch * (bar_w - filled)
        return (
            f"[{bar}] {pct:>3}%  {format_bytes(int(speed))}/s  "
            f"{self.completed_files}/{self.total_files} files"
        )

    def _draw_unlocked(self, now: float) -> None:
        line = self.format_line(max(0.001, now - self._start))
        try:
            sys.stdout.write(f"\r  {line}")
            sys.stdout.flush()
        except OSError:
            pass

    def finish(self) -> None:
        if not self._tty:
            return
        with self._lock:
            try:
                sys.stdout.write("\r" + (" " * min(term_width() + 4, 88)) + "\r")
                sys.stdout.flush()
            except OSError:
                pass


def print_boxed_table(
    headers: list[str],
    rows: list[list[str]],
    border_color: str = Color.GRAY,
) -> None:
    """Render an auto-sized, ANSI-aware boxed table clamped to `term_width()`."""
    if not rows:
        return
    num_cols = len(headers)
    max_total = term_width()
    # Minimum space for borders: `| c1 | c2 |` -> 3 * num_cols + 1.
    avail = max(num_cols * 4, max_total - (3 * num_cols + 1))

    col_widths = [max(len(h), max((_visible_len(r[i]) for r in rows), default=0)) for i, h in enumerate(headers)]
    total_w = sum(col_widths)
    if total_w > avail:
        # Shrink widest columns proportionally until table fits terminal width.
        while sum(col_widths) > avail:
            widest_idx = max(range(num_cols), key=lambda i: col_widths[i])
            if col_widths[widest_idx] <= 4:
                break
            col_widths[widest_idx] -= 1

    tl, tr, bl, br = g("┌", "+"), g("┐", "+"), g("└", "+"), g("┘", "+")
    hl, vl = g("─", "-"), g("│", "|")
    tm, bm, ml, mr, cross = g("┬", "+"), g("┴", "+"), g("├", "+"), g("┤", "+"), g("┼", "+")

    top = tl + tm.join(hl * (w + 2) for w in col_widths) + tr
    mid = ml + cross.join(hl * (w + 2) for w in col_widths) + mr
    bot = bl + bm.join(hl * (w + 2) for w in col_widths) + br

    print(c(top, border_color))
    hdr_cells = [f" {c(_pad_visible(_clip_visible(h, col_widths[i]), col_widths[i]), Color.BOLD)} " for i, h in enumerate(headers)]
    print(c(vl, border_color) + c(vl, border_color).join(hdr_cells) + c(vl, border_color))
    print(c(mid, border_color))
    for r in rows:
        cells = []
        for i in range(num_cols):
            val = r[i] if i < len(r) else ""
            if _visible_len(val) > col_widths[i]:
                plain = _ANSI_ESCAPE_RE.sub("", val)
                val = _clip_visible(plain, col_widths[i])
            cells.append(f" {_pad_visible(val, col_widths[i])} ")
        print(c(vl, border_color) + c(vl, border_color).join(cells) + c(vl, border_color))
    print(c(bot, border_color))


def format_dependency_tree(tree: dict[str, Any]) -> list[str]:
    """Render a nested dependency tree dict into neat ASCII/Unicode lines."""
    lines: list[str] = []
    label = tree.get("label", "unknown")
    lines.append(label)

    branch_mid = g("├── ", "|-- ")
    branch_end = g("└── ", "`-- ")
    pipe_pad = g("│   ", "|   ")
    space_pad = "    "

    def _walk(children: list[dict[str, Any]], prefix: str) -> None:
        for idx, node in enumerate(children):
            is_last = idx == len(children) - 1
            conn = branch_end if is_last else branch_mid
            status = node.get("status", "")
            text = f"{node.get('label', 'unknown')}"
            if status:
                text += f"  {status}"
            lines.append(f"{prefix}{conn}{text}")
            sub = node.get("children") or []
            if sub:
                _walk(sub, prefix + (space_pad if is_last else pipe_pad))

    _walk(tree.get("children") or [], "")
    return lines


def print_dependency_tree(tree: dict[str, Any], indent: str = "  ") -> None:
    """Print an ASCII/Unicode dependency tree with a consistent indent."""
    for line in format_dependency_tree(tree):
        print(f"{indent}{line}")


# ==============================================================================
# PERSISTENT SETTINGS, PINS, IGNORES & INSTANCE PROFILES
# ==============================================================================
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
    cfg_path = minecraft_dir / MCM_CONFIG_FILENAME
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
    cfg_path = minecraft_dir / MCM_CONFIG_FILENAME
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
        normalize_id(str(item.get("item_id", ""))),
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


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _slugify_instance_name(name: str, fallback: str = "instance") -> str:
    """Convert a display instance name into a safe cross-platform folder name."""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip().lower()).strip("-._")
    cleaned = _WINDOWS_BAD_CHARS_RE.sub("", cleaned)[:64].strip("-._")
    if not cleaned or cleaned in (".", "..") or cleaned in _WINDOWS_RESERVED_NAMES:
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
            if same_path(resolved, p.expanduser().resolve()):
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
        if same_path(Path(saved["path"]), mc_dir):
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
        if same_path(Path(existing["path"]), target):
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
        if clean_loader not in LOADER_TO_CF_ID:
            valid = ", ".join(LOADER_TO_CF_ID)
            return False, f"Invalid mod loader: '{clean_loader}' (expected: {valid}).", None
        cf_loader_id = LOADER_TO_CF_ID[clean_loader]

    clean_channel = (release_channel or "release").strip().lower()
    if clean_channel not in CHANNEL_ALLOWED_TYPES:
        valid_ch = ", ".join(CHANNEL_ALLOWED_TYPES)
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
        if same_path(Path(existing["path"]), dest):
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
            (dest / MCM_CONFIG_FILENAME).unlink(missing_ok=True)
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
        if same_path(Path(existing["path"]), target_path):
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
        if not same_path(cur_dir, candidate):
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
        if rename_folder and not same_path(new_dir, cur_dir) and new_dir.exists():
            try:
                new_dir.rename(cur_dir)
            except OSError:
                pass
        return False, f"Could not save instance registry: {err}", None

    folder_note = f" (folder -> {new_dir.name})" if not same_path(new_dir, cur_dir) else ""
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
        if same_path(src_res, dest_res):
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
            copy_dirs.append(BACKUP_FOLDER_NAME)

        for sub in copy_dirs:
            sp = src / sub
            dp = dest / sub
            if sp.is_dir():
                shutil.copytree(str(sp), str(dp), ignore=_ignore_temp, dirs_exist_ok=True)
            elif sub != BACKUP_FOLDER_NAME:
                dp.mkdir(parents=True, exist_ok=True)
        if not include_saves:
            (dest / "saves").mkdir(parents=True, exist_ok=True)

        for fname in ("options.txt", MCM_CONFIG_FILENAME):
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
    new_saved = [x for x in saved if not same_path(Path(x["path"]), target)]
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
        if same_path(Path(inst["path"]), cand_path):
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


def write_backup_manifest(
    backup_dir: Path,
    category: str,
    operation: str,
    target_dir: Path,
    entries: list[dict[str, Any]],
) -> Path | None:
    """Write `mcm_manifest.json` describing replaced, added, and deleted files in a snapshot."""
    if not entries:
        return None
    manifest = {
        "schema": 1,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "category": category,
        "operation": operation,
        "target_dir": str(target_dir),
        "entries": entries,
    }
    mpath = backup_dir / BACKUP_MANIFEST_FILENAME
    try:
        mpath.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return mpath
    except OSError:
        return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.stat(os.path.join(root, fname)).st_size
            except OSError:
                pass
    return total


def list_backup_snapshots(backup_root: Path) -> list[dict[str, Any]]:
    """Return all backup snapshots under `backup_root`, newest first, with sizes and manifests."""
    if not backup_root.exists() or not backup_root.is_dir():
        return []
    snapshots: list[dict[str, Any]] = []
    try:
        dirs = [p for p in backup_root.iterdir() if p.is_dir()]
    except OSError:
        return []

    for d in dirs:
        if d.name.startswith("pre_restore_"):
            continue
        mpath = d / BACKUP_MANIFEST_FILENAME
        manifest: dict[str, Any] | None = None
        if mpath.is_file():
            try:
                raw = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
                    manifest = raw
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                manifest = None
        entries: list[dict[str, Any]] = manifest["entries"] if manifest else []
        if not manifest:
            # Legacy snapshot fallback: treat every file/folder inside as a backed-up original.
            inferred_cat = d.name.split("_", 1)[0]
            try:
                for child in sorted(d.iterdir(), key=lambda p: p.name.lower()):
                    if child.name == BACKUP_MANIFEST_FILENAME:
                        continue
                    entries.append(
                        {
                            "action": "replaced",
                            "original_path": str(backup_root.parent / inferred_cat / child.name),
                            "installed_path": None,
                            "backup_file": child.name,
                        }
                    )
            except OSError:
                pass
        try:
            mtime = d.stat().st_mtime
        except OSError:
            mtime = 0.0
        snapshots.append(
            {
                "name": d.name,
                "path": d,
                "created_at": (manifest or {}).get("created_at", ""),
                "category": (manifest or {}).get("category", d.name.split("_", 1)[0]),
                "operation": (manifest or {}).get("operation", "legacy"),
                "target_dir": (manifest or {}).get("target_dir", ""),
                "entries": entries,
                "size_bytes": _dir_size_bytes(d),
                "has_manifest": manifest is not None,
                "_mtime": mtime,
            }
        )
    snapshots.sort(key=lambda s: (s["created_at"], s["_mtime"], s["name"]), reverse=True)
    return snapshots


def restore_backup_snapshot(
    snapshot: dict[str, Any],
    backup_root: Path,
    entry_indices: list[int] | None = None,
) -> tuple[bool, str, list[str]]:
    """
    Transactionally restore a backup snapshot (whole batch or selected 1-based entries):
      - Removes files that were newly added during that batch (backing them up first!)
      - Restores replaced/deleted originals from `snapshot['path']` (keeping the snapshot intact)
      - Preserves the current state via a `pre_restore_*` safety folder and rolls back EVERYTHING
        if any step fails (including Ctrl+C / SystemExit).
    Returns `(succeeded, summary_message, detail_warnings)`.
    """
    all_entries: list[dict[str, Any]] = list(snapshot.get("entries") or [])
    if not all_entries:
        return False, "Snapshot contains no restorable entries.", []
    if entry_indices is not None:
        selected = [all_entries[i - 1] for i in entry_indices if 1 <= i <= len(all_entries)]
    else:
        selected = all_entries
    if not selected:
        return False, "No valid entries selected to restore.", []

    snap_dir: Path = snapshot["path"]
    snap_resolved = snap_dir.resolve()
    try:
        safety_dir = create_unique_backup_dir(backup_root, "pre_restore")
    except OSError as err:
        return False, f"Could not create safety pre-restore backup folder: {err}", []

    # Undo log: list of (kind, current_path, saved_safety_path)
    undo_ops: list[tuple[str, Path, Path | None]] = []
    warnings: list[str] = []
    restored_count = 0
    removed_added_count = 0
    fatal_exc: BaseException | None = None
    failure_msg: str | None = None

    def _safe_move_to_safety(target: Path) -> Path:
        dest = unique_backup_path(safety_dir, target.name)
        shutil.move(str(target), str(dest))
        return dest

    try:
        for ent in selected:
            action = str(ent.get("action") or "replaced")
            inst_raw = ent.get("installed_path")
            orig_raw = ent.get("original_path")
            bkp_name = ent.get("backup_file")

            inst_path = Path(inst_raw) if inst_raw else None
            orig_path = Path(orig_raw) if orig_raw else None

            # Validate backup file stays inside snapshot directory (reject traversal).
            bkp_path: Path | None = None
            if bkp_name:
                cand = (snap_dir / bkp_name).resolve()
                try:
                    cand.relative_to(snap_resolved)
                except ValueError as err:
                    raise RuntimeError(f"Unsafe backup path in manifest: {bkp_name}") from err
                if not cand.exists():
                    raise FileNotFoundError(f"Backup file missing in snapshot: {bkp_name}")
                bkp_path = cand

            # Step A: If an entry installed/added a file during that batch, move it to safety first.
            if inst_path is not None and inst_path.exists():
                if orig_path is None or not same_path(inst_path, orig_path) or action == "added":
                    saved = _safe_move_to_safety(inst_path)
                    undo_ops.append(("move_back", inst_path, saved))
                    if action == "added":
                        removed_added_count += 1

            # Step B: Restore original file/directory from snapshot (copy so snapshot stays reusable).
            if action in ("replaced", "deleted") and orig_path is not None and bkp_path is not None:
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                if orig_path.exists():
                    saved_orig = _safe_move_to_safety(orig_path)
                    undo_ops.append(("move_back", orig_path, saved_orig))
                else:
                    undo_ops.append(("remove_created", orig_path, None))
                if bkp_path.is_dir():
                    shutil.copytree(str(bkp_path), str(orig_path))
                else:
                    shutil.copy2(str(bkp_path), str(orig_path))
                restored_count += 1
    except BaseException as err:
        failure_msg = (
            "Restore interrupted by user"
            if isinstance(err, KeyboardInterrupt)
            else f"Restore failed: {err}"
        )
        if not isinstance(err, Exception):
            fatal_exc = err

    if failure_msg is not None:
        # Roll back every partial change in reverse order so current state stays intact!
        for op_kind, target, saved in reversed(undo_ops):
            try:
                if op_kind == "remove_created" and target.exists():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink(missing_ok=True)
                elif op_kind == "move_back" and saved is not None and saved.exists():
                    if target.exists():
                        if target.is_dir():
                            shutil.rmtree(target)
                        else:
                            target.unlink(missing_ok=True)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(saved), str(target))
            except OSError as rb_err:
                warnings.append(f"Rollback warning for {target.name}: {rb_err}")
        cleanup_empty_dir(safety_dir)
        if fatal_exc is not None:
            raise fatal_exc
        return False, f"{failure_msg}. Previous state restored.", warnings

    cleanup_empty_dir(safety_dir)
    safety_note = f" (previous state saved to {safety_dir.name})" if safety_dir.exists() else ""
    summary = (
        f"Restored {restored_count} file(s)"
        + (f", removed {removed_added_count} added file(s)" if removed_added_count else "")
        + safety_note
    )
    return True, summary, warnings


def prune_backup_snapshots(
    backup_root: Path, keep_newest: int = 5
) -> tuple[int, int]:
    """Delete older snapshots beyond `keep_newest` (never deleting `pre_restore_*` automatically)."""
    snaps = list_backup_snapshots(backup_root)
    keep = max(0, keep_newest)
    to_remove = snaps[keep:]
    removed = 0
    freed = 0
    for snap in to_remove:
        try:
            sz = snap["size_bytes"]
            shutil.rmtree(snap["path"])
            removed += 1
            freed += sz
        except OSError:
            pass
    return removed, freed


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


def prompt_for_mc_version(current: str | None = None) -> str:
    """Prompt interactively for a target Minecraft version with plausibility validation."""
    hint = f" [{current}]" if current else " (e.g. 1.21.4, 26.3)"
    while True:
        try:
            candidate = input(
                c(f"  Target Minecraft version{hint}: ", Color.BOLD)
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)
        if not candidate:
            if current:
                return current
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
        return candidate


def prompt_for_release_channel(current: str = "release") -> str:
    """Prompt interactively for the preferred update release channel."""
    options = [("1", "release"), ("2", "beta"), ("3", "alpha"), ("4", "latest")]
    print(f"\n  Select release channel (current: {current}):")
    print(
        f"    {c('[1]', Color.GREEN, Color.BOLD)} release (stable)   "
        f"{c('[2]', Color.YELLOW, Color.BOLD)} beta   "
        f"{c('[3]', Color.MAGENTA, Color.BOLD)} alpha   "
        f"{c('[4]', Color.CYAN, Color.BOLD)} latest (any)"
    )
    while True:
        try:
            pick = input(c(f"  Channel (1-4, Enter to keep {current}): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            sys.exit(0)
        if not pick:
            return current
        matched = next((opt[1] for opt in options if pick in opt), None)
        if matched:
            return matched
        print(c("  Invalid choice. Enter 1-4 or channel name.", Color.YELLOW))


def apply_settings_change(
    settings: AppSettings,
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
        print(c(f"  [!] Could not save {MCM_CONFIG_FILENAME}: {err}", Color.YELLOW))
        return False


def confirm_or_customize_launch(settings: AppSettings) -> AppSettings:
    """
    Show a one-line launch summary for returning users so pressing Enter continues immediately
    while `[v]`, `[l]`, `[c]`, or `[i]` lets them switch version, loader, channel, or instance.
    """
    if settings.config_data.get("prompt_on_launch") is False:
        return settings

    sep = g("•", "|")
    while True:
        loader_disp = (
            settings.modrinth_loader.capitalize() if settings.modrinth_loader else "Packs Only"
        )
        inst_disp = settings.instance_name or settings.minecraft_dir.name
        print(
            f"\n  {c('Saved session:', Color.CYAN, Color.BOLD)} "
            f"{inst_disp} {sep} MC {settings.mc_version} {sep} {loader_disp} {sep} {settings.release_channel}"
        )
        try:
            pick = input(
                c(
                    "  Enter = continue, [v] version  [l] loader  [c] channel  [i] instance  [q] quit: ",
                    Color.BOLD,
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
            switched = switch_instance_menu(settings)
            if switched is not None:
                settings = switched
        elif pick in ("q", "quit"):
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            sys.exit(0)
        else:
            print(c("  Enter to continue, or choose v, l, c, i, or q.", Color.YELLOW))


def resolve_startup_settings(
    minecraft_dir_override: Path | None = None,
    mc_version_override: str | None = None,
    loader_override: str | None = None,
    noninteractive: bool = False,
) -> AppSettings:
    """
    Resolve Minecraft directory, version, mod loader, and release channel at launch.
    Reads `<minecraft_dir>/mcm_config.json` automatically and prompts interactively only
    when settings are still missing (unless `noninteractive=True`).
    """
    minecraft_dir = minecraft_dir_override.expanduser() if minecraft_dir_override else detect_minecraft_dir()
    backup_root = minecraft_dir / BACKUP_FOLDER_NAME
    saved_cfg = load_instance_config(minecraft_dir)
    release_channel = resolve_release_channel(saved_cfg.get("release_channel") or RELEASE_CHANNEL)
    prompted = False

    # 1. Target Minecraft version (override > script config > mcm_config.json > prompt)
    mc_version = (
        (mc_version_override or "").strip()
        or (TARGET_MC_VERSION or "").strip()
        or str(saved_cfg.get("mc_version") or "").strip()
    )
    if not mc_version and not noninteractive:
        prompted = True
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print(c("  MINECRAFT CONTENT MANAGER — QUICK SETUP", Color.CYAN, Color.BOLD))
        print(c(f"  Detected Minecraft folder: {minecraft_dir}", Color.GRAY))
        print(c(rule(heavy=True), Color.CYAN, Color.BOLD))
        mc_version = prompt_for_mc_version()
    elif not mc_version:
        mc_version = "1.21.4"

    # 2. Mod loader (override > script config > mcm_config.json > prompt)
    raw_loader = loader_override or MODRINTH_LOADER or saved_cfg.get("modrinth_loader")
    raw_cf_id = (
        LOADER_TO_CF_ID.get(loader_override.strip().lower())
        if loader_override
        else (CURSEFORGE_LOADER_ID if CURSEFORGE_LOADER_ID is not None else saved_cfg.get("curseforge_loader_id"))
    )
    if noninteractive:
        clean_l = (raw_loader or "").strip().lower() or None
        if clean_l is not None and clean_l not in LOADER_TO_CF_ID:
            valid = ", ".join(LOADER_TO_CF_ID)
            raise ValueError(f"Invalid mod loader '{clean_l}'. Expected one of: {valid}.")
        if clean_l is not None and isinstance(raw_cf_id, int) and raw_cf_id in CF_ID_TO_LOADER:
            if LOADER_TO_CF_ID[clean_l] != raw_cf_id:
                raise ValueError(
                    f"Conflicting loader config: MODRINTH_LOADER='{clean_l}' vs "
                    f"CURSEFORGE_LOADER_ID={raw_cf_id} ({CF_ID_TO_LOADER[raw_cf_id]})."
                )
        if clean_l and clean_l in LOADER_TO_CF_ID:
            loader, cf_loader_id, loader_prompted = clean_l, LOADER_TO_CF_ID[clean_l], False
        elif isinstance(raw_cf_id, int) and raw_cf_id in CF_ID_TO_LOADER:
            loader, cf_loader_id, loader_prompted = CF_ID_TO_LOADER[raw_cf_id], raw_cf_id, False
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
                c(
                    f"\n  Saved settings to {minecraft_dir / MCM_CONFIG_FILENAME} for next time.",
                    Color.GREEN,
                )
            )
        except OSError:
            print(
                c(
                    "\n  Tip: Set TARGET_MC_VERSION and MODRINTH_LOADER in CONFIGURATION to skip setup next time.",
                    Color.DIM,
                )
            )

    if not CURSEFORGE_API_KEY and not noninteractive:
        print(
            c(
                "  Tip: CurseForge API key is empty (Modrinth still works!). "
                "Get a free key at https://console.curseforge.com/",
                Color.GRAY,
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
    return AppSettings(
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
    progress: DownloadProgressTracker | None = None,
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
                if progress is not None:
                    progress.register_total(str(temp_path), content_length)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                n = len(chunk)
                bytes_written += n
                if progress is not None:
                    progress.add_bytes(n)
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


def read_item_metadata(file_path: Path, cfg: ContentConfig) -> dict[str, Any]:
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


# ==============================================================================
# LOCAL FOLDER SCANNER & LIVE SYNC
# ==============================================================================
def _is_matching_local_entry(path: Path, cfg: ContentConfig) -> bool:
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
    cfg: ContentConfig,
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

    want_cf = bool(CURSEFORGE_API_KEY) if compute_cf_fingerprint is None else compute_cf_fingerprint
    if compute_hashes and not is_dir and not is_disabled:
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
    Pick the newest version respecting `channel` (`release` / `beta` / `alpha` / `latest`).
    Returns `(chosen_version_or_None, used_unstable_fallback)`.
    """
    if not versions:
        return None, False

    if (channel or "").lower() == "latest":
        ranked = sorted(versions, key=lambda v: v.get(date_key) or "", reverse=True)
        return ranked[0], False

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
    hashable = [
        it for it in items if not it.get("is_dir") and not it.get("disabled") and it.get("sha512")
    ]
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
            latest_dt = parse_iso_datetime(latest_ver.get("date_published"))
            known_dt = parse_iso_datetime(known_ver.get("date_published")) if known_ver else None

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
        ]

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
                "installed_file_id": installed_file_id,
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

    with Spinner(f"Checking {hashable_count} {cfg.label.lower()} on Modrinth & CurseForge..."):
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
    if not CURSEFORGE_API_KEY:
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
    if buckets["disabled"]:
        summary_parts.append(c(f"{len(buckets['disabled'])} Disabled", Color.GRAY))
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

    # 8. Disabled files / packs
    if buckets["disabled"]:
        print_section_header(
            "DISABLED (SKIPPED DURING UPDATE CHECK)",
            len(buckets["disabled"]),
            Color.GRAY,
            "Use Enable / Disable to re-enable",
        )
        dis_icon = g("⊘", "-")
        for item in buckets["disabled"]:
            print(
                f"  {dis_icon} {c(item['name'], Color.GRAY)}  "
                f"{c('(' + item['filename'] + ')', Color.DIM)}"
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


def _status_dot_and_label(
    item: dict[str, Any],
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    is_checked: bool,
    cfg_data: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return `(glyph, label, color)` for an item's live status in tables/search."""
    if item.get("disabled"):
        return g("⊘", "-"), "DISABLED", Color.GRAY
    if is_item_ignored(item, cfg_data):
        return g("⊘", "-"), "IGNORED", Color.GRAY
    if get_item_pin(item, "modrinth", cfg_data) or get_item_pin(item, "curseforge", cfg_data):
        return g("◆", "P"), "PINNED", Color.MAGENTA
    if item.get("is_dir"):
        return "/", "FOLDER PACK", Color.GRAY
    if not is_checked and not item["modrinth"] and not item["curseforge"]:
        return "?", "NOT CHECKED", Color.GRAY
    bucket = get_item_bucket(item, cat_state)
    mapping = {
        "update_available": (g("▲", "^"), "UPDATE AVAIL", Color.GREEN),
        "compatible_needs_update": (g("▲", "^"), "COMPAT+UPD", Color.YELLOW),
        "up_to_date": (g("●", "*"), "UP TO DATE", Color.CYAN),
        "no_update": (g("✖", "x"), f"NO {cfg.mc_version}", Color.RED),
        "lookup_failed": ("!", "CHECK ERR", Color.RED),
        "disabled": (g("⊘", "-"), "DISABLED", Color.GRAY),
        "local_folder": ("/", "FOLDER PACK", Color.GRAY),
        "unknown": ("?", "LOCAL/OTHER", Color.GRAY),
    }
    return mapping.get(bucket, ("?", "LOCAL/OTHER", Color.GRAY))


def search_installed_items(
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    settings: AppSettings | None = None,
) -> None:
    """Interactive search across files/folders currently installed in `cfg.directory`."""
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = cat_state["items"]
    is_checked: bool = bool(cat_state.get("checked") or cat_state.get("mr_checked") or cat_state.get("cf_checked"))
    cfg_data = settings.config_data if settings else None

    print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
    print_breadcrumb("Main", cfg.label, "Search Local")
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

    while True:
        try:
            raw_query = input(
                c(
                    "  Search name/id/file/version ('all' = table, 'b' back, 'q' quit): ",
                    Color.BOLD,
                )
            ).strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not raw_query or raw_query.lower() in ("b", "back"):
            print()
            return
        if raw_query.lower() in ("q", "quit"):
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            sys.exit(0)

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

        if raw_query.lower() == "all":
            rows: list[list[str]] = []
            for idx, item in enumerate(matches, start=1):
                dot_ch, st_label, color = _status_dot_and_label(
                    item, cfg, cat_state, is_checked, cfg_data
                )
                rows.append(
                    [
                        str(idx),
                        c(f"{dot_ch} {st_label}", color, Color.BOLD),
                        item["name"],
                        item["installed_version"],
                    ]
                )
            print_boxed_table(["#", "Status", "Name", "Version"], rows, Color.CYAN)
            print(
                c(
                    "  Tip: Type a mod number to pick/downgrade its version, or press Enter to search again.",
                    Color.DIM,
                )
            )
            try:
                sub = input(c("  Inspect/version # (Enter to continue): ", Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            num = parse_positive_int(sub)
            if num is not None and 1 <= num <= len(matches):
                chosen = matches[num - 1]
                mr_pid = (chosen.get("modrinth") or {}).get("project_id")
                cf_pid = (chosen.get("curseforge") or {}).get("mod_id")
                if mr_pid:
                    choose_version_and_install(
                        "modrinth",
                        mr_pid,
                        chosen["name"],
                        chosen["modrinth"].get("url", ""),
                        items,
                        cfg,
                        cat_state=cat_state,
                        replaces_item=chosen,
                        cfg_data=cfg_data,
                    )
                elif cf_pid:
                    choose_version_and_install(
                        "curseforge",
                        cf_pid,
                        chosen["name"],
                        chosen["curseforge"].get("url", ""),
                        items,
                        cfg,
                        cat_state=cat_state,
                        replaces_item=chosen,
                        cfg_data=cfg_data,
                    )
                else:
                    print(c("  [!] Run Check for Updates first to link this file to Modrinth/CurseForge.\n", Color.YELLOW))
            print()
            continue

        for item in matches:
            dot_ch, badge_text, color = _status_dot_and_label(
                item, cfg, cat_state, is_checked, cfg_data
            )
            print(
                f"  {c(dot_ch, color, Color.BOLD)} {c(item['name'], color, Color.BOLD)}  "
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
        deleted_manifest_entries: list[dict[str, Any]] = []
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
                    deleted_manifest_entries.append(
                        {
                            "action": "deleted",
                            "original_path": str(target_path),
                            "installed_path": None,
                            "backup_file": dest.name,
                        }
                    )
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
            if deleted_manifest_entries:
                write_backup_manifest(
                    backup_dir, cfg.key, "delete", cfg.directory, deleted_manifest_entries
                )
                print(c(f"\n  Backed up deleted item(s) to: {backup_dir}", Color.GRAY))
            elif any(backup_dir.iterdir()):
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
    except BaseException:
        temp_path.unlink(missing_ok=True)
        # Restore any files moved out of the way before os.replace failed (incl. Ctrl+C / SystemExit).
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
        [f for f in all_files if _is_cf_file_compatible(f, cfg)]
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
    cfg: ContentConfig,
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
                v_obj = http_json(f"https://api.modrinth.com/v2/version/{ver_id}")
                if isinstance(v_obj, dict):
                    return _extract_modrinth_deps(v_obj, cfg), None
                return [], f"Invalid Modrinth response while checking dependencies of {local_item['name']}"
            except Exception as err:
                return [], f"Failed to look up dependencies of {local_item['name']} ({ver_id}): {err}"
        try:
            sha512 = local_item.get("sha512")
            if not sha512:
                sha512, _ = hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return [], f"Could not hash {local_item['filename']} to verify transitive dependencies"
            v_obj = http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if isinstance(v_obj, dict):
                return _extract_modrinth_deps(v_obj, cfg), None
            return [], f"Invalid Modrinth response while checking dependencies of {local_item['name']}"
        except Exception as err:
            return [], f"Failed to verify transitive dependencies of {local_item['name']} on Modrinth: {err}"

    if platform == "curseforge":
        installed_fid = _get_installed_file_id(plat_info)
        if isinstance(plat_info, dict) and plat_info.get("mod_id") and installed_fid:
            try:
                resp = http_json(
                    f"https://api.curseforge.com/v1/mods/{plat_info['mod_id']}/files/{installed_fid}",
                    headers={"x-api-key": CURSEFORGE_API_KEY},
                )
                f_obj = resp.get("data") if isinstance(resp, dict) else None
                if isinstance(f_obj, dict):
                    return _extract_cf_deps(f_obj, cfg), None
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
    cfg: ContentConfig,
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
                sha512, _ = hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return None, f"could not hash '{local_item['filename']}' to verify pinned requirement"
            v_obj = http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if not isinstance(v_obj, dict):
                return None, f"invalid Modrinth response while verifying pinned version for '{local_item['filename']}'"
            if v_obj.get("id") != pinned_version_id:
                return False, (
                    f"installed {v_obj.get('version_number', local_item['installed_version'])} "
                    f"does not match pinned requirement"
                )
            if not _is_modrinth_version_compatible(v_obj, cfg):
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
                sha512, _ = hash_local_file(
                    local_item["path"], compute_sha512=True, compute_cf_fingerprint=False
                )
                local_item["sha512"] = sha512
            if not sha512:
                return None, f"could not hash '{local_item['filename']}' to verify MC {cfg.mc_version} compatibility"
            v_obj = http_json(
                f"https://api.modrinth.com/v2/version_file/{sha512}?algorithm=sha512"
            )
            if not isinstance(v_obj, dict):
                return None, f"invalid Modrinth response while verifying compatibility for '{local_item['filename']}'"
            if not _is_modrinth_version_compatible(v_obj, cfg):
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
    cfg: ContentConfig,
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

            local_match, match_kind = find_installed_item(
                items, platform, project_id=pid, slug=meta["slug"], title=meta["name"]
            )
            if local_match and match_kind == "title":
                print(
                    c(
                        f"  [!] Ignoring display-name-only match for dependency '{meta['name']}' "
                        f"({local_match['filename']}) to avoid accepting or replacing an unrelated mod.",
                        Color.YELLOW,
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
                    if is_item_ignored(local_match, cfg_data):
                        unavailable_deps.append(
                            {
                                "name": meta["name"],
                                "reason": (
                                    f"Required upgrade blocked: '{local_match['name']}' is ignored "
                                    f"in {MCM_CONFIG_FILENAME} ({incompat_reason})"
                                ),
                                "url": meta["url"],
                            }
                        )
                        continue
                    pin_val = get_item_pin(local_match, platform, cfg_data)
                    if pin_val:
                        unavailable_deps.append(
                            {
                                "name": meta["name"],
                                "reason": (
                                    f"Required upgrade blocked: '{local_match['name']}' is pinned "
                                    f"to {pin_val} in {MCM_CONFIG_FILENAME} ({incompat_reason})"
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
            {"label": f"{d['name']}", "status": f"[! {truncate(d.get('reason', 'unavailable'), 48)}]", "children": []}
        )
    root_label = str(root_file_info.get("name") or root_file_info.get("project_id") or "Project")
    if root_file_info.get("version_label"):
        root_label = f"{root_label} {root_file_info['version_label']}"
    root_file_info["dep_tree"] = {"label": root_label, "children": tree_children}

    return installed_deps, missing_deps, unavailable_deps


def install_files_batch(
    batch: list[dict[str, Any]],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
    require_all: bool = True,
    cat_state: dict[str, Any] | None = None,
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
        # Refuse to overwrite an unrelated existing file before downloading anything.
        dest_path = cfg.directory / fname
        replaces_path: Path | None = spec.get("replaces_path")
        if dest_path.exists() and (replaces_path is None or not same_path(dest_path, replaces_path)):
            print(
                c(
                    f"\n  [!] Filename conflict: '{fname}' already exists in {cfg.directory.name}{os.sep} "
                    f"and does not belong to '{spec['name']}'. Aborting install to protect existing files.\n",
                    Color.RED,
                    Color.BOLD,
                )
            )
            return False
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

    progress = DownloadProgressTracker(len(deduped))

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
                progress=progress,
            )
            progress.mark_file_done()
            return file_spec, temp_path, None
        except Exception as err:
            progress.mark_file_done()
            temp_path.unlink(missing_ok=True)
            return file_spec, None, str(err)

    print()
    workers = min(DOWNLOAD_WORKERS, len(deduped))
    chk, cross = g("✓", "+"), g("✗", "x")
    aborted = False
    cleanup_temps = True

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(download_one, spec) for spec in deduped]
            for idx, fut in enumerate(as_completed(futures), start=1):
                spec, temp_path, err = fut.result()
                progress.finish()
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
        cleanup_temps = (require_all and bool(failed)) or not downloaded
    except KeyboardInterrupt:
        progress.finish()
        aborted = True
        print(c("\n  [!] Download interrupted — cleaning up temporary files...", Color.YELLOW))
    except Exception as err:
        progress.finish()
        aborted = True
        print(c(f"\n  [!] Unexpected download error ({err}) — cleaning up temporary files...", Color.RED))
    finally:
        progress.finish()
        if cleanup_temps:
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
    commit_fatal_exc: BaseException | None = None

    for spec, temp_path in downloaded:
        dest_path = cfg.directory / spec["filename"]
        old_path: Path | None = spec.get("replaces_path")
        try:
            rec = atomic_replace_with_backup(
                old_path=old_path,
                temp_path=temp_path,
                dest_path=dest_path,
                backup_dir=backup_dir,
                allow_overwrite_dest=False,
            )
            swaps.append(rec)
            committed.append(spec)
        except BaseException as err:
            commit_error = (
                "interrupted by user"
                if isinstance(err, KeyboardInterrupt)
                else f"{spec['name']}: {err}"
            )
            if not isinstance(err, Exception):
                commit_fatal_exc = err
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
        if commit_fatal_exc is not None:
            raise commit_fatal_exc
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

    if cat_state is not None and committed:
        installed_platforms = {spec["platform"] for spec in committed}
        if "modrinth" in installed_platforms:
            cat_state["cf_checked"] = False
        if "curseforge" in installed_platforms:
            cat_state["mr_checked"] = False
        for spec in committed:
            if (
                spec.get("is_pinned")
                or spec.get("unstable_fallback")
                or not _check_spec_compatibility(spec, cfg)
            ):
                plat_key = "mr_checked" if spec["platform"] == "modrinth" else "cf_checked"
                cat_state[plat_key] = False
        cat_state["checked"] = False

    manifest_entries: list[dict[str, Any]] = []
    for spec, rec in zip(committed, swaps):
        if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
            manifest_entries.append(
                {
                    "action": "replaced",
                    "original_path": str(rec.old_path),
                    "installed_path": str(rec.dest_path),
                    "backup_file": rec.backup_old.name,
                }
            )
        elif rec.backup_dest and rec.backup_dest.exists():
            manifest_entries.append(
                {
                    "action": "replaced",
                    "original_path": str(rec.dest_path),
                    "installed_path": str(rec.dest_path),
                    "backup_file": rec.backup_dest.name,
                }
            )
        else:
            manifest_entries.append(
                {
                    "action": "added",
                    "original_path": None,
                    "installed_path": str(rec.dest_path),
                    "backup_file": None,
                }
            )

    if manifest_entries:
        write_backup_manifest(backup_dir, cfg.key, "install", cfg.directory, manifest_entries)

    backup_used = any(
        (r.backup_old and r.backup_old.exists()) or (r.backup_dest and r.backup_dest.exists())
        for r in swaps
    )
    if backup_used:
        print(c(f"\n  Replaced/overwritten files backed up to: {backup_dir}", Color.GRAY))
    elif manifest_entries:
        print(c(f"\n  Undo snapshot recorded at: {backup_dir.name}", Color.DIM))
    else:
        cleanup_empty_dir(backup_dir)
    print()
    return True


def install_search_result(
    result: dict[str, Any],
    items: list[dict[str, Any]],
    cfg: ContentConfig,
    cat_state: dict[str, Any] | None = None,
    cfg_data: dict[str, Any] | None = None,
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
    if existing and match_kind in ("project_id", "id"):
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
    elif existing and match_kind == "title":
        print(
            c(
                f"\n  [!] Possible existing match by display name: {existing['filename']} "
                "(not replacing automatically to avoid clobbering a different project).",
                Color.YELLOW,
            )
        )
    elif existing and match_kind == "probable_stem":
        print(
            c(
                f"\n  [!] Possible existing match found locally: {existing['filename']}",
                Color.YELLOW,
            )
        )

    installed_deps, missing_deps, unavailable_deps = resolve_required_dependencies(
        file_info, items, cfg, cfg_data=cfg_data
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
            print(f"\n  {c(f'Dependency Tree ({total_deps} required):', Color.BOLD)}")
            dep_tree = file_info.get("dep_tree")
            if isinstance(dep_tree, dict):
                print_dependency_tree(dep_tree, indent="    ")
            for dep in unavailable_deps:
                if dep.get("url"):
                    print(f"      {c(dep['name'] + ':', Color.RED)} {c(dep['url'], Color.BLUE)}")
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
                f"\n  [!] Filename conflict: {dest_path.name} already exists in {cfg.directory.name}{os.sep} "
                "(install will refuse to overwrite an unrelated file).",
                Color.YELLOW,
                Color.BOLD,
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
        install_files_batch(
            [file_info] + missing_deps, items, cfg, require_all=True, cat_state=cat_state
        )
    elif confirm in ("o", "only") and missing_deps and not unavailable_deps:
        install_files_batch([file_info], items, cfg, require_all=True, cat_state=cat_state)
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


def search_and_install_category(
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    cfg_data: dict[str, Any] | None = None,
) -> None:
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
            nav_hints = ["'i #' info/changelog", "'v #' versions"]
            if has_next:
                nav_hints.append("'n' next")
            if page > 0:
                nav_hints.append("'p' prev")
            nav_hints.extend(["'s' search again", "'b' back"])
            print()

            stay_on_page = True
            while stay_on_page:
                try:
                    pick = input(
                        c(
                            f"  Pick (1-{len(results)}) install, {', '.join(nav_hints)}: ",
                            Color.BOLD,
                        )
                    ).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    return

                if not pick or pick in ("b", "back"):
                    print()
                    return
                if pick in ("q", "quit"):
                    print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
                    sys.exit(0)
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
                if pick.startswith("i ") or pick.startswith("info "):
                    num_i = parse_positive_int(pick.split(None, 1)[1].strip())
                    if num_i is not None and 1 <= num_i <= len(results):
                        show_project_details_card(results[num_i - 1], cfg)
                    else:
                        print(c(f"  Enter e.g. 'i 1' (1-{len(results)}).", Color.YELLOW))
                    continue
                if pick.startswith("v ") or pick.startswith("ver "):
                    num_v = parse_positive_int(pick.split(None, 1)[1].strip())
                    if num_v is not None and 1 <= num_v <= len(results):
                        sel = results[num_v - 1]
                        existing, mk = find_installed_item(
                            items, sel["platform"], project_id=sel["id"], slug=sel["slug"], title=sel["name"]
                        )
                        replaces = existing if (existing and mk in ("project_id", "id")) else None
                        choose_version_and_install(
                            sel["platform"],
                            sel["id"],
                            sel["name"],
                            sel["url"],
                            items,
                            cfg,
                            cat_state=cat_state,
                            replaces_item=replaces,
                            cfg_data=cfg_data,
                        )
                    else:
                        print(c(f"  Enter e.g. 'v 1' (1-{len(results)}).", Color.YELLOW))
                    continue

                num = parse_positive_int(pick)
                if num is not None and 1 <= num <= len(results):
                    install_search_result(
                        results[num - 1], items, cfg, cat_state=cat_state, cfg_data=cfg_data
                    )
                else:
                    print(
                        c(
                            f"  Invalid selection. Enter 1-{len(results)}, 'i #', 'v #', 's', or 'b'.",
                            Color.YELLOW,
                        )
                    )

            if page < 0:
                break


# ==============================================================================
# FEATURE: AUTO-UPDATER (PREVIEW, DEPENDENCY CHECK, ROLLBACK, SAFE BACKUPS)
# ==============================================================================
def parse_update_selection(raw: str, max_num: int) -> list[int] | None:
    """
    Parse selective update input into 1-based indices:
      - `1,3,5` or `1-3`: update only those numbered entries
      - `-2` or `-2,-4`: update ALL entries except the excluded ones
    Returns None if invalid.
    """
    cleaned = raw.strip().lower().replace(",", " ")
    tokens = cleaned.split()
    if not tokens:
        return None
    if all(tok.startswith("-") for tok in tokens):
        excluded: set[int] = set()
        for tok in tokens:
            body = tok[1:]
            num = parse_positive_int(body)
            if num is None or num > max_num:
                return None
            excluded.add(num)
        remaining = [i for i in range(1, max_num + 1) if i not in excluded]
        return remaining if remaining else None
    return parse_selection_indices(raw, max_num)


def update_items_from_platform(
    cfg: ContentConfig,
    cat_state: dict[str, Any],
    platform: str,
    dry_run: bool = False,
    auto_confirm: bool = False,
    cfg_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Preview, selectively choose, resolve required mod dependencies, and atomically apply
    updates from `platform` ('modrinth' or 'curseforge') with collision protection,
    progress bar, backup manifest, and full rollback.
    Returns a structured summary dict suitable for CLI exit codes and `--json` output.
    """
    sync_category_items(cfg, cat_state)
    plat_checked_key = "mr_checked" if platform == "modrinth" else "cf_checked"
    if not cat_state.get(plat_checked_key):
        run_update_check(cfg, cat_state)

    summary: dict[str, Any] = {
        "platform": platform,
        "category": cfg.key,
        "mc_version": cfg.mc_version,
        "release_channel": cfg.release_channel,
        "dry_run": dry_run,
        "status": "no_updates",
        "updated": [],
        "deps_installed": [],
        "planned": [],
        "planned_deps": [],
        "unavailable_deps": [],
        "failed": [],
        "manual": [],
        "skipped_pinned_or_ignored": [],
    }

    items: list[dict[str, Any]] = cat_state["items"]
    if not items:
        return summary

    platform_label = "Modrinth" if platform == "modrinth" else "CurseForge"
    other_platform = "curseforge" if platform == "modrinth" else "modrinth"
    other_label = "CurseForge" if platform == "modrinth" else "Modrinth"
    accent = Color.GREEN if platform == "modrinth" else Color.MAGENTA
    chk, cross, arrow = g("✓", "+"), g("✗", "x"), g("→", "->")

    all_with_updates = sorted(
        (m for m in items if has_platform_update(m[platform])),
        key=lambda m: m["name"].lower(),
    )
    pinned_or_ignored: list[tuple[dict[str, Any], str]] = []
    to_update: list[dict[str, Any]] = []
    for m in all_with_updates:
        if is_item_ignored(m, cfg_data):
            pinned_or_ignored.append((m, "ignored"))
        elif get_item_pin(m, platform, cfg_data):
            pinned_or_ignored.append((m, f"pinned to {get_item_pin(m, platform, cfg_data)}"))
        else:
            to_update.append(m)

    already_latest: list[dict[str, Any]] = []
    no_dev_update: list[dict[str, Any]] = []
    other_platform_only: list[dict[str, Any]] = []
    unknown_items: list[dict[str, Any]] = []
    lookup_failed_items: list[dict[str, Any]] = []
    failed_or_manual: list[tuple[dict[str, Any], str, str]] = []
    updated_ok: list[tuple[dict[str, Any], str]] = []

    print("\n" + c(rule(heavy=True), accent, Color.BOLD))
    print_breadcrumb("Main", cfg.label, f"Update ({platform_label})")
    title_suffix = " [DRY RUN]" if dry_run else ""
    print(
        c(
            f"  UPDATING {cfg.label.upper()} WITH {platform_label.upper()} "
            f"(MC {cfg.mc_version} • {cfg.release_channel}){title_suffix}",
            accent,
            Color.BOLD,
        )
    )
    print(c(rule(heavy=True), accent, Color.BOLD))

    if pinned_or_ignored:
        summary["skipped_pinned_or_ignored"] = [
            {"name": m["name"], "reason": why} for m, why in pinned_or_ignored
        ]
        print(c(f"\n  Skipped {len(pinned_or_ignored)} pinned/ignored item(s):", Color.MAGENTA))
        for m, why in pinned_or_ignored:
            print(f"    {g('◆', '*')} {m['name']}  {c('(' + why + ')', Color.GRAY)}")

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
        def _plan_deps_for_queue(
            queue: list[tuple[dict[str, Any], str, str]],
        ) -> tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[int, list[dict[str, Any]]],
            dict[int, list[dict[str, Any]]],
        ]:
            u_deps_out: list[dict[str, Any]] = []
            u_unavail_out: list[dict[str, Any]] = []
            blockers_out: dict[int, list[dict[str, Any]]] = {}
            by_item_out: dict[int, list[dict[str, Any]]] = {}

            if not cfg.check_dependencies:
                return u_deps_out, u_unavail_out, blockers_out, by_item_out

            planned_versions: dict[str | int, dict[str, Any]] = {}
            for q_item, _, _ in queue:
                q_info = q_item[platform]
                q_pid = q_info["project_id" if platform == "modrinth" else "mod_id"]
                planned_versions[q_pid] = {
                    "version_id": q_info.get("version_id"),
                    "file_id": q_info.get("file_id"),
                    "name": q_item["name"],
                    "version_label": q_info["latest_version"],
                    "url": q_info["url"],
                    "raw_deps": list(q_info.get("raw_deps") or []),
                }
            chosen_dep_by_key: dict[tuple[str, str | int], dict[str, Any]] = {}
            seen_unavail_keys: set[tuple[str, str]] = set()

            for q_item, _, _ in queue:
                q_info = q_item[platform]
                root_spec = {
                    "platform": platform,
                    "project_id": q_info["project_id" if platform == "modrinth" else "mod_id"],
                    "version_id": q_info.get("version_id"),
                    "page_url": q_info["url"],
                    "raw_deps": q_info.get("raw_deps") or [],
                }
                if not root_spec["raw_deps"]:
                    continue
                _, m_deps, u_deps = resolve_required_dependencies(
                    root_spec,
                    items,
                    cfg,
                    planned_versions=planned_versions,
                    cfg_data=cfg_data,
                )
                item_conflicts: list[dict[str, Any]] = []
                item_deps: list[dict[str, Any]] = []
                for d in m_deps:
                    dk = (d["platform"], d["project_id"])
                    existing_dep = chosen_dep_by_key.get(dk)
                    if existing_dep is None:
                        chosen_dep_by_key[dk] = d
                        u_deps_out.append(d)
                        item_deps.append(d)
                    else:
                        ex_vid = existing_dep.get("version_id")
                        new_vid = d.get("version_id")
                        if ex_vid and new_vid and str(ex_vid) != str(new_vid):
                            item_conflicts.append(
                                {
                                    "name": d["name"],
                                    "reason": f"Conflicting dependency versions across updates ({ex_vid} vs {new_vid})",
                                    "url": d.get("page_url", ""),
                                }
                            )
                        else:
                            item_deps.append(existing_dep)
                by_item_out[id(q_item)] = item_deps
                all_u_deps = list(u_deps) + item_conflicts
                if all_u_deps:
                    blockers_out[id(q_item)] = all_u_deps
                    for u in all_u_deps:
                        uk = (u["name"], u["reason"])
                        if uk not in seen_unavail_keys:
                            seen_unavail_keys.add(uk)
                            u_unavail_out.append(u)
            return u_deps_out, u_unavail_out, blockers_out, by_item_out

        # Resolve required dependencies for all planned updates.
        if cfg.check_dependencies:
            print(c("\n  Checking required dependencies for updates...", Color.CYAN))
        update_deps, update_unavail_deps, dep_blockers, deps_by_item = _plan_deps_for_queue(
            downloadable_queue
        )

        # Record preview details in structured summary.
        summary["planned"] = [
            {
                "name": it["name"],
                "from_version": it["installed_version"],
                "to_version": it[platform]["latest_version"],
                "filename": dl_fn,
                "blocked": id(it) in dep_blockers,
            }
            for it, _, dl_fn in downloadable_queue
        ]
        summary["planned_deps"] = [
            {"name": d["name"], "version": d["version_label"], "filename": d["filename"]}
            for d in update_deps
        ]
        summary["unavailable_deps"] = list(update_unavail_deps)

        # Always preview & confirm the batch before modifying any file.
        print(f"\n  {c(f'Planned Updates ({len(downloadable_queue)}):', Color.BOLD)}")
        for idx_u, (item, _, dl_filename) in enumerate(downloadable_queue, start=1):
            info = item[platform]
            badge = format_release_badge(info["release_type"])
            blocker = c(" [MISSING DEP]", Color.RED, Color.BOLD) if id(item) in dep_blockers else ""
            print(
                f"    {c(f'[{idx_u:>2}]', Color.BOLD)} {arrow} {c(item['name'], accent, Color.BOLD)}  "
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

        if dry_run:
            summary["status"] = "dry_run"
            print(c("\n  [DRY RUN] Preview only — no files were downloaded or modified.\n", Color.CYAN, Color.BOLD))
            return summary

        selected_subset: list[int] | None = None
        if auto_confirm:
            confirm = "y"
        else:
            try:
                if update_unavail_deps:
                    prompt = (
                        "\n  Proceed? (y = safe only / 1,3 or -2 = select/skip / f = force all / d = dry-run / n = cancel): "
                    )
                elif update_deps:
                    prompt = (
                        f"\n  Apply {len(downloadable_queue)} update(s) + {len(update_deps)} dep(s)? "
                        "(y = all / 1,3 or -2 = select/skip / o = updates only / d = dry-run / n = cancel): "
                    )
                else:
                    prompt = (
                        f"\n  Apply {len(downloadable_queue)} update(s)? "
                        "(y = all / 1,3 or -2 = select/skip / d = dry-run / n = cancel): "
                    )
                confirm = input(c(prompt, Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                summary["status"] = "cancelled"
                return summary

        if confirm in ("d", "dry", "dry-run"):
            summary["status"] = "dry_run"
            print(c("\n  [DRY RUN] No files were changed.\n", Color.CYAN, Color.BOLD))
            return summary

        if confirm not in ("y", "yes", "o", "only", "f", "force"):
            selected_subset = parse_update_selection(confirm, len(downloadable_queue))
            if not selected_subset:
                summary["status"] = "cancelled"
                print(c("  Cancelled. No files were changed.\n", Color.GRAY))
                return summary
            chosen_indices = set(selected_subset)
            downloadable_queue = [
                t for idx_u, t in enumerate(downloadable_queue, start=1) if idx_u in chosen_indices
            ]
            # Re-resolve dependencies strictly against the SELECTED subset so deselected
            # projects are never falsely assumed to be updating alongside selected mods!
            prev_dep_keys = {(d["platform"], d["project_id"]) for d in update_deps}
            if cfg.check_dependencies:
                print(c("\n  Re-checking dependencies for selected subset...", Color.CYAN))
            update_deps, update_unavail_deps, dep_blockers, deps_by_item = _plan_deps_for_queue(
                downloadable_queue
            )
            summary["planned"] = [
                {
                    "name": it["name"],
                    "from_version": it["installed_version"],
                    "to_version": it[platform]["latest_version"],
                    "filename": dl_fn,
                    "blocked": id(it) in dep_blockers,
                }
                for it, _, dl_fn in downloadable_queue
            ]
            summary["planned_deps"] = [
                {"name": d["name"], "version": d["version_label"], "filename": d["filename"]}
                for d in update_deps
            ]
            summary["unavailable_deps"] = list(update_unavail_deps)
            new_dep_keys = {(d["platform"], d["project_id"]) for d in update_deps} - prev_dep_keys
            if new_dep_keys or update_unavail_deps:
                if new_dep_keys:
                    print(c("  Additional dependencies now needed for your selection:", Color.YELLOW, Color.BOLD))
                    for d in update_deps:
                        if (d["platform"], d["project_id"]) in new_dep_keys:
                            print(f"    + {d['name']} {d['version_label']}")
                if update_unavail_deps:
                    print(c("  Unavailable dependencies for your selection:", Color.RED, Color.BOLD))
                    for u in update_unavail_deps:
                        print(f"    ! {u['name']}: {u['reason']}")
                try:
                    reconfirm = input(
                        c(
                            "  Continue with selected subset? (y = safe only / f = force / n = cancel): ",
                            Color.BOLD,
                        )
                    ).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    summary["status"] = "cancelled"
                    return summary
                if reconfirm not in ("y", "yes", "f", "force"):
                    summary["status"] = "cancelled"
                    print(c("  Cancelled. No files were changed.\n", Color.GRAY))
                    return summary
                confirm = reconfirm
            else:
                confirm = "y"

        install_deps_too = bool(update_deps) and confirm in ("y", "yes", "f", "force")
        if update_unavail_deps and confirm in ("y", "yes"):
            id_field = "project_id" if platform == "modrinth" else "mod_id"
            removed_ids: set[int] = set(dep_blockers.keys())
            removed_pids: set[str | int] = {
                it[platform][id_field]
                for it, _, _ in downloadable_queue
                if id(it) in removed_ids
            }
            # Also skip any update whose required deps include a skipped planned update.
            while True:
                newly_removed = False
                for it, _, _ in downloadable_queue:
                    if id(it) in removed_ids:
                        continue
                    req_pids = {
                        d.get("project_id")
                        for d in (it[platform].get("raw_deps") or [])
                        if d.get("project_id") is not None
                    }
                    if req_pids & removed_pids:
                        removed_ids.add(id(it))
                        removed_pids.add(it[platform][id_field])
                        newly_removed = True
                if not newly_removed:
                    break

            for it, _, _ in downloadable_queue:
                if id(it) in removed_ids:
                    reason = (
                        "Skipped due to unavailable required dependency"
                        if id(it) in dep_blockers
                        else "Skipped because a required planned dependency was skipped"
                    )
                    failed_or_manual.append((it, reason, it[platform]["url"]))

            downloadable_queue = [
                t for t in downloadable_queue if id(t[0]) not in removed_ids
            ]
            if not downloadable_queue:
                summary["status"] = "failed"
                summary["failed"] = [
                    {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
                ]
                print(c("\n  No updates remaining after skipping blocked items.\n", Color.YELLOW))
                return summary

            # Keep only dependencies actually needed by the remaining updates.
            kept_dep_keys: set[tuple[str, str | int]] = set()
            filtered_deps: list[dict[str, Any]] = []
            for it, _, _ in downloadable_queue:
                for d in deps_by_item.get(id(it), []):
                    dk = (d["platform"], d["project_id"])
                    if dk not in kept_dep_keys:
                        kept_dep_keys.add(dk)
                        filtered_deps.append(d)
            update_deps = filtered_deps
            install_deps_too = bool(update_deps)

        # Build one unified transaction covering BOTH required dependencies AND updates.
        tx_entries: list[dict[str, Any]] = []
        tx_dest_owners: dict[str, str] = {}
        update_old_paths = {
            os.path.normcase(str(it["path"].resolve())): it["name"]
            for it, _, _ in downloadable_queue
        }

        if install_deps_too and update_deps:
            seen_dep_tx: set[tuple[str, str | int, str]] = set()
            for dep in update_deps:
                dep_fname = sanitize_filename(dep["filename"], f"{dep['name']}{default_ext}")
                dep_copy = dict(dep)
                dep_copy["filename"] = dep_fname
                dk = (dep_copy["platform"], dep_copy["project_id"], os.path.normcase(dep_fname))
                if dk in seen_dep_tx:
                    continue
                seen_dep_tx.add(dk)
                dest_path = cfg.directory / dep_fname
                dest_key = os.path.normcase(str(dest_path.resolve()))
                replaces_path: Path | None = dep_copy.get("replaces_path")
                if dest_key in tx_dest_owners:
                    print(
                        c(
                            f"\n  [!] Filename collision in update transaction: '{dep_fname}' "
                            f"is claimed by both '{tx_dest_owners[dest_key]}' and '{dep_copy['name']}'. "
                            "Aborting without changes.\n",
                            Color.RED,
                            Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "filename collision", "url": dep_copy.get("page_url", "")})
                    return summary
                if dest_key in update_old_paths and (
                    replaces_path is None
                    or os.path.normcase(str(replaces_path.resolve())) != dest_key
                ):
                    print(
                        c(
                            f"\n  [!] Dependency '{dep_copy['name']}' ({dep_fname}) conflicts with "
                            f"updating '{update_old_paths[dest_key]}'. Aborting without changes.\n",
                            Color.RED,
                            Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "conflicts with planned update path", "url": dep_copy.get("page_url", "")})
                    return summary
                if dest_path.exists() and (
                    replaces_path is None or not same_path(dest_path, replaces_path)
                ):
                    print(
                        c(
                            f"\n  [!] Dependency '{dep_copy['name']}' ({dep_fname}) conflicts with "
                            f"an existing file in {cfg.directory.name}{os.sep}. Aborting without changes.\n",
                            Color.RED,
                            Color.BOLD,
                        )
                    )
                    summary["status"] = "failed"
                    summary["failed"].append({"name": dep_copy["name"], "reason": "conflicts with existing file", "url": dep_copy.get("page_url", "")})
                    return summary
                tx_dest_owners[dest_key] = dep_copy["name"]
                tx_entries.append(
                    {
                        "kind": "dep",
                        "spec": dep_copy,
                        "dl_url": dep_copy["download_url"],
                        "dl_filename": dep_fname,
                        "hash_value": dep_copy.get("hash_value"),
                        "hash_algo": dep_copy.get("hash_algo"),
                        "old_path": replaces_path,
                        "allow_overwrite_dest": False,
                        "name": dep_copy["name"],
                        "version_label": dep_copy["version_label"],
                        "release_type": dep_copy["release_type"],
                        "url": dep_copy.get("page_url", ""),
                    }
                )

        for item, dl_url, dl_filename in downloadable_queue:
            info = item[platform]
            dest_path = cfg.directory / dl_filename
            dest_key = os.path.normcase(str(dest_path.resolve()))
            if dest_key in tx_dest_owners:
                print(
                    c(
                        f"\n  [!] Filename collision in update transaction: '{dl_filename}' "
                        f"is claimed by both '{tx_dest_owners[dest_key]}' and '{item['name']}'. "
                        "Aborting without changes.\n",
                        Color.RED,
                        Color.BOLD,
                    )
                )
                summary["status"] = "failed"
                summary["failed"].append({"name": item["name"], "reason": "filename collision", "url": info["url"]})
                return summary
            tx_dest_owners[dest_key] = item["name"]
            tx_entries.append(
                {
                    "kind": "update",
                    "item": item,
                    "dl_url": dl_url,
                    "dl_filename": dl_filename,
                    "hash_value": info.get("hash_value"),
                    "hash_algo": info.get("hash_algo"),
                    "old_path": item["path"],
                    "allow_overwrite_dest": False,
                    "name": item["name"],
                    "version_label": info["latest_version"],
                    "release_type": info["release_type"],
                    "url": info["url"],
                }
            )

        # Step 1: Ensure directories exist safely.
        try:
            cfg.directory.mkdir(parents=True, exist_ok=True)
            backup_dir = create_unique_backup_dir(cfg.backup_root, f"{cfg.key}_{platform}")
        except OSError as err:
            print(c(f"\n  [!] Could not prepare update/backup directories: {err}\n", Color.RED))
            summary["status"] = "failed"
            summary["failed"].append({"name": cfg.label, "reason": str(err), "url": ""})
            return summary

        print(c(f"\n  Old files will be backed up to: {backup_dir}\n", Color.GRAY))

        # Step 2: Download ALL dependencies + updates concurrently BEFORE touching disk.
        active_temps: list[Path] = []
        temp_lock = threading.Lock()
        aborted = False
        cleanup_temps = True

        progress = DownloadProgressTracker(len(tx_entries))

        def download_task(
            entry: dict[str, Any],
        ) -> tuple[dict[str, Any], Path | None, Path, str | None]:
            dl_filename = entry["dl_filename"]
            dest_path = cfg.directory / dl_filename
            temp_path = make_unique_temp_path(cfg.directory, dl_filename)
            with temp_lock:
                active_temps.append(temp_path)
            try:
                download_file(
                    entry["dl_url"],
                    temp_path,
                    expected_hash=entry.get("hash_value"),
                    hash_algo=entry.get("hash_algo"),
                    validate_zip=dl_filename.lower().endswith((".zip", ".jar")),
                    progress=progress,
                )
                progress.mark_file_done()
                return entry, temp_path, dest_path, None
            except Exception as err:
                progress.mark_file_done()
                temp_path.unlink(missing_ok=True)
                return entry, None, dest_path, str(err)

        workers = min(DOWNLOAD_WORKERS, len(tx_entries))
        downloaded_entries: list[tuple[dict[str, Any], Path, Path]] = []
        download_failures: list[tuple[dict[str, Any], str]] = []

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(download_task, entry) for entry in tx_entries]
                for idx, fut in enumerate(as_completed(futures), start=1):
                    entry, temp_path, dest_path, err = fut.result()
                    progress.finish()
                    badge = format_release_badge(entry["release_type"])
                    tag = "DEP " if entry["kind"] == "dep" else ""
                    if err or not temp_path:
                        print(
                            f"  [{idx}/{len(tx_entries)}] {tag}{c(entry['name'], Color.BOLD)} "
                            f"{c('-> ' + entry['version_label'], accent)} {badge} ... "
                            f"{c(f'FAILED {cross}', Color.RED, Color.BOLD)}  {c(err or '', Color.GRAY)}"
                        )
                        download_failures.append((entry, err or "Download failed"))
                    else:
                        downloaded_entries.append((entry, temp_path, dest_path))
                        print(
                            f"  [{idx}/{len(tx_entries)}] {tag}{c(entry['name'], Color.CYAN)}  "
                            f"{c('downloaded & verified', Color.GRAY)}"
                        )
            cleanup_temps = bool(download_failures) or not downloaded_entries
        except KeyboardInterrupt:
            progress.finish()
            aborted = True
            print(c("\n  [!] Update interrupted — cleaning up temporary files...", Color.YELLOW))
        except Exception as err:
            progress.finish()
            aborted = True
            print(c(f"\n  [!] Unexpected update error ({err}) — cleaning up temporary files...", Color.RED))
        finally:
            progress.finish()
            if cleanup_temps:
                for tp in active_temps:
                    try:
                        tp.unlink(missing_ok=True)
                    except OSError:
                        pass

        if aborted:
            cleanup_empty_dir(backup_dir)
            summary["status"] = "failed"
            summary["failed"].append({"name": cfg.label, "reason": "Update interrupted or errored", "url": ""})
            return summary

        if download_failures:
            for entry, reason in download_failures:
                target_obj = (
                    entry["item"]
                    if entry["kind"] == "update"
                    else {"name": f"{entry['name']} (dependency)"}
                )
                failed_or_manual.append((target_obj, reason, entry["url"]))
            print(
                c(
                    f"\n  [!] Transaction aborted: {len(download_failures)} file(s) failed to download. "
                    "Nothing was modified so your Minecraft setup stays consistent.\n",
                    Color.RED,
                    Color.BOLD,
                )
            )
            cleanup_empty_dir(backup_dir)
            summary["status"] = "failed"
            summary["failed"] = [
                {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
            ]
            return summary

        # Step 3: Commit ALL dependencies + updates atomically with shared rollback.
        swaps: list[_SwapRecord] = []
        commit_error: str | None = None
        commit_failed_entry: dict[str, Any] | None = None
        commit_fatal_exc: BaseException | None = None

        for entry, temp_path, dest_path in downloaded_entries:
            try:
                rec = atomic_replace_with_backup(
                    old_path=entry["old_path"],
                    temp_path=temp_path,
                    dest_path=dest_path,
                    backup_dir=backup_dir,
                    allow_overwrite_dest=entry["allow_overwrite_dest"],
                )
                swaps.append(rec)
            except BaseException as fs_err:
                commit_error = (
                    "interrupted by user"
                    if isinstance(fs_err, KeyboardInterrupt)
                    else str(fs_err)
                )
                commit_failed_entry = entry
                if not isinstance(fs_err, Exception):
                    commit_fatal_exc = fs_err
                break

        if commit_error is not None:
            print(
                c(
                    f"\n  [!] Update failed during file swap ({commit_failed_entry['name'] if commit_failed_entry else 'unknown'}: "
                    f"{commit_error}). Rolling back all changes...",
                    Color.RED,
                    Color.BOLD,
                )
            )
            for rec in reversed(swaps):
                for rb_err in _restore_swap(rec):
                    print(c(f"      [!] Rollback warning: {rb_err}", Color.RED))
            for _, tp, _ in downloaded_entries:
                tp.unlink(missing_ok=True)
            cleanup_empty_dir(backup_dir)
            if commit_failed_entry is not None and commit_fatal_exc is None:
                target_obj = (
                    commit_failed_entry["item"]
                    if commit_failed_entry["kind"] == "update"
                    else {"name": f"{commit_failed_entry['name']} (dependency)"}
                )
                failed_or_manual.append((target_obj, commit_error, commit_failed_entry["url"]))
            print(c("      All original files restored.\n", Color.YELLOW))
            if commit_fatal_exc is not None:
                raise commit_fatal_exc
            summary["status"] = "failed"
            summary["failed"] = [
                {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
            ]
            return summary

        # Step 4: Mutate in-memory state ONLY after every swap succeeded.
        other_checked_key = "cf_checked" if platform == "modrinth" else "mr_checked"
        for entry, _, dest_path in downloaded_entries:
            badge = format_release_badge(entry["release_type"])
            if entry["kind"] == "dep":
                spec = entry["spec"]
                old_path = entry["old_path"]
                dep_plat_label = "Modrinth" if spec["platform"] == "modrinth" else "CurseForge"
                new_entry = build_item_entry(dest_path, cfg, compute_hashes=False)
                if is_generic_version(new_entry["installed_version"]):
                    new_entry["installed_version"] = spec["version_label"]
                new_entry["updated_via"] = f"Installed ({dep_plat_label})"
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
                summary["deps_installed"].append(
                    {"name": spec["name"], "filename": spec["filename"], "version": spec["version_label"]}
                )
                print(
                    f"  {chk} {c(spec['name'], Color.GREEN, Color.BOLD)}  "
                    f"{c(f'DEP INSTALLED {chk}', Color.GREEN, Color.BOLD)}  "
                    f"{c('(' + spec['filename'] + ')', Color.DIM)}"
                )
            else:
                item = entry["item"]
                info = item[platform]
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
                item["mod_loaders"] = meta.get("mod_loaders", [])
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

        # Write backup manifest recording both replaced and newly added files for full Undo!
        tx_manifest_entries: list[dict[str, Any]] = []
        for (entry, _, _), rec in zip(downloaded_entries, swaps):
            if rec.backup_old and rec.backup_old.exists() and rec.old_path is not None:
                tx_manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(rec.old_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_old.name,
                    }
                )
            elif rec.backup_dest and rec.backup_dest.exists():
                tx_manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(rec.dest_path),
                        "installed_path": str(rec.dest_path),
                        "backup_file": rec.backup_dest.name,
                    }
                )
            else:
                tx_manifest_entries.append(
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(rec.dest_path),
                        "backup_file": None,
                    }
                )
        write_backup_manifest(
            backup_dir, cfg.key, f"update_{platform}", cfg.directory, tx_manifest_entries
        )

        # Files on disk changed, so force a re-check before updating via the other platform.
        cat_state[other_checked_key] = False
        if any(
            entry["kind"] == "dep"
            and (
                entry["spec"].get("is_pinned")
                or entry["spec"].get("unstable_fallback")
                or not _check_spec_compatibility(entry["spec"], cfg)
            )
            for entry, _, _ in downloaded_entries
        ):
            cat_state[plat_checked_key] = False
        cat_state["checked"] = False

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
    summary["updated"] = [
        {"name": it["name"], "filename": it["filename"], "version": new_v}
        for it, new_v in updated_ok
    ]
    summary["failed"] = [
        {"name": it["name"], "reason": r, "url": u} for it, r, u in failed_or_manual
    ]
    if updated_ok and failed_or_manual:
        summary["status"] = "partial_failure"
    elif updated_ok:
        summary["status"] = "ok"
    elif failed_or_manual:
        summary["status"] = "failed"
    else:
        summary["status"] = "no_updates"
    return summary


# ==============================================================================
# FEATURE: PROJECT DETAILS & CHANGELOG CARD
# ==============================================================================
def _strip_html_basic(text: str) -> str:
    """Strip simple HTML tags from CurseForge changelogs safely without dependencies."""
    cleaned = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    return cleaned.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')


def fetch_project_details(result: dict[str, Any], cfg: ContentConfig) -> dict[str, Any]:
    """Fetch extended metadata (license, sides, categories, changelog snippet) for a search result."""
    platform = result["platform"]
    pid = result["id"]
    details: dict[str, Any] = {
        "name": result["name"],
        "author": result.get("author", "unknown"),
        "platform": platform,
        "summary": result.get("summary", ""),
        "downloads": result.get("downloads", 0),
        "url": result.get("url", ""),
        "license": "unknown",
        "client_side": "unknown",
        "server_side": "unknown",
        "categories": [],
        "game_versions": [],
        "changelog": "",
        "latest_version": "",
    }
    if platform == "modrinth":
        proj = http_json(f"https://api.modrinth.com/v2/project/{pid}")
        if isinstance(proj, dict):
            details["summary"] = proj.get("description") or details["summary"]
            lic = proj.get("license")
            if isinstance(lic, dict):
                details["license"] = lic.get("id") or lic.get("name") or "unknown"
            elif isinstance(lic, str):
                details["license"] = lic
            details["client_side"] = str(proj.get("client_side") or "unknown")
            details["server_side"] = str(proj.get("server_side") or "unknown")
            details["categories"] = list(proj.get("categories") or [])[:8]
            details["game_versions"] = list(proj.get("game_versions") or [])[-10:]
            details["downloads"] = int(proj.get("downloads") or details["downloads"])
        try:
            params = urllib.parse.urlencode({"loaders": json.dumps(list(cfg.modrinth_loaders))})
            vers = http_json(f"https://api.modrinth.com/v2/project/{pid}/version?{params}")
            if isinstance(vers, list) and vers:
                best = vers[0]
                details["latest_version"] = str(best.get("version_number") or "")
                details["changelog"] = str(best.get("changelog") or "").strip()
        except Exception:
            pass
    elif CURSEFORGE_API_KEY:
        headers = {"x-api-key": CURSEFORGE_API_KEY}
        resp = http_json(f"https://api.curseforge.com/v1/mods/{pid}", headers=headers)
        mod = resp.get("data") if isinstance(resp, dict) else None
        if isinstance(mod, dict):
            details["summary"] = mod.get("summary") or details["summary"]
            details["downloads"] = int(mod.get("downloadCount") or details["downloads"])
            cats = mod.get("categories") or []
            details["categories"] = [str(ct.get("name")) for ct in cats if isinstance(ct, dict) and ct.get("name")][:8]
            latest_files = mod.get("latestFiles") or []
            if latest_files and isinstance(latest_files[0], dict):
                lf = latest_files[0]
                details["latest_version"] = str(lf.get("displayName") or lf.get("fileName") or "")
                details["game_versions"] = list(lf.get("gameVersions") or [])[:10]
                fid = lf.get("id")
                if fid:
                    try:
                        cl_resp = http_json(
                            f"https://api.curseforge.com/v1/mods/{pid}/files/{fid}/changelog",
                            headers=headers,
                        )
                        if isinstance(cl_resp, dict) and cl_resp.get("data"):
                            details["changelog"] = _strip_html_basic(str(cl_resp["data"])).strip()
                    except Exception:
                        pass
    return details


def show_project_details_card(result: dict[str, Any], cfg: ContentConfig) -> None:
    """Display a formatted details & changelog card for a catalog search entry."""
    try:
        with Spinner(f"Fetching details for {result['name']}..."):
            info = fetch_project_details(result, cfg)
    except Exception as err:
        print(c(f"\n  [!] Could not load project details: {err}\n", Color.RED))
        return

    accent = Color.GREEN if info["platform"] == "modrinth" else Color.MAGENTA
    print("\n" + c(rule(heavy=False), accent))
    print(c(f"  {info['name']}  ({info['platform'].capitalize()})", accent, Color.BOLD))
    print(c(rule(heavy=False), accent))
    print(f"  Author    : {info['author']}")
    print(f"  Downloads : {format_downloads(int(info['downloads']))}")
    if info["license"] != "unknown":
        print(f"  License   : {info['license']}")
    if info["client_side"] != "unknown" or info["server_side"] != "unknown":
        print(f"  Support   : client={info['client_side']}  server={info['server_side']}")
    if info["categories"]:
        print(f"  Tags      : {', '.join(info['categories'])}")
    if info["game_versions"]:
        print(f"  MC Ver    : {', '.join(str(v) for v in info['game_versions'][:10])}")
    print(f"  Page      : {c(info['url'], Color.BLUE)}")
    if info["summary"]:
        print(f"\n  {truncate(info['summary'], max(60, term_width() * 2))}")
    if info["changelog"]:
        print(c(f"\n  Latest Changelog ({info['latest_version'] or 'latest'}):", Color.BOLD))
        cl_lines = [ln.strip() for ln in info["changelog"].splitlines() if ln.strip()][:8]
        for ln in cl_lines:
            print(f"    {c(truncate(ln, max(40, term_width() - 8)), Color.GRAY)}")
    print()


# ==============================================================================
# FEATURE: VERSION PICKER / DOWNGRADE
# ==============================================================================
def fetch_project_versions(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    cfg: ContentConfig,
    include_all_versions: bool = False,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Fetch up to `limit` selectable install specs (latest first) for version picking/downgrade."""
    specs: list[dict[str, Any]] = []
    default_ext = cfg.extensions[0]

    if platform == "modrinth":
        params_d: dict[str, str] = {"loaders": json.dumps(list(cfg.modrinth_loaders))}
        if not include_all_versions:
            params_d["game_versions"] = json.dumps([cfg.mc_version])
        vers = http_json(
            f"https://api.modrinth.com/v2/project/{project_id}/version?{urllib.parse.urlencode(params_d)}"
        )
        raw_list = vers if isinstance(vers, list) else []
        raw_list = sorted(raw_list, key=lambda v: v.get("date_published") or "", reverse=True)
        for v_obj in raw_list[:limit]:
            spec = _build_modrinth_install_spec(v_obj, project_id, item_name, cfg)
            if spec:
                spec["date_published"] = str(v_obj.get("date_published") or "")[:10]
                specs.append(spec)
    elif CURSEFORGE_API_KEY:
        cf_params: dict[str, Any] = {"pageSize": max(20, limit)}
        if not include_all_versions:
            cf_params["gameVersion"] = cfg.mc_version
        if cfg.curseforge_loader_id is not None:
            cf_params["modLoaderType"] = cfg.curseforge_loader_id
        resp = http_json(
            f"https://api.curseforge.com/v1/mods/{project_id}/files?{urllib.parse.urlencode(cf_params)}",
            headers={"x-api-key": CURSEFORGE_API_KEY},
        )
        raw_files = resp.get("data") or []
        if not include_all_versions:
            raw_files = [f for f in raw_files if _is_cf_file_compatible(f, cfg)]
        raw_files = sorted(raw_files, key=lambda f: f.get("fileDate") or "", reverse=True)
        for f_obj in raw_files[:limit]:
            hv, ha = _extract_cf_hash(f_obj)
            raw_name = f_obj.get("fileName") or f"{item_name}{default_ext}"
            specs.append(
                {
                    "platform": "curseforge",
                    "project_id": project_id,
                    "version_id": None,
                    "file_id": f_obj.get("id"),
                    "name": item_name,
                    "version_label": f_obj.get("displayName") or f_obj.get("fileName", "unknown"),
                    "release_type": CF_RELEASE_TYPES.get(f_obj.get("releaseType") or 1, "release"),
                    "game_versions": list(f_obj.get("gameVersions") or []),
                    "loaders": None,
                    "filename": sanitize_filename(raw_name, f"{item_name}{default_ext}"),
                    "download_url": f_obj.get("downloadUrl"),
                    "page_url": f"{base_url}/files/{f_obj['id']}",
                    "hash_value": hv,
                    "hash_algo": ha,
                    "raw_deps": _extract_cf_deps(f_obj, cfg),
                    "date_published": str(f_obj.get("fileDate") or "")[:10],
                    "unstable_fallback": False,
                }
            )
    return specs


def choose_version_and_install(
    platform: str,
    project_id: str | int,
    item_name: str,
    base_url: str,
    items: list[dict[str, Any]],
    cfg: ContentConfig,
    cat_state: dict[str, Any] | None = None,
    replaces_item: dict[str, Any] | None = None,
    cfg_data: dict[str, Any] | None = None,
) -> None:
    """Display recent versions for a project and transactionally install or downgrade the chosen one."""
    show_all = False
    while True:
        try:
            with Spinner(f"Loading versions for {item_name}..."):
                specs = fetch_project_versions(
                    platform, project_id, item_name, base_url, cfg, include_all_versions=show_all
                )
        except Exception as err:
            print(c(f"\n  [!] Could not fetch versions: {err}\n", Color.RED))
            return

        if not specs and not show_all:
            print(c(f"\n  No versions tagged for MC {cfg.mc_version}.", Color.YELLOW))
            try:
                ans = input(c("  Show versions for ALL MC versions instead? (y/n): ", Color.BOLD)).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if ans in ("y", "yes"):
                show_all = True
                continue
            return
        if not specs:
            print(c("\n  No versions found.\n", Color.YELLOW))
            return

        current_vid = _get_installed_version_id(replaces_item.get(platform)) if replaces_item else None
        current_fid = _get_installed_file_id(replaces_item.get(platform)) if replaces_item else None

        scope = "all MC versions" if show_all else f"MC {cfg.mc_version}"
        print_section_header(f"VERSIONS FOR {item_name.upper()}", len(specs), Color.BLUE, scope)
        rows: list[list[str]] = []
        for idx, sp in enumerate(specs, start=1):
            is_curr = bool(
                (current_vid and sp.get("version_id") == current_vid)
                or (current_fid and sp.get("file_id") == current_fid)
            )
            ver_txt = sp["version_label"] + (" [CURRENT]" if is_curr else "")
            gvs = ", ".join(str(v) for v in (sp.get("game_versions") or [])[:4])
            rows.append([str(idx), ver_txt, sp["release_type"], sp.get("date_published", ""), gvs])
        print_boxed_table(["#", "Version", "Channel", "Date", "MC Versions"], rows, Color.BLUE)

        hint = "'a' toggle all MC" if not show_all else "'f' filter MC"
        try:
            pick = input(c(f"  Pick (1-{len(specs)}) to install, {hint}, 'b' back: ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "a" and not show_all:
            show_all = True
            continue
        if pick == "f" and show_all:
            show_all = False
            continue

        num = parse_positive_int(pick)
        if num is None or num > len(specs):
            print(c("  Invalid selection.\n", Color.YELLOW))
            continue

        chosen = dict(specs[num - 1])
        if not chosen.get("download_url"):
            print(c(f"\n  [!] Manual download required: {chosen['page_url']}\n", Color.YELLOW))
            continue
        if replaces_item is not None:
            chosen["replaces_path"] = replaces_item["path"]
        # Mark pinned so own-platform checked flag is refreshed after downgrading/pinning.
        chosen["is_pinned"] = True

        _, missing_deps, unavail_deps = resolve_required_dependencies(
            chosen, items, cfg, cfg_data=cfg_data
        )
        if isinstance(chosen.get("dep_tree"), dict) and (missing_deps or unavail_deps):
            print(c("\n  Dependency Tree:", Color.BOLD))
            print_dependency_tree(chosen["dep_tree"], indent="    ")

        if unavail_deps:
            print(
                c(
                    f"\n  [!] {len(unavail_deps)} required dependency(s) could not be resolved or are blocked by pin/ignore.",
                    Color.RED,
                    Color.BOLD,
                )
            )
            try:
                force = input(
                    c("  Force install anyway? (y = force / n = cancel): ", Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if force not in ("y", "yes"):
                print(c("  Cancelled.\n", Color.GRAY))
                continue

        batch = [chosen] + missing_deps
        if install_files_batch(batch, items, cfg, require_all=True, cat_state=cat_state):
            return


# ==============================================================================
# FEATURE: ENABLE / DISABLE ITEMS (+ OPTIONS.TXT RESOURCE PACK SYNC)
# ==============================================================================
def update_options_txt_resourcepacks(minecraft_dir: Path, pack_name: str, enable: bool) -> bool:
    """Safely add or remove `file/<pack_name>` in `<minecraft_dir>/options.txt` if present."""
    opts_path = minecraft_dir / "options.txt"
    if not opts_path.is_file():
        return False
    try:
        lines = opts_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False

    target_entry = f"file/{pack_name}"
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith("resourcePacks:"):
            raw_json = line[len("resourcePacks:") :].strip()
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError:
                new_lines.append(line)
                continue
            if not isinstance(parsed, list):
                new_lines.append(line)
                continue
            if enable:
                if target_entry not in parsed:
                    parsed.append(target_entry)
                    updated = True
            else:
                if target_entry in parsed:
                    parsed = [x for x in parsed if x != target_entry]
                    updated = True
            new_lines.append("resourcePacks:" + json.dumps(parsed))
        else:
            new_lines.append(line)

    if not updated:
        return False
    tmp_path: Path | None = None
    try:
        fd, tmp_raw = tempfile.mkstemp(prefix=".mcm_opts_", suffix=".tmp", dir=str(minecraft_dir))
        tmp_path = Path(tmp_raw)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(new_lines) + "\n")
        os.replace(str(tmp_path), str(opts_path))
        return True
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False


def toggle_item_enabled(
    item: dict[str, Any],
    cfg: ContentConfig,
    minecraft_dir: Path | None = None,
) -> tuple[bool, str]:
    """Toggle a local item between enabled and `.disabled` suffix safely."""
    cur_path: Path = item["path"]
    if not cur_path.exists():
        return False, f"File missing on disk: {cur_path.name}"

    currently_disabled = _is_disabled_path(cur_path)
    if currently_disabled:
        new_name = _strip_disabled_suffix(cur_path.name)
    else:
        new_name = cur_path.name + ".disabled"

    dest_path = cur_path.parent / new_name
    if dest_path.exists():
        return False, f"Cannot toggle: '{new_name}' already exists"

    try:
        cur_path.rename(dest_path)
    except OSError as err:
        return False, f"Rename failed: {err}"

    item["path"] = dest_path
    item["filename"] = dest_path.name
    item["disabled"] = not currently_disabled
    item["file_sig"] = _file_signature(dest_path)

    if cfg.key == "resourcepacks" and minecraft_dir is not None:
        base_name = _strip_disabled_suffix(dest_path.name)
        update_options_txt_resourcepacks(minecraft_dir, base_name, enable=currently_disabled)

    state_word = "ENABLED" if currently_disabled else "DISABLED"
    return True, f"{item['name']} -> {state_word} ({dest_path.name})"


def toggle_installed_items_menu(cfg: ContentConfig, cat_state: dict[str, Any], settings: AppSettings) -> None:
    """Interactive Enable / Disable menu for mods, resource packs, data packs, and shaders."""
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = sorted(cat_state["items"], key=lambda m: m["name"].lower())
    print("\n" + c(rule(heavy=True), cfg.accent_color, Color.BOLD))
    print_breadcrumb("Main", cfg.label, "Enable / Disable")
    print(c(f"  ENABLE / DISABLE {cfg.label.upper()} ({len(items)} total)", cfg.accent_color, Color.BOLD))
    print(c(rule(heavy=True), cfg.accent_color, Color.BOLD))

    if not items:
        print(c(f"  No {cfg.label.lower()} installed yet.\n", Color.YELLOW))
        return

    while True:
        rows = []
        for idx, it in enumerate(items, start=1):
            st = c("DISABLED", Color.GRAY) if it.get("disabled") else c("ENABLED", Color.GREEN, Color.BOLD)
            rows.append([str(idx), st, it["name"], it["filename"]])
        print_boxed_table(["#", "State", "Name", "File"], rows, cfg.accent_color)
        try:
            pick = input(
                c(f"  Toggle number(s) (e.g. 1 or 1,3-5), 'b' back: ", Color.BOLD)
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        indices = parse_selection_indices(pick, len(items))
        if not indices:
            print(c("  Invalid selection.\n", Color.YELLOW))
            continue
        print()
        any_toggled = False
        for num in indices:
            ok, msg = toggle_item_enabled(items[num - 1], cfg, settings.minecraft_dir)
            if ok:
                any_toggled = True
            print(f"  {c(g('✓', '+') if ok else g('✗', 'x'), Color.GREEN if ok else Color.RED)} {msg}")
        if any_toggled:
            cat_state["checked"] = False
            cat_state["mr_checked"] = False
            cat_state["cf_checked"] = False
        print()


# ==============================================================================
# FEATURE: PER-MOD PIN / HOLD / IGNORE MANAGER
# ==============================================================================
def pin_or_ignore_menu(cfg: ContentConfig, cat_state: dict[str, Any], settings: AppSettings) -> None:
    """Let users pin/hold versions or ignore local items (saved in `mcm_config.json`)."""
    sync_category_items(cfg, cat_state)
    items: list[dict[str, Any]] = sorted(cat_state["items"], key=lambda m: m["name"].lower())
    cfg_data = settings.config_data

    print("\n" + c(rule(heavy=True), Color.MAGENTA, Color.BOLD))
    print_breadcrumb("Main", cfg.label, "Pin / Ignore")
    print(c(f"  PIN / HOLD / IGNORE {cfg.label.upper()} (saved to {MCM_CONFIG_FILENAME})", Color.MAGENTA, Color.BOLD))
    print(c(rule(heavy=True), Color.MAGENTA, Color.BOLD))
    if not items:
        print(c(f"  No {cfg.label.lower()} installed yet.\n", Color.YELLOW))
        return

    while True:
        rows = []
        for idx, it in enumerate(items, start=1):
            mr_pin = get_item_pin(it, "modrinth", cfg_data)
            cf_pin = get_item_pin(it, "curseforge", cfg_data)
            ign = is_item_ignored(it, cfg_data)
            flag = "IGNORED" if ign else (f"PIN:{mr_pin or cf_pin}" if (mr_pin or cf_pin) else "-")
            rows.append([str(idx), flag, it["name"], it["installed_version"]])
        print_boxed_table(["#", "Rule", "Name", "Version"], rows, Color.MAGENTA)
        try:
            pick = input(
                c("  Item # to edit rule ('b' back): ", Color.BOLD)
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        num = parse_positive_int(pick)
        if num is None or num > len(items):
            print(c("  Invalid selection.\n", Color.YELLOW))
            continue

        item = items[num - 1]
        print(
            f"\n  {c(item['name'], Color.BOLD)} ({item['installed_version']})\n"
            f"    {c('[p]', Color.MAGENTA, Color.BOLD)} Pin/hold current version   "
            f"{c('[i]', Color.YELLOW, Color.BOLD)} Toggle ignore   "
            f"{c('[c]', Color.CYAN, Color.BOLD)} Clear pin   "
            f"{c('[n]', Color.GRAY, Color.BOLD)} Cancel"
        )
        try:
            act = input(c("  Action (p/i/c/n): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        pins: dict[str, str] = cfg_data.setdefault("pinned_versions", {})
        ignored: list[str] = cfg_data.setdefault("ignored_items", [])
        changed = False

        if act == "p":
            mr = item.get("modrinth")
            cf = item.get("curseforge")
            if isinstance(mr, dict) and mr.get("project_id"):
                ver = str(_get_installed_version_id(mr) or item["installed_version"])
                pins[f"modrinth:{mr['project_id']}"] = ver
                changed = True
            if isinstance(cf, dict) and cf.get("mod_id"):
                ver = str(_get_installed_file_id(cf) or item["installed_version"])
                pins[f"curseforge:{cf['mod_id']}"] = ver
                changed = True
            if not changed:
                pins[f"file:{item['filename'].lower()}"] = str(item["installed_version"])
                changed = True
            print(c(f"  Pinned {item['name']} at {item['installed_version']}.\n", Color.MAGENTA))
        elif act == "i":
            match_keys = _item_ignore_keys(item)
            existing_matches = [x for x in ignored if str(x).lower() in match_keys]
            if existing_matches:
                cfg_data["ignored_items"] = [x for x in ignored if str(x).lower() not in match_keys]
                print(c(f"  Un-ignored {item['name']}.\n", Color.GREEN))
            else:
                ignored.append(str(item["filename"]).lower())
                print(c(f"  Ignored {item['name']} during updates.\n", Color.YELLOW))
            changed = True
        elif act == "c":
            for plat in ("modrinth", "curseforge"):
                info = item.get(plat)
                if isinstance(info, dict):
                    pid = info.get("project_id" if plat == "modrinth" else "mod_id")
                    if pid is not None and f"{plat}:{pid}" in pins:
                        del pins[f"{plat}:{pid}"]
                        changed = True
            for k in (f"file:{item['filename'].lower()}", f"id:{item['item_id'].lower()}"):
                if k in pins:
                    del pins[k]
                    changed = True
            print(c(f"  Cleared pins for {item['name']}.\n", Color.CYAN))

        if changed:
            try:
                save_instance_config(settings.minecraft_dir, cfg_data)
            except OSError as err:
                print(c(f"  [!] Failed to save {MCM_CONFIG_FILENAME}: {err}\n", Color.RED))


# ==============================================================================
# FEATURE: HEALTH CHECK / DOCTOR
# ==============================================================================
def run_doctor(
    settings: AppSettings,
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
            items = scan_local_items(cfg, compute_hashes=False)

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
                    validate_archive_file(it["path"], verify_crc=False)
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


def doctor_menu(settings: AppSettings, states: dict[str, dict[str, Any]] | None = None) -> None:
    """Run and display the interactive Health Check / Doctor diagnostic report."""
    print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
    print_breadcrumb("Main", "Doctor")
    print(c("  HEALTH CHECK / DOCTOR", Color.CYAN, Color.BOLD))
    print(c(rule(heavy=True), Color.CYAN, Color.BOLD))

    with Spinner("Scanning instance for conflicts, corrupt archives, and leftover files..."):
        report = run_doctor(settings, states)

    print(
        f"  Checked: {c(str(report['total_checked']), Color.BOLD)} items  |  "
        f"Errors: {c(str(report['errors']), Color.RED if report['errors'] else Color.GREEN, Color.BOLD)}  |  "
        f"Warnings: {c(str(report['warnings']), Color.YELLOW if report['warnings'] else Color.GREEN, Color.BOLD)}  |  "
        f"Disabled: {c(str(report['disabled_count']), Color.GRAY)}"
    )

    if not report["issues"]:
        print(c(f"\n  {g('✓', '+')} No issues detected! Your instance looks healthy.\n", Color.GREEN, Color.BOLD))
        return

    rows = []
    for iss in report["issues"]:
        sev = c("ERROR", Color.RED, Color.BOLD) if iss["severity"] == "error" else c("WARN", Color.YELLOW, Color.BOLD)
        rows.append([sev, iss["category"], iss["item"], iss["message"]])
    print()
    print_boxed_table(["Level", "Type", "Item", "Details"], rows, Color.CYAN)

    if report["part_files"]:
        try:
            ans = input(c(f"\n  Remove {len(report['part_files'])} leftover .part temp file(s)? (y/n): ", Color.BOLD)).strip().lower()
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
            print(c(f"  Cleaned up {removed} leftover .part file(s).\n", Color.GREEN))
    print()


# ==============================================================================
# FEATURE: MODPACK .MRPACK EXPORT & TRANSACTIONAL IMPORT
# ==============================================================================
def _mrpack_loader_key(loader: str | None) -> str:
    return {
        "fabric": "fabric-loader",
        "quilt": "quilt-loader",
        "forge": "forge",
        "neoforge": "neoforge",
    }.get((loader or "fabric").lower(), "fabric-loader")


def _safe_mrpack_relpath(raw_path: str) -> Path | None:
    """Validate a `.mrpack` relative path so imports can never escape the Minecraft directory."""
    if not raw_path or raw_path.startswith(("/", "\\")):
        return None
    norm = raw_path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return Path(*parts)


def export_mrpack(
    settings: AppSettings,
    output_path: Path,
    pack_name: str | None = None,
    include_local_overrides: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Export the active instance's mods as a Modrinth `.mrpack` v1 archive (stdlib `zipfile`).
    Returns `(ok, message, summary)`.
    """
    mods_cfg = next(c for c in settings.content_types if c.key == "mods")
    items = scan_local_items(mods_cfg, compute_hashes=True, compute_cf_fingerprint=False)
    active = [it for it in items if not it.get("disabled") and not it.get("is_dir") and it.get("sha512")]

    hashes = list({it["sha512"] for it in active})
    known_map: dict[str, Any] = {}
    for h_chunk in chunked(hashes, MODRINTH_HASH_CHUNK):
        try:
            resp = http_json(
                "https://api.modrinth.com/v2/version_files",
                method="POST",
                payload={"hashes": h_chunk, "algorithm": "sha512"},
            )
            if isinstance(resp, dict):
                known_map.update(resp)
        except Exception as err:
            return False, f"Modrinth lookup failed during export: {err}", {}

    index_files: list[dict[str, Any]] = []
    override_items: list[dict[str, Any]] = []

    for it in active:
        h = it["sha512"]
        ver_obj = known_map.get(h)
        matched_file: dict[str, Any] | None = None
        if isinstance(ver_obj, dict):
            for f_obj in (ver_obj.get("files") or []):
                if ((f_obj.get("hashes") or {}).get("sha512") or "").lower() == h.lower():
                    matched_file = f_obj
                    break
        if matched_file and matched_file.get("url"):
            sha1 = (matched_file.get("hashes") or {}).get("sha1")
            if not sha1:
                try:
                    sha1 = compute_file_hash(it["path"], "sha1")
                except OSError:
                    sha1 = ""
            file_sz = matched_file.get("size")
            if not isinstance(file_sz, int):
                try:
                    file_sz = it["path"].stat().st_size
                except OSError:
                    file_sz = 0
            index_files.append(
                {
                    "path": f"mods/{it['filename']}",
                    "hashes": {"sha1": sha1, "sha512": h},
                    "env": {"client": "required", "server": "required"},
                    "downloads": [matched_file["url"]],
                    "fileSize": file_sz,
                }
            )
        else:
            override_items.append(it)

    deps: dict[str, str] = {"minecraft": settings.mc_version}
    if settings.modrinth_loader:
        deps[_mrpack_loader_key(settings.modrinth_loader)] = "*"

    index_data = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": pack_name or f"{settings.minecraft_dir.name}-export",
        "summary": f"Exported by MCM for Minecraft {settings.mc_version}",
        "files": index_files,
        "dependencies": deps,
    }

    output_path = output_path.expanduser()
    if output_path.suffix.lower() != ".mrpack":
        output_path = output_path.with_suffix(".mrpack")

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("modrinth.index.json", json.dumps(index_data, indent=2))
            if include_local_overrides:
                for ov in override_items:
                    zf.write(ov["path"], f"overrides/mods/{ov['filename']}")
    except OSError as err:
        return False, f"Could not write .mrpack file: {err}", {}

    summary = {
        "indexed": len(index_files),
        "overrides_included": len(override_items) if include_local_overrides else 0,
        "unmatched_skipped": 0 if include_local_overrides else len(override_items),
        "path": str(output_path),
    }
    return True, f"Exported {len(index_files)} indexed mod(s) to {output_path}", summary


def _check_mrpack_compatibility(
    index: dict[str, Any], settings: AppSettings
) -> list[str]:
    """Compare `.mrpack` `dependencies` (MC version + loader) against the active instance."""
    deps = index.get("dependencies")
    if not isinstance(deps, dict):
        return []
    mismatches: list[str] = []
    req_mc = deps.get("minecraft")
    if req_mc and str(req_mc).strip().lower() != settings.mc_version.lower():
        mismatches.append(f"Minecraft version mismatch: pack requires {req_mc}, instance is {settings.mc_version}")
    loader_keys = {
        "fabric-loader": "fabric",
        "quilt-loader": "quilt",
        "forge": "forge",
        "neoforge": "neoforge",
    }
    pack_loaders = [ldr for k, ldr in loader_keys.items() if k in deps]
    if pack_loaders and settings.modrinth_loader:
        if settings.modrinth_loader.lower() not in pack_loaders:
            mismatches.append(
                f"Loader mismatch: pack requires {'/'.join(pack_loaders)}, instance is {settings.modrinth_loader}"
            )
    return mismatches


def import_mrpack(
    mrpack_path: Path,
    settings: AppSettings,
    dry_run: bool = False,
    allow_mismatch: bool = False,
) -> tuple[bool, str]:
    """
    Safely and transactionally import a Modrinth `.mrpack` v1 archive:
      - Checks Minecraft version and loader compatibility against `settings`
      - Rejects path traversal entries in both `files` and `overrides/`
      - Deduplicates override vs. indexed download destinations (override wins)
      - Downloads & hash-verifies every indexed file into unique `.part` files first
      - Commits files + overrides atomically with full rollback on error
      - Writes `mcm_manifest.json` so the entire import can be undone from Backups & Restore
    """
    mrpack_path = mrpack_path.expanduser()
    if not mrpack_path.is_file():
        return False, f"File not found: {mrpack_path}"

    try:
        with zipfile.ZipFile(mrpack_path, "r") as zf:
            if "modrinth.index.json" not in zf.namelist():
                return False, "Invalid .mrpack: missing modrinth.index.json"
            index = json.loads(zf.read("modrinth.index.json").decode("utf-8-sig"))
            if not isinstance(index, dict) or index.get("formatVersion") != 1:
                return False, "Unsupported .mrpack formatVersion (expected 1)"
            raw_files = index.get("files")
            if not isinstance(raw_files, list):
                return False, "Invalid .mrpack: 'files' must be a list"

            mismatches = _check_mrpack_compatibility(index, settings)
            if mismatches and not allow_mismatch and not dry_run:
                return False, "Incompatible .mrpack: " + "; ".join(mismatches)

            override_members: list[tuple[str, Path]] = []
            override_dest_keys: set[str] = set()
            for name in zf.namelist():
                if name.startswith("overrides/") and not name.endswith("/"):
                    rel_raw = name[len("overrides/") :]
                    rel = _safe_mrpack_relpath(rel_raw)
                    if rel is None:
                        return False, f"Unsafe override path in .mrpack: {name}"
                    dest = settings.minecraft_dir / rel
                    override_members.append((name, dest))
                    override_dest_keys.add(os.path.normcase(str(dest.resolve())))

            planned_downloads: list[dict[str, Any]] = []
            for f_ent in raw_files:
                if not isinstance(f_ent, dict):
                    continue
                rel = _safe_mrpack_relpath(str(f_ent.get("path") or ""))
                urls = f_ent.get("downloads") or []
                if rel is None or not urls:
                    return False, f"Invalid or unsafe file entry in .mrpack: {f_ent.get('path')}"
                dest = settings.minecraft_dir / rel
                # Override wins over indexed download when both target the exact same path.
                if os.path.normcase(str(dest.resolve())) in override_dest_keys:
                    continue
                hashes = f_ent.get("hashes") or {}
                hv = hashes.get("sha512") or hashes.get("sha1")
                ha = "sha512" if hashes.get("sha512") else ("sha1" if hashes.get("sha1") else None)
                planned_downloads.append(
                    {
                        "rel": rel,
                        "dest": dest,
                        "url": str(urls[0]),
                        "hash_value": hv,
                        "hash_algo": ha,
                    }
                )

            if dry_run:
                warn_suffix = f" [MISMATCH: {'; '.join(mismatches)}]" if mismatches else ""
                return (
                    True,
                    f"[DRY RUN] {index.get('name', mrpack_path.stem)}: "
                    f"{len(planned_downloads)} download(s), {len(override_members)} override(s){warn_suffix}",
                )

            # Download everything to temp files before touching target paths.
            active_temps: list[Path] = []
            staged: list[tuple[Path, Path]] = []
            temp_lock = threading.Lock()
            progress = DownloadProgressTracker(len(planned_downloads))

            def _dl(ent: dict[str, Any]) -> tuple[Path | None, Path, str | None]:
                dest: Path = ent["dest"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                tp = make_unique_temp_path(dest.parent, dest.name)
                with temp_lock:
                    active_temps.append(tp)
                try:
                    download_file(
                        ent["url"],
                        tp,
                        expected_hash=ent["hash_value"],
                        hash_algo=ent["hash_algo"],
                        validate_zip=dest.suffix.lower() in (".zip", ".jar"),
                        progress=progress,
                    )
                    progress.mark_file_done()
                    return tp, dest, None
                except Exception as err:
                    progress.mark_file_done()
                    tp.unlink(missing_ok=True)
                    return None, dest, str(err)

            dl_errors: list[str] = []
            dl_succeeded = False
            try:
                if planned_downloads:
                    with ThreadPoolExecutor(max_workers=min(DOWNLOAD_WORKERS, len(planned_downloads))) as pool:
                        for tp, dest, err in pool.map(_dl, planned_downloads):
                            if err or tp is None:
                                dl_errors.append(f"{dest.name}: {err}")
                            else:
                                staged.append((tp, dest))
                if dl_errors:
                    return False, f"Import aborted ({len(dl_errors)} failed): {dl_errors[0]}"

                for member_name, dest in override_members:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tp = make_unique_temp_path(dest.parent, dest.name)
                    active_temps.append(tp)
                    tp.write_bytes(zf.read(member_name))
                    staged.append((tp, dest))
                dl_succeeded = True
            finally:
                progress.finish()
                if not dl_succeeded:
                    for tp in active_temps:
                        try:
                            tp.unlink(missing_ok=True)
                        except OSError:
                            pass
    except (zipfile.BadZipFile, OSError, json.JSONDecodeError, UnicodeDecodeError) as err:
        return False, f"Could not read .mrpack: {err}"

    # Commit staged files transactionally with backup manifest and rollback!
    backup_dir = create_unique_backup_dir(settings.backup_root, "mrpack_import")
    swaps: list[_SwapRecord] = []
    manifest_entries: list[dict[str, Any]] = []
    commit_err: str | None = None
    fatal_exc: BaseException | None = None

    try:
        for tp, dest in staged:
            old_if_exists = dest if dest.exists() else None
            rec = atomic_replace_with_backup(
                old_path=old_if_exists,
                temp_path=tp,
                dest_path=dest,
                backup_dir=backup_dir,
                allow_overwrite_dest=False,
            )
            swaps.append(rec)
            if rec.backup_old and rec.backup_old.exists():
                manifest_entries.append(
                    {
                        "action": "replaced",
                        "original_path": str(dest),
                        "installed_path": str(dest),
                        "backup_file": rec.backup_old.name,
                    }
                )
            else:
                manifest_entries.append(
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(dest),
                        "backup_file": None,
                    }
                )
    except BaseException as err:
        commit_err = str(err)
        if not isinstance(err, Exception):
            fatal_exc = err

    if commit_err is not None:
        for rec in reversed(swaps):
            _restore_swap(rec)
        for tp, _ in staged:
            tp.unlink(missing_ok=True)
        cleanup_empty_dir(backup_dir)
        if fatal_exc is not None:
            raise fatal_exc
        return False, f"Import failed during swap ({commit_err}). All changes rolled back."

    write_backup_manifest(backup_dir, "modpack", "mrpack_import", settings.minecraft_dir, manifest_entries)
    return True, f"Imported {len(staged)} file(s) from {mrpack_path.name} (undo snapshot: {backup_dir.name})"


def modpack_menu(settings: AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive menu for exporting and importing `.mrpack` modpacks."""
    print("\n" + c(rule(heavy=True), Color.BLUE, Color.BOLD))
    print_breadcrumb("Main", "Modpack (.mrpack)")
    print(c("  MODPACK IMPORT / EXPORT (.mrpack)", Color.BLUE, Color.BOLD))
    print(c(rule(heavy=True), Color.BLUE, Color.BOLD))
    print(f"  {c('[1]', Color.GREEN, Color.BOLD)} Export current mods to .mrpack")
    print(f"  {c('[2]', Color.BLUE, Color.BOLD)} Import .mrpack into this instance")
    print(f"  {c('[b]', Color.GRAY, Color.BOLD)} Back\n")
    try:
        ch = input(c("  Select (1, 2, b): ", Color.BOLD)).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return
    if ch == "1":
        default_out = settings.minecraft_dir / f"{settings.minecraft_dir.name}.mrpack"
        try:
            raw_out = input(c(f"  Output path [{default_out}]: ", Color.BOLD)).strip().strip('"')
            inc = input(c("  Include unmatched local mods inside overrides/? (y/n): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        out_path = Path(raw_out) if raw_out else default_out
        with Spinner("Matching mods on Modrinth and building .mrpack..."):
            ok, msg, summary = export_mrpack(
                settings, out_path, include_local_overrides=inc in ("y", "yes")
            )
        print(c(f"\n  {msg}", Color.GREEN if ok else Color.RED))
        if ok and summary.get("unmatched_skipped"):
            print(c(f"  Skipped {summary['unmatched_skipped']} unmatched local mod(s).", Color.GRAY))
        print()
    elif ch == "2":
        try:
            raw_in = input(c("  Path to .mrpack file: ", Color.BOLD)).strip().strip('"')
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not raw_in:
            return
        ok_dry, dry_msg = import_mrpack(Path(raw_in), settings, dry_run=True)
        print(c(f"\n  {dry_msg}", Color.CYAN if ok_dry else Color.RED))
        if not ok_dry:
            print()
            return
        has_mismatch = "[MISMATCH:" in dry_msg
        try:
            prompt_txt = (
                "  Force import despite mismatch? (y/n): "
                if has_mismatch
                else "  Proceed with import? (y/n): "
            )
            go = input(c(prompt_txt, Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if go not in ("y", "yes"):
            print(c("  Cancelled.\n", Color.GRAY))
            return
        ok, msg = import_mrpack(Path(raw_in), settings, dry_run=False, allow_mismatch=has_mismatch)
        print(c(f"\n  {msg}\n", Color.GREEN if ok else Color.RED))
        if ok:
            for st in states.values():
                st["loaded"] = False
                st["checked"] = False
                st["mr_checked"] = False
                st["cf_checked"] = False


# ==============================================================================
# FEATURE: BACKUPS & RESTORE MENU
# ==============================================================================
def backups_and_restore_menu(settings: AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """List, inspect, restore (full batch or selected files), and prune `MCM_BACKUPS/`."""
    while True:
        snaps = list_backup_snapshots(settings.backup_root)
        print("\n" + c(rule(heavy=True), Color.YELLOW, Color.BOLD))
        print_breadcrumb("Main", "Backups & Restore")
        print(c(f"  BACKUPS & RESTORE ({len(snaps)} snapshot(s) in {settings.backup_root.name}{os.sep})", Color.YELLOW, Color.BOLD))
        print(c(rule(heavy=True), Color.YELLOW, Color.BOLD))
        if not snaps:
            print(c("  No backup snapshots yet.\n", Color.GRAY))
            return

        rows = []
        for idx, s in enumerate(snaps, start=1):
            ts = (s["created_at"][:19].replace("T", " ")) if s["created_at"] else "legacy"
            rows.append([str(idx), ts, s["operation"], str(len(s["entries"])), format_bytes(s["size_bytes"])])
        print_boxed_table(["#", "Date (UTC)", "Operation", "Files", "Size"], rows, Color.YELLOW)
        print(f"  {c('[#]', Color.BOLD)} Inspect & restore snapshot   {c('[p]', Color.RED, Color.BOLD)} Prune old snapshots   {c('[b]', Color.GRAY, Color.BOLD)} Back\n")

        try:
            pick = input(c("  Select option: ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "p":
            try:
                raw_k = input(c("  Keep newest how many snapshots? [5]: ", Color.BOLD)).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            keep_n = parse_positive_int(raw_k) if raw_k else 5
            if keep_n is None:
                print(c("  Invalid number.\n", Color.YELLOW))
                continue
            rem, freed = prune_backup_snapshots(settings.backup_root, keep_newest=keep_n)
            print(c(f"  Removed {rem} snapshot(s), freed {format_bytes(freed)}.\n", Color.GREEN))
            continue

        num = parse_positive_int(pick)
        if num is None or num > len(snaps):
            print(c("  Invalid selection.\n", Color.YELLOW))
            continue

        snap = snaps[num - 1]
        print_section_header(snap["name"], len(snap["entries"]), Color.YELLOW, snap["operation"])
        ent_rows = []
        for i_e, ent in enumerate(snap["entries"], start=1):
            disp = Path(ent.get("original_path") or ent.get("installed_path") or ent.get("backup_file") or "?").name
            ent_rows.append([str(i_e), ent.get("action", "replaced"), disp])
        print_boxed_table(["#", "Action", "File"], ent_rows, Color.YELLOW)
        try:
            ans = input(c("  Restore (a = entire batch / 1,3 = selected files / n = cancel): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if ans == "a":
            ok, msg, warns = restore_backup_snapshot(snap, settings.backup_root)
        elif ans in ("n", "no", "", "b"):
            continue
        else:
            sel = parse_selection_indices(ans, len(snap["entries"]))
            if not sel:
                print(c("  Invalid selection.\n", Color.YELLOW))
                continue
            ok, msg, warns = restore_backup_snapshot(snap, settings.backup_root, entry_indices=sel)

        print(c(f"\n  {msg}", Color.GREEN if ok else Color.RED))
        for w in warns:
            print(c(f"  [!] {w}", Color.YELLOW))
        if ok:
            for st in states.values():
                st["checked"] = False
                st["mr_checked"] = False
                st["cf_checked"] = False
        print()


# ==============================================================================
# FEATURE: INSTANCE / PROFILE SWITCHER
# ==============================================================================
def _format_instance_summary(mc_path: Path) -> str:
    """Return a short `MC / Loader` summary peeked safely from `mcm_config.json`."""
    if not mc_path.is_dir():
        return "missing"
    cfg = load_instance_config(mc_path)
    ver = str(cfg.get("mc_version") or "").strip()
    ldr = str(cfg.get("modrinth_loader") or "").strip().capitalize()
    if ver and ldr:
        return f"{ver} / {ldr}"
    if ver:
        return ver
    if ldr:
        return ldr
    return "-"


def switch_instance_menu(settings: AppSettings) -> AppSettings | None:
    """Full interactive Instance Manager: switch, create, clone, rename, bookmark, and delete."""
    current = settings
    changed = False

    while True:
        instances = discover_minecraft_instances()
        missing = list_missing_saved_instances()
        combined = instances + [dict(m, _missing="1") for m in missing]

        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print_breadcrumb("Main", "Instances")
        print(c("  INSTANCE / PROFILE MANAGER", Color.CYAN, Color.BOLD))
        print(c(rule(heavy=True), Color.CYAN, Color.BOLD))

        rows = []
        for idx, inst in enumerate(combined, start=1):
            is_curr = same_path(Path(inst["path"]), current.minecraft_dir)
            is_miss = inst.get("_missing") == "1"
            tag = " [CURRENT]" if is_curr else (" [MISSING]" if is_miss else "")
            meta_txt = "missing folder" if is_miss else _format_instance_summary(Path(inst["path"]))
            rows.append([str(idx), inst["source"], inst["name"] + tag, meta_txt, inst["path"]])
        if rows:
            print_boxed_table(["#", "Source", "Instance", "MC / Loader", "Path"], rows, Color.CYAN)
        else:
            print(c("  No instances detected yet. Press [n] to create one!\n", Color.YELLOW))

        print(
            f"  {c('[#]', Color.CYAN, Color.BOLD)} Switch   "
            f"{c('[n]', Color.GREEN, Color.BOLD)} New   "
            f"{c('[c]', Color.BLUE, Color.BOLD)} Clone   "
            f"{c('[e]', Color.YELLOW, Color.BOLD)} Rename   "
            f"{c('[d]', Color.RED, Color.BOLD)} Delete   "
            f"{c('[a]', Color.MAGENTA, Color.BOLD)} Add Path   "
            f"{c('[b]', Color.GRAY, Color.BOLD)} Back\n"
        )
        try:
            pick = input(c("  Select instance # (or n/c/e/d/a/b): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return current if changed else None
        if not pick or pick in ("b", "back"):
            print()
            return current if changed else None

        # --- CREATE NEW INSTANCE ---
        if pick == "n":
            try:
                raw_name = input(c("  New instance name: ", Color.BOLD)).strip()
                if not raw_name:
                    print(c("  Cancelled (empty name).\n", Color.GRAY))
                    continue
                default_dest = _default_instances_root() / _slugify_instance_name(raw_name)
                raw_dir = input(
                    c(f"  Folder path (Enter = {default_dest}): ", Color.BOLD)
                ).strip().strip('"').strip("'")
                ver = prompt_for_mc_version()
                ldr, _cf_id = prompt_for_loader(allow_skip=True)
                ch = prompt_for_release_channel("release")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            ok, msg, entry = create_instance(
                raw_name,
                mc_version=ver,
                loader=ldr,
                release_channel=ch,
                target_dir=Path(raw_dir) if raw_dir else None,
            )
            print(c(f"  {'✓' if ok else '[!]'} {msg}", Color.GREEN if ok else Color.RED))
            if ok and entry:
                try:
                    go = input(c("  Switch to this new instance now? (y/n): ", Color.BOLD)).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    continue
                if go in ("y", "yes", ""):
                    current = resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                    current.instance_name = entry["name"]
                    return current
            continue

        # --- CLONE EXISTING INSTANCE ---
        if pick == "c":
            if not instances:
                print(c("  No existing instances to clone.\n", Color.YELLOW))
                continue
            try:
                raw_idx = input(c("  Source instance # to clone: ", Color.BOLD)).strip()
                s_num = parse_positive_int(raw_idx)
                if s_num is None or s_num > len(instances):
                    print(c("  Invalid source instance #.\n", Color.YELLOW))
                    continue
                src_inst = instances[s_num - 1]
                new_name = input(c(f"  Name for clone of '{src_inst['name']}': ", Color.BOLD)).strip()
                if not new_name:
                    print(c("  Cancelled.\n", Color.GRAY))
                    continue
                inc_saves_raw = input(c("  Include worlds (saves/)? (y/N): ", Color.BOLD)).strip().lower()
                inc_saves = inc_saves_raw in ("y", "yes")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            ok, msg, entry = clone_instance(
                Path(src_inst["path"]),
                new_name,
                include_saves=inc_saves,
            )
            print(c(f"  {'✓' if ok else '[!]'} {msg}", Color.GREEN if ok else Color.RED))
            if ok and entry:
                try:
                    go = input(c("  Switch to the cloned instance now? (y/n): ", Color.BOLD)).strip().lower()
                except (KeyboardInterrupt, EOFError):
                    print()
                    continue
                if go in ("y", "yes"):
                    current = resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                    current.instance_name = entry["name"]
                    return current
            continue

        # --- RENAME INSTANCE ---
        if pick == "e":
            if not combined:
                print(c("  No instances to rename.\n", Color.YELLOW))
                continue
            try:
                raw_idx = input(c("  Instance # to rename: ", Color.BOLD)).strip()
                r_num = parse_positive_int(raw_idx)
                if r_num is None or r_num > len(combined):
                    print(c("  Invalid instance #.\n", Color.YELLOW))
                    continue
                target_inst = combined[r_num - 1]
                new_name = input(c(f"  New name for '{target_inst['name']}': ", Color.BOLD)).strip()
                if not new_name:
                    print(c("  Cancelled.\n", Color.GRAY))
                    continue
                ren_folder = False
                if (
                    target_inst["source"] in ("MCM", "Saved")
                    and target_inst.get("_missing") != "1"
                    and not is_protected_instance_path(Path(target_inst["path"]))
                ):
                    rf_raw = input(c("  Also rename folder on disk? (y/N): ", Color.BOLD)).strip().lower()
                    ren_folder = rf_raw in ("y", "yes")
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            old_path = Path(target_inst["path"])
            was_current = same_path(old_path, current.minecraft_dir)
            ok, msg, entry = rename_instance(old_path, new_name, rename_folder=ren_folder)
            print(c(f"  {'✓' if ok else '[!]'} {msg}", Color.GREEN if ok else Color.RED))
            if ok and entry and was_current:
                new_path = Path(entry["path"])
                if not same_path(new_path, current.minecraft_dir):
                    current = resolve_startup_settings(minecraft_dir_override=new_path)
                current.instance_name = entry["name"]
                changed = True
            continue

        # --- DELETE / REMOVE INSTANCE ---
        if pick == "d":
            if not combined:
                print(c("  No instances to delete or remove.\n", Color.YELLOW))
                continue
            try:
                raw_idx = input(c("  Instance # to delete/remove: ", Color.BOLD)).strip()
                d_num = parse_positive_int(raw_idx)
                if d_num is None or d_num > len(combined):
                    print(c("  Invalid instance #.\n", Color.YELLOW))
                    continue
                target_inst = combined[d_num - 1]
                t_path = Path(target_inst["path"])
                is_miss = target_inst.get("_missing") == "1"
                print(f"\n  Target: {c(target_inst['name'], Color.BOLD)}  ({target_inst['source']})  {t_path}")
                if is_miss:
                    mode = "r"
                else:
                    if target_inst["source"] not in ("MCM", "Saved"):
                        print(
                            c(
                                f"  [!] Warning: This is a {target_inst['source']}-managed folder. "
                                "Deleting files removes it from that launcher too!",
                                Color.YELLOW,
                            )
                        )
                    print(
                        f"  {c('[1]', Color.YELLOW, Color.BOLD)} Remove bookmark only (keep all files)\n"
                        f"  {c('[2]', Color.RED, Color.BOLD)} Permanently delete folder from disk"
                    )
                    mode_pick = input(c("  Choose (1/2, Enter = cancel): ", Color.BOLD)).strip()
                    if mode_pick == "1":
                        mode = "r"
                    elif mode_pick == "2":
                        mode = "p"
                    else:
                        print(c("  Cancelled.\n", Color.GRAY))
                        continue

                delete_files = False
                if mode == "p":
                    if is_protected_instance_path(t_path):
                        print(c(f"  [!] Refusing to delete protected folder: {t_path}\n", Color.RED))
                        continue
                    confirm = input(
                        c("  Type DELETE (all caps) to permanently erase this folder: ", Color.RED, Color.BOLD)
                    ).strip()
                    if confirm != "DELETE":
                        print(c("  Cancelled — nothing was deleted.\n", Color.GRAY))
                        continue
                    delete_files = True
            except (KeyboardInterrupt, EOFError):
                print()
                continue

            was_current = same_path(t_path, current.minecraft_dir)
            ok, msg = delete_instance(t_path, delete_files=delete_files)
            print(c(f"  {'✓' if ok else '[!]'} {msg}", Color.GREEN if ok else Color.RED))
            if ok and delete_files and was_current:
                remaining = discover_minecraft_instances()
                fallback = Path(remaining[0]["path"]) if remaining else detect_minecraft_dir()
                current = resolve_startup_settings(minecraft_dir_override=fallback, noninteractive=True)
                if remaining:
                    current.instance_name = remaining[0]["name"]
                print(c(f"  Switched active session to: {current.minecraft_dir}", Color.YELLOW))
                changed = True
            continue

        # --- ADD EXISTING CUSTOM PATH ---
        if pick == "a":
            try:
                raw_path = input(c("  Existing .minecraft/instance path: ", Color.BOLD)).strip().strip('"').strip("'")
                if not raw_path:
                    print(c("  Cancelled.\n", Color.GRAY))
                    continue
                target = Path(raw_path).expanduser()
                raw_name = input(c(f"  Profile name (Enter = {target.name}): ", Color.BOLD)).strip()
            except (KeyboardInterrupt, EOFError):
                print()
                continue
            ok, msg, entry = add_saved_instance(raw_name or target.name, target, source="Saved")
            print(c(f"  {'✓' if ok else '[!]'} {msg}", Color.GREEN if ok else Color.RED))
            if ok and entry:
                current = resolve_startup_settings(minecraft_dir_override=Path(entry["path"]))
                current.instance_name = entry["name"]
                return current
            continue

        # --- SWITCH TO EXISTING INSTANCE # ---
        num = parse_positive_int(pick)
        if num is None or num > len(combined):
            print(c("  Invalid selection.\n", Color.YELLOW))
            continue
        chosen = combined[num - 1]
        if chosen.get("_missing") == "1":
            print(c(f"  [!] Folder missing on disk: {chosen['path']} (press [d] to remove bookmark).\n", Color.RED))
            continue
        current = resolve_startup_settings(minecraft_dir_override=Path(chosen["path"]))
        current.instance_name = chosen["name"]
        return current


# ==============================================================================
# FEATURE: DIRECT CLI SUBCOMMANDS (SCRIPTING & POWER USERS)
# ==============================================================================
def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcm.py",
        description="Minecraft Content Manager (Modrinth + CurseForge CLI)",
    )
    sub = parser.add_subparsers(dest="command")

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dir", dest="mc_dir", default=None, help="Path to .minecraft/instance folder")
        p.add_argument("--mc", dest="mc_version", default=None, help="Target Minecraft version")
        p.add_argument("--loader", dest="loader", default=None, help="Mod loader (fabric/neoforge/forge/quilt)")
        p.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_scan = sub.add_parser("scan", help="Scan & check installed content for updates")
    _add_common(p_scan)
    p_scan.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")

    p_upd = sub.add_parser("update", help="Update installed content from Modrinth or CurseForge")
    _add_common(p_upd)
    p_upd.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")
    p_upd.add_argument("--platform", choices=["modrinth", "curseforge"], default="modrinth")
    p_upd.add_argument("--all", dest="update_all", action="store_true", help="Confirm all safe updates non-interactively")
    p_upd.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview updates without modifying files")

    p_search = sub.add_parser("search", help="Search Modrinth & CurseForge catalogs")
    _add_common(p_search)
    p_search.add_argument("query", help="Search term")
    p_search.add_argument("--category", choices=["mods", "resourcepacks", "datapacks", "shaderpacks"], default="mods")

    p_doc = sub.add_parser("doctor", help="Run instance health diagnostics")
    _add_common(p_doc)

    p_bkp = sub.add_parser("backup", help="Manage MCM_BACKUPS snapshots")
    bkp_sub = p_bkp.add_subparsers(dest="backup_action", required=True)
    p_bl = bkp_sub.add_parser("list", help="List snapshots")
    _add_common(p_bl)
    p_br = bkp_sub.add_parser("restore", help="Restore a snapshot by name")
    _add_common(p_br)
    p_br.add_argument("snapshot", help="Snapshot folder name")
    p_bp = bkp_sub.add_parser("prune", help="Delete older snapshots")
    _add_common(p_bp)
    p_bp.add_argument("--keep", type=int, default=5, help="Number of newest snapshots to keep")

    p_exp = sub.add_parser("export", help="Export mods to a Modrinth .mrpack archive")
    _add_common(p_exp)
    p_exp.add_argument("output", help="Output .mrpack path")
    p_exp.add_argument("--include-local", action="store_true", help="Include unmatched JARs in overrides/")

    p_imp = sub.add_parser("import", help="Import a Modrinth .mrpack archive")
    _add_common(p_imp)
    p_imp.add_argument("input", help="Input .mrpack path")
    p_imp.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview without modifying files")
    p_imp.add_argument("--force", dest="force", action="store_true", help="Allow MC version/loader mismatch")

    p_inst = sub.add_parser("instances", help="List, create, clone, rename, bookmark, or delete instances")
    p_inst.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    inst_sub = p_inst.add_subparsers(dest="instances_action", required=False)

    p_il = inst_sub.add_parser("list", help="List detected & saved Minecraft instances")
    p_il.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ic = inst_sub.add_parser("create", help="Create a new MCM-managed instance")
    p_ic.add_argument("name", help="Display name for the new instance")
    p_ic.add_argument("--path", dest="inst_path", default=None, help="Custom folder path (default: ~/.mcm/instances/<slug>)")
    p_ic.add_argument("--mc", dest="mc_version", default=None, help="Target Minecraft version (e.g. 1.21.4)")
    p_ic.add_argument("--loader", dest="loader", default=None, help="Mod loader (fabric/neoforge/forge/quilt)")
    p_ic.add_argument("--channel", dest="channel", default="release", help="Release channel (release/beta/alpha/latest)")
    p_ic.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ir = inst_sub.add_parser("rename", help="Rename an instance profile (and optionally its folder)")
    p_ir.add_argument("target", help="Existing instance name or path")
    p_ir.add_argument("new_name", help="New display name")
    p_ir.add_argument("--rename-folder", action="store_true", help="Also rename the folder on disk (MCM/Saved only)")
    p_ir.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_icl = inst_sub.add_parser("clone", help="Clone an existing instance into a new MCM instance")
    p_icl.add_argument("target", help="Source instance name or path")
    p_icl.add_argument("new_name", help="Name for the cloned instance")
    p_icl.add_argument("--path", dest="inst_path", default=None, help="Custom destination folder")
    p_icl.add_argument("--include-saves", action="store_true", help="Copy saves/ worlds into the clone")
    p_icl.add_argument("--include-backups", action="store_true", help="Copy MCM_BACKUPS/ into the clone")
    p_icl.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_id = inst_sub.add_parser("delete", help="Remove an instance bookmark or delete its folder")
    p_id.add_argument("target", help="Instance name or path")
    p_id.add_argument("--delete-files", action="store_true", help="Permanently delete the folder from disk")
    p_id.add_argument("--yes", action="store_true", help="Confirm permanent deletion in non-interactive mode")
    p_id.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    p_ia = inst_sub.add_parser("add", help="Bookmark an existing Minecraft instance folder")
    p_ia.add_argument("inst_path", help="Path to existing .minecraft/instance directory")
    p_ia.add_argument("--name", dest="name", default=None, help="Profile display name")
    p_ia.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")
    return parser


def run_cli_command(args: argparse.Namespace) -> int:
    """Execute a direct CLI subcommand and return a POSIX exit code."""
    cmd = args.command
    if cmd == "instances":
        act = getattr(args, "instances_action", None) or "list"
        as_json = bool(getattr(args, "as_json", False))

        if act == "list":
            insts = discover_minecraft_instances()
            missing = list_missing_saved_instances()
            if as_json:
                print(json.dumps(insts, indent=2))
            elif not insts and not missing:
                print("No Minecraft instances detected.")
            else:
                if insts:
                    print_boxed_table(
                        ["Source", "Name", "MC / Loader", "Path"],
                        [[i["source"], i["name"], _format_instance_summary(Path(i["path"])), i["path"]] for i in insts],
                        Color.CYAN,
                    )
                if missing:
                    print(c("  Missing saved bookmarks (use `instances delete <name>` to clean up):", Color.YELLOW))
                    for m in missing:
                        print(f"    - {m['name']} ({m['path']})")
            return 0

        if act == "create":
            ok, msg, entry = create_instance(
                args.name,
                mc_version=args.mc_version,
                loader=args.loader,
                release_channel=args.channel,
                target_dir=Path(args.inst_path) if args.inst_path else None,
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "add":
            target = Path(args.inst_path).expanduser()
            ok, msg, entry = add_saved_instance(args.name or target.name, target, source="Saved")
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "rename":
            found = resolve_instance_target(args.target)
            if not found:
                msg = f"Instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg, entry = rename_instance(
                Path(found["path"]),
                args.new_name,
                rename_folder=bool(args.rename_folder),
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "clone":
            found = resolve_instance_target(args.target)
            if not found:
                msg = f"Source instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg, entry = clone_instance(
                Path(found["path"]),
                args.new_name,
                target_dir=Path(args.inst_path) if args.inst_path else None,
                include_saves=bool(args.include_saves),
                include_backups=bool(args.include_backups),
            )
            print(json.dumps({"ok": ok, "message": msg, "instance": entry}, indent=2) if as_json else msg)
            return 0 if ok else 1

        if act == "delete":
            found = resolve_instance_target(args.target)
            if not found:
                msg = f"Instance not found: {args.target}"
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            if args.delete_files and not args.yes:
                msg = "Refusing to permanently delete instance files without --yes."
                print(json.dumps({"ok": False, "message": msg}, indent=2) if as_json else msg, file=sys.stderr if not as_json else sys.stdout)
                return 1
            ok, msg = delete_instance(Path(found["path"]), delete_files=bool(args.delete_files))
            print(json.dumps({"ok": ok, "message": msg}, indent=2) if as_json else msg)
            return 0 if ok else 1

        return 1

    try:
        settings = resolve_startup_settings(
            minecraft_dir_override=Path(args.mc_dir) if getattr(args, "mc_dir", None) else None,
            mc_version_override=getattr(args, "mc_version", None),
            loader_override=getattr(args, "loader", None),
            noninteractive=True,
        )
    except ValueError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1

    if cmd == "doctor":
        rep = run_doctor(settings)
        if args.as_json:
            print(json.dumps(rep, indent=2))
        else:
            print(f"Checked {rep['total_checked']} item(s): {rep['errors']} error(s), {rep['warnings']} warning(s).")
            for iss in rep["issues"]:
                print(f"  [{iss['severity'].upper()}] {iss['category']}/{iss['item']}: {iss['message']}")
        return 1 if rep["errors"] else 0

    if cmd == "backup":
        if args.backup_action == "list":
            snaps = list_backup_snapshots(settings.backup_root)
            if args.as_json:
                print(json.dumps([{k: (str(v) if isinstance(v, Path) else v) for k, v in s.items() if k != "_mtime"} for s in snaps], indent=2))
            else:
                for s in snaps:
                    print(f"{s['name']}  ({len(s['entries'])} entries, {format_bytes(s['size_bytes'])})")
            return 0
        if args.backup_action == "prune":
            if args.keep < 0:
                print("--keep must be 0 or greater.", file=sys.stderr)
                return 1
            rem, freed = prune_backup_snapshots(settings.backup_root, keep_newest=args.keep)
            print(f"Pruned {rem} snapshot(s), freed {format_bytes(freed)}.")
            return 0
        if args.backup_action == "restore":
            snaps = list_backup_snapshots(settings.backup_root)
            match = next((s for s in snaps if s["name"] == args.snapshot), None)
            if not match:
                print(f"Snapshot not found: {args.snapshot}", file=sys.stderr)
                return 1
            ok, msg, warns = restore_backup_snapshot(match, settings.backup_root)
            print(msg)
            for w in warns:
                print(f"  [!] {w}")
            return 0 if ok else 1

    if cmd == "export":
        ok, msg, summary = export_mrpack(
            settings, Path(args.output), include_local_overrides=args.include_local
        )
        print(json.dumps(summary, indent=2) if (args.as_json and ok) else msg)
        return 0 if ok else 1

    if cmd == "import":
        ok, msg = import_mrpack(
            Path(args.input),
            settings,
            dry_run=args.dry_run,
            allow_mismatch=bool(getattr(args, "force", False)),
        )
        print(msg)
        return 0 if ok else 1

    cat_cfg = next(c for c in settings.content_types if c.key == args.category)
    cat_state = _new_category_state()

    if cmd == "search":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                results, _, _ = run_catalog_search(args.query, cat_cfg, page=0)
            print(json.dumps(results, indent=2))
        else:
            results, _, _ = run_catalog_search(args.query, cat_cfg, page=0)
            for idx, r in enumerate(results, start=1):
                print(f"[{idx}] [{r['platform']}] {r['name']} by {r['author']} ({r['url']})")
        return 0

    if cmd == "scan":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                items = scan_local_items(cat_cfg, compute_hashes=True, compute_cf_fingerprint=bool(CURSEFORGE_API_KEY))
                mr_ok, mr_w, mr_res = check_modrinth(items, cat_cfg)
                cf_ok, cf_w, cf_res = (
                    check_curseforge(items, cat_cfg, CURSEFORGE_API_KEY)
                    if CURSEFORGE_API_KEY
                    else (True, [], {})
                )
            payload = []
            for it in items:
                it["modrinth"] = mr_res.get(id(it))
                it["curseforge"] = cf_res.get(id(it))
                payload.append(
                    {
                        "name": it["name"],
                        "filename": it["filename"],
                        "version": it["installed_version"],
                        "disabled": bool(it.get("disabled")),
                        "status": get_item_bucket(it, {"mr_error": "; ".join(mr_w) if not mr_ok else None, "cf_error": "; ".join(cf_w) if not cf_ok else None}),
                        "modrinth": it["modrinth"],
                        "curseforge": it["curseforge"],
                    }
                )
            print(json.dumps(payload, indent=2))
        else:
            run_update_check(cat_cfg, cat_state)
        return 0

    if cmd == "update":
        if args.as_json:
            with contextlib.redirect_stdout(io.StringIO()):
                upd_summary = update_items_from_platform(
                    cat_cfg,
                    cat_state,
                    args.platform,
                    dry_run=args.dry_run,
                    auto_confirm=bool(args.update_all and not args.dry_run),
                    cfg_data=settings.config_data,
                )
            print(json.dumps(upd_summary, indent=2))
        else:
            upd_summary = update_items_from_platform(
                cat_cfg,
                cat_state,
                args.platform,
                dry_run=args.dry_run,
                auto_confirm=bool(args.update_all and not args.dry_run),
                cfg_data=settings.config_data,
            )
        return 1 if upd_summary["status"] in ("failed", "partial_failure") else 0

    return 1


def settings_menu(settings: AppSettings, states: dict[str, dict[str, Any]]) -> None:
    """Interactive settings menu to switch MC version, loader, channel, or launch prompt."""
    while True:
        loader_disp = settings.modrinth_loader or "Packs Only (skipped)"
        prompt_flag = settings.config_data.get("prompt_on_launch", True) is not False
        print("\n" + c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print_breadcrumb("Main", "Settings")
        print(c(f"  SETTINGS  ({settings.minecraft_dir / MCM_CONFIG_FILENAME})", Color.CYAN, Color.BOLD))
        print(c(rule(heavy=True), Color.CYAN, Color.BOLD))
        print(f"  {c('[1]', Color.GREEN, Color.BOLD)} Minecraft Version    : {c(settings.mc_version, Color.BOLD)}")
        print(f"  {c('[2]', Color.YELLOW, Color.BOLD)} Mod Loader           : {c(loader_disp, Color.BOLD)}")
        print(f"  {c('[3]', Color.MAGENTA, Color.BOLD)} Release Channel      : {c(settings.release_channel, Color.BOLD)}")
        print(
            f"  {c('[4]', Color.BLUE, Color.BOLD)} Ask on Each Launch   : "
            f"{c('ON' if prompt_flag else 'OFF', Color.GREEN if prompt_flag else Color.GRAY, Color.BOLD)}"
        )
        print(f"  {c('[5]', Color.RED, Color.BOLD)} Reset Saved Defaults (keeps pins & ignores)")
        print(f"  {c('[b]', Color.GRAY, Color.BOLD)} Back\n")

        try:
            pick = input(c("  Select (1-5, b): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return

        if not pick or pick in ("b", "back"):
            print()
            return
        if pick == "1":
            new_ver = prompt_for_mc_version(settings.mc_version)
            apply_settings_change(settings, states, mc_version=new_ver)
            print(c(f"  Updated Minecraft version to {settings.mc_version}.\n", Color.GREEN))
        elif pick == "2":
            new_ldr, new_cf = prompt_for_loader(allow_skip=True)
            apply_settings_change(
                settings, states, modrinth_loader=new_ldr, curseforge_loader_id=new_cf, update_loader=True
            )
            print(c(f"  Updated mod loader to {settings.modrinth_loader or 'Packs Only'}.\n", Color.GREEN))
        elif pick == "3":
            new_ch = prompt_for_release_channel(settings.release_channel)
            apply_settings_change(settings, states, release_channel=new_ch)
            print(c(f"  Updated release channel to {settings.release_channel}.\n", Color.GREEN))
        elif pick == "4":
            apply_settings_change(settings, prompt_on_launch=not prompt_flag)
            state_txt = "ON" if not prompt_flag else "OFF"
            print(c(f"  Launch quick-switcher is now {state_txt}.\n", Color.GREEN))
        elif pick == "5":
            try:
                go = input(
                    c("  Reset saved version/loader/channel defaults? (y/n): ", Color.BOLD)
                ).strip().lower()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if go in ("y", "yes"):
                settings.config_data["mc_version"] = None
                settings.config_data["modrinth_loader"] = None
                settings.config_data["curseforge_loader_id"] = None
                settings.config_data["release_channel"] = "release"
                settings.config_data["datapacks_dir"] = None
                settings.config_data["prompt_on_launch"] = True
                try:
                    save_instance_config(settings.minecraft_dir, settings.config_data)
                    print(c("  Saved defaults reset. Next launch will ask for fresh setup.\n", Color.YELLOW))
                except OSError as err:
                    print(c(f"  [!] Failed to save {MCM_CONFIG_FILENAME}: {err}\n", Color.RED))
        else:
            print(c("  Invalid choice. Enter 1-5 or b.\n", Color.YELLOW))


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
        print_breadcrumb("Main", cfg.label)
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
        print(
            f"  {c('[t]', Color.YELLOW, Color.BOLD)} Enable / Disable   "
            f"{c('[p]', Color.MAGENTA, Color.BOLD)} Pin / Ignore   "
            f"{c('[r]', Color.CYAN, Color.BOLD)} Refresh"
        )
        if cfg.key == "datapacks":
            print(
                f"  {c('[w]', Color.CYAN, Color.BOLD)} Switch World / Data Pack Folder"
            )
        print(f"  {c('[b]', Color.GRAY, Color.BOLD)} Back to Main Menu   {c('[q]', Color.RED, Color.BOLD)} Quit")
        print()

        try:
            valid = "1-6, t, p, r, w, b, q" if cfg.key == "datapacks" else "1-6, t, p, r, b, q"
            choice = input(c(f"  Select an option ({valid}): ", Color.BOLD)).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            return cfg

        if choice in ("1", "r"):
            run_update_check(cfg, cat_state)
        elif choice == "2":
            update_items_from_platform(cfg, cat_state, "modrinth", cfg_data=settings.config_data)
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
            update_items_from_platform(cfg, cat_state, "curseforge", cfg_data=settings.config_data)
        elif choice == "4":
            search_installed_items(cfg, cat_state, settings=settings)
        elif choice == "5":
            search_and_install_category(cfg, cat_state, cfg_data=settings.config_data)
        elif choice == "6":
            delete_installed_items(cfg, cat_state)
        elif choice == "t":
            toggle_installed_items_menu(cfg, cat_state, settings)
        elif choice == "p":
            pin_or_ignore_menu(cfg, cat_state, settings)
        elif choice == "w" and cfg.key == "datapacks":
            new_cfg, changed = choose_datapack_target(settings, cfg)
            if changed:
                cfg = new_cfg
                settings.config_data["datapacks_dir"] = str(cfg.directory)
                try:
                    save_instance_config(settings.minecraft_dir, settings.config_data)
                except OSError:
                    pass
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
        elif choice in ("7", "b", "back"):
            print()
            return cfg
        elif choice in ("q", "quit"):
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            sys.exit(0)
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
        mods_cfg = next(c for c in settings.content_types if c.key == "mods")
        mods_st = states["mods"]
        mod_count = len(mods_st["items"]) if mods_st["loaded"] else count_local_files(mods_cfg)
        upd_count = sum(
            1
            for st in states.values()
            if st["loaded"]
            for m in st["items"]
            if has_platform_update(m["modrinth"]) or has_platform_update(m["curseforge"])
        )
        print_main_banner(settings, mod_count=mod_count, update_count=upd_count)
        print(c(f"  Root: {settings.minecraft_dir}   Backups: {settings.backup_root.name}{os.sep}", Color.GRAY))
        print()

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

        print()
        print(
            f"  {c('[b]', Color.YELLOW, Color.BOLD)} Backups & Restore   "
            f"{c('[d]', Color.CYAN, Color.BOLD)} Doctor   "
            f"{c('[i]', Color.BLUE, Color.BOLD)} Instances   "
            f"{c('[m]', Color.MAGENTA, Color.BOLD)} Modpack (.mrpack)"
        )
        print(
            f"  {c('[s]', Color.GREEN, Color.BOLD)} Settings   "
            f"{c('[q]', Color.RED, Color.BOLD)} Quit"
        )
        print()

        try:
            choice = input(c("  Select (1-4, b, d, i, m, s, q): ", Color.BOLD)).strip().lower()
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
                settings.config_data["modrinth_loader"] = loader
                settings.config_data["curseforge_loader_id"] = cf_id
                try:
                    save_instance_config(settings.minecraft_dir, settings.config_data)
                except OSError:
                    pass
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
        elif choice == "b":
            backups_and_restore_menu(settings, states)
        elif choice == "d":
            doctor_menu(settings, states)
        elif choice == "i":
            prev_dir = settings.minecraft_dir
            new_settings = switch_instance_menu(settings)
            if new_settings is not None:
                settings = new_settings
                if not same_path(prev_dir, settings.minecraft_dir):
                    states = {cfg.key: _new_category_state() for cfg in settings.content_types}
                print(
                    c(
                        f"\n  Active instance: {settings.instance_name or settings.minecraft_dir.name} "
                        f"({settings.minecraft_dir})\n",
                        Color.GREEN,
                        Color.BOLD,
                    )
                )
        elif choice == "m":
            modpack_menu(settings, states)
        elif choice == "s":
            settings_menu(settings, states)
        elif choice in ("q", "quit"):
            print(c("\nGoodbye! Happy gaming.\n", Color.CYAN, Color.BOLD))
            return
        else:
            print(c("\n  Invalid choice. Please enter 1-4, b, d, i, m, s, or q.", Color.YELLOW))


# ==============================================================================
# ENTRY POINT
# ==============================================================================
def main(argv: list[str] | None = None) -> None:
    init_terminal()
    cli_args = list(sys.argv[1:] if argv is None else argv)
    if cli_args:
        parser = build_cli_parser()
        parsed = parser.parse_args(cli_args)
        if parsed.command:
            sys.exit(run_cli_command(parsed))
    settings = resolve_startup_settings()
    if not settings._was_prompted:
        settings = confirm_or_customize_launch(settings)
    run_main_menu(settings)


if __name__ == "__main__":
    main()
