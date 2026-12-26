"""Command-line interface: parsing, command dispatch, and exit codes."""

import sys
from collections.abc import Sequence

from ..errors import KitupError, PrivilegeError, UsageError
from ..output import Output
from ..presets import parse_with_presets
from .apply import list_modules, run_project
from .init import init_project
from .options import apply_defaults, build_parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command-line interface and return an exit code."""
    output = Output()
    arguments = list(sys.argv[1:] if argv is None else argv)

    try:
        args, preset_paths = parse_with_presets(build_parser(), arguments, on_warning=output.warning)
        apply_defaults(args)
        output = Output(no_color=args.no_color, verbose=args.verbose, dry_run=getattr(args, "dry_run", False))
        if args.command == "init":
            return init_project(args, output)
        if args.command == "list-modules":
            return list_modules(args, output)
        return run_project(args, preset_paths, output)
    except KitupError as exc:
        output.error(str(exc))
        return 2 if isinstance(exc, (UsageError, PrivilegeError)) else 1
    except KeyboardInterrupt:
        output.error("Interrupted.", prefix=False)
        return 130
