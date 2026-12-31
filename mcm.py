#!/usr/bin/env python3
"""
Minecraft Content Manager (MCM) — Modrinth + CurseForge CLI
===========================================================
Zero-dependency Python 3.10+ command-line manager for Minecraft mods,
resource packs, data packs, and shader packs.

All implementation modules live inside `mcm_core/` (standard library only).
Run this file directly:
    python mcm.py
Or pass direct CLI commands (e.g. `python mcm.py scan`, `python mcm.py migrate 1.21.8`).
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from typing import Any

# Ensure sibling `mcm_core/` is importable even when invoked from another cwd.
_REPO_DIR = str(Path(__file__).resolve().parent)
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

import mcm_core  # noqa: E402
from mcm_core import app as _app  # noqa: E402

_SYMBOL_OWNER: dict[str, types.ModuleType] = {}


def _build_facade_registry() -> dict[str, types.ModuleType]:
    """Map every symbol defined in `mcm_core.*` to its single owning module."""
    owners: dict[str, types.ModuleType] = {}
    for mod_name in mcm_core.SUBMODULES:
        mod = importlib.import_module(f"mcm_core.{mod_name}")
        for sym, val in list(mod.__dict__.items()):
            if sym.startswith("__") and sym.endswith("__"):
                continue
            if isinstance(val, types.ModuleType):
                continue
            if hasattr(val, "__module__") and getattr(val, "__module__", None) != mod.__name__:
                continue
            # Also skip typing/dataclass imports re-exported into modules.
            if sym in ("Any", "Path", "dataclass", "field", "replace", "datetime", "timezone", "ThreadPoolExecutor", "as_completed", "array"):
                continue
            owners.setdefault(sym, mod)
    return owners


class _McmFacadeModule(types.ModuleType):
    """Forward reads/writes on `mcm.<symbol>` to the owning `mcm_core` submodule."""

    def __getattribute__(self, name: str) -> Any:
        owners = object.__getattribute__(self, "__dict__").get("_SYMBOL_OWNER")
        if owners and name in owners:
            return getattr(owners[name], name)
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        owners = object.__getattribute__(self, "__dict__").get("_SYMBOL_OWNER")
        if owners and name in owners:
            setattr(owners[name], name, value)
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        owners = object.__getattribute__(self, "__dict__").get("_SYMBOL_OWNER")
        if owners and name in owners and hasattr(owners[name], name):
            delattr(owners[name], name)
        object.__delattr__(self, name)


_SYMBOL_OWNER = _build_facade_registry()
for _sym, _owner in _SYMBOL_OWNER.items():
    globals()[_sym] = getattr(_owner, _sym)

if __name__ != "__main__":
    _self_mod = sys.modules[__name__]
    _self_mod.__class__ = _McmFacadeModule

main = _app.main

if __name__ == "__main__":
    main()
