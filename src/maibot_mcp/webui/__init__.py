"""Silica local console. Defer the online service graph until explicitly requested."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name == "create_webui_app":
        from .app import create_webui_app

        return create_webui_app
    raise AttributeError(name)


__all__ = ["create_webui_app"]
