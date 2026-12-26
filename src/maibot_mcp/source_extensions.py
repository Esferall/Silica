"""Trusted extensions installed alongside a source checkout, never in bot data."""

from __future__ import annotations

from functools import cache
from importlib import import_module
from pathlib import Path
import re
from types import ModuleType
from typing import Iterator

PACKAGE = Path(__file__).resolve().parent


def installed_path(section: str) -> Path | None:
    checkout = PACKAGE.parent.parent
    base = checkout / ".silica-local" / "installed"
    marker = base / "enable.txt"
    directory = base / section
    if (
        PACKAGE.parent.name == "src"
        and (checkout / "pyproject.toml").is_file()
        and marker.is_file() and marker.resolve() == marker
        and marker.read_text("utf-8").strip() == "enabled"
        and directory.is_dir() and directory.resolve() == directory
    ):
        return directory
    return None


def source_entries() -> Iterator[tuple[str, Path]]:
    """Resolve names from these two trusted trees only. Never use the instance root."""
    seen: set[str] = set()
    for directory in (PACKAGE / "plugins", installed_path("plugins")):
        if not directory or not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            entry = path / "__init__.py" if path.is_dir() else path
            if not entry.is_file() or entry.suffix != ".py" or entry.resolve() != entry:
                continue
            name = path.name if path.is_dir() else path.stem
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
                continue
            if name in seen:
                raise ValueError(f"Duplicate plugin source: {name}")
            seen.add(name)
            yield name, entry


@cache
def setting_hooks() -> dict[str, ModuleType]:
    """Load optional settings adapters before the rest of the plugin imports the host."""
    hooks: dict[str, ModuleType] = {}
    for name, entry in source_entries():
        if entry.name == "__init__.py":
            continue
        folder = name + "_support"
        path = entry.parent / folder / "settings.py"
        if not path.is_file() or path.resolve() != path:
            continue
        hook = import_module(f"maibot_mcp.plugins.{folder}.settings")
        if not hook.__file__ or Path(hook.__file__).resolve() != path:
            raise ImportError(f"Settings path mismatch: {name}")
        key = hook.KEY
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key) or key in hooks:
            raise ValueError(f"Invalid or duplicate settings field: {key}")
        hooks[key] = hook
    return hooks
