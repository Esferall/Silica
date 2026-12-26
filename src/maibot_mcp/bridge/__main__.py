"""Allow running `python -m maibot_mcp.bridge` directly."""

from .runner import cli_main

raise SystemExit(cli_main())
