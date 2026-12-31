"""MCM — Minecraft Content Manager (zero-dependency modular core package)."""

from __future__ import annotations

__version__ = "2.0.0"

SUBMODULES: tuple[str, ...] = (
    "config",
    "ui",
    "http_api",
    "backups",
    "instances",
    "scanner",
    "platforms",
    "local_ops",
    "deps",
    "installer",
    "updater",
    "doctor",
    "modpacks",
    "logs",
    "migrate",
    "lockfile",
    "diff",
    "server_export",
    "cli",
    "app",
)

__all__ = ["__version__", "SUBMODULES"]
