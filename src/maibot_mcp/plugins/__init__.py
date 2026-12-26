"""Namespace for plugins in the distribution and the trusted local installation."""

from maibot_mcp.source_extensions import installed_path

if (directory := installed_path("plugins")) is not None:
    __path__.append(str(directory))
