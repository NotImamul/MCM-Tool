"""MCM core module: app."""

from __future__ import annotations

import sys

from . import cli
from . import instances
from . import ui

def main(argv: list[str] | None = None) -> None:
    ui.init_terminal()
    cli_args = list(sys.argv[1:] if argv is None else argv)
    if cli_args:
        parser = cli.build_cli_parser()
        parsed = parser.parse_args(cli_args)
        if parsed.command:
            sys.exit(cli.run_cli_command(parsed))
    settings = instances.resolve_startup_settings()
    if not settings._was_prompted:
        settings = instances.confirm_or_customize_launch(settings)
    cli.run_main_menu(settings)
