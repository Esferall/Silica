"""Local, trusted native extensions. Never import code discovered under instance data."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .native import PluginHost
    from .contracts import NativePlugin


@dataclass(frozen=True)
class BridgeHints:
    """Private-channel instructions and tools whose receipt can settle a batch."""

    proactive: str = ""
    settle: str = ""
    voice: str = ""
    tools: str = ""
    settlement_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) for name in self.settlement_tools):
            raise ValueError("Invalid tool name in extension")

    @classmethod
    def combine(cls, parts: list[BridgeHints]) -> BridgeHints:
        return cls(
            proactive="".join(p.proactive for p in parts),
            settle="".join(p.settle for p in parts),
            voice="".join(p.voice for p in parts),
            tools="".join(p.tools for p in parts),
            settlement_tools=tuple(t for p in parts for t in p.settlement_tools),
        )


@dataclass(frozen=True)
class SessionMode:
    """A plugin's session-scoped state and optional host behaviour."""

    state_key: str
    domain: str
    active: Callable[[str], bool]
    priority: int = 0
    suppress_idle: bool = False
    defer_rotation: Callable[[str], bool] | None = None
    rotated: Callable[[str, str], None] | None = None
    voice_exempt: bool = False
    captioned_sender: str = ""
    mode_label: str = ""
    hints: BridgeHints = BridgeHints()


def local_factories(root: Path) -> list[Callable[[PluginHost], NativePlugin]]:
    """Opt-in at the source checkout only, never via --root, plugin data or config API."""
    checkout = Path(__file__).resolve().parents[3]
    if root.resolve() != checkout or not (checkout / "pyproject.toml").is_file():
        return []
    base = checkout / ".silica-local" / "native_plugins"
    manifest = base / "enabled.txt"
    if not manifest.is_file():
        return []
    if manifest.resolve() != manifest:
        raise ValueError("Local extensions must reside in the source checkout")
    factories = []
    names: set[str] = set()
    for line in manifest.read_text("utf-8").splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in names:
            raise ValueError(f"Invalid or duplicate extension name: {name}")
        names.add(name)
        entry = base / name / "__init__.py"
        if not entry.is_file() or entry.resolve() != entry:
            raise ValueError(f"Invalid extension path: {name}")
        key = "_silica_local_" + name
        module = sys.modules.get(key)
        if module is None:
            spec = spec_from_file_location(key, entry)
            if spec is None or spec.loader is None:
                raise ImportError(name)
            module = module_from_spec(spec)
            sys.modules[key] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(key, None)
                raise
        elif module.__file__ != str(entry):
            raise ImportError(f"Extension module collision: {name}")
        factories.append(module.create_plugin)
    return factories
