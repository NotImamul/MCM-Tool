"""MCM core module: ui."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

from . import config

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

    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    no_color = os.environ.get("NO_COLOR") is not None
    is_dumb = os.environ.get("TERM", "").lower() == "dumb"
    ansi_ok = enable_windows_ansi()
    config._USE_COLOR = is_tty and not no_color and not is_dumb and ansi_ok

    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "═─┌┐└┘├┤┬┴┼│●✓✗✖▲◆⊘█░•→↔⇄".encode(enc)
        config._USE_UNICODE = True
    except (LookupError, UnicodeEncodeError):
        config._USE_UNICODE = False


def g(unicode_text: str, ascii_fallback: str) -> str:
    """Return Unicode glyph when stdout encoding supports it, else ASCII fallback."""
    if not config._USE_UNICODE:
        return ascii_fallback
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        unicode_text.encode(enc)
        return unicode_text
    except (LookupError, UnicodeEncodeError):
        return ascii_fallback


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
    if not config._USE_COLOR or not styles:
        return s
    return "".join(styles) + s + config.Color.RESET


def format_release_badge(release_type: str) -> str:
    """Return a color-coded [RELEASE] / [BETA] / [ALPHA] badge."""
    rt = (release_type or "release").lower()
    if rt == "release":
        return c("[RELEASE]", config.Color.GREEN, config.Color.BOLD)
    if rt == "beta":
        return c("[BETA]", config.Color.YELLOW, config.Color.BOLD)
    if rt == "alpha":
        return c("[ALPHA]", config.Color.MAGENTA, config.Color.BOLD)
    return c(f"[{rt.upper()}]", config.Color.GRAY)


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
    base = config._WINDOWS_BAD_CHARS_RE.sub("_", base).strip(" .")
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
    return config.CHANNEL_ALLOWED_TYPES.get((channel or "release").lower(), ("release",))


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
        line += f"  {c(f'{sep} {subtitle}', config.Color.DIM)}"
    print(c(line, color, config.Color.BOLD))
    print(c(bar, color))


def _visible_len(text: str) -> int:
    """Return display length ignoring ANSI escape sequences."""
    return len(config._ANSI_ESCAPE_RE.sub("", text))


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
    print(c(f"  {trail}", config.Color.DIM))


def print_main_banner(settings: config.AppSettings, mod_count: int = 0, update_count: int = 0) -> None:
    """Print a compact, narrow-terminal-safe ASCII banner and live status strip."""
    width = term_width()
    sep = g("•", "|")
    loader_disp = (
        settings.modrinth_loader.capitalize() if settings.modrinth_loader else "Packs Only"
    )
    cf_disp = "ON" if config.CURSEFORGE_API_KEY else "OFF"
    if width >= 56:
        art = [
            "  __  __  ____ __  __ ",
            " |  \\/  |/ ___|  \\/  |",
            " | |\\/| | |   | |\\/| |",
            " | |  | | |___| |  | |",
            " |_|  |_|\\____|_|  |_|  Minecraft Content Manager",
        ]
        print("\n" + c(rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        for line in art:
            print(c(_clip_visible(line, width), config.Color.CYAN, config.Color.BOLD))
    else:
        print("\n" + c(rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
        print(c("  MCM - Minecraft Content Manager", config.Color.CYAN, config.Color.BOLD))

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
    print(c(f"  {_clip_visible(strip, max(20, width - 2))}", config.Color.GRAY))
    print(c(rule(heavy=True), config.Color.CYAN, config.Color.BOLD))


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
            if config._USE_UNICODE
            else ("|", "/", "-", "\\")
        )
        idx = 0
        while not self._stop.is_set():
            frame = frames[idx % len(frames)]
            idx += 1
            text = c(f"\r  {frame} {self.message}", config.Color.CYAN)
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
            print(c(self.message, config.Color.CYAN))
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
    border_color: str = config.Color.GRAY,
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
    hdr_cells = [f" {c(_pad_visible(_clip_visible(h, col_widths[i]), col_widths[i]), config.Color.BOLD)} " for i, h in enumerate(headers)]
    print(c(vl, border_color) + c(vl, border_color).join(hdr_cells) + c(vl, border_color))
    print(c(mid, border_color))
    for r in rows:
        cells = []
        for i in range(num_cols):
            val = r[i] if i < len(r) else ""
            if _visible_len(val) > col_widths[i]:
                plain = config._ANSI_ESCAPE_RE.sub("", val)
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
