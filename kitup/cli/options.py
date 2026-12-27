"""Option declarations and parser construction for the command-line interface."""

from typing import Any, Final

from ..args import Args, Command, Option, Parser
from ..version import PACKAGE_NAME, __version__

_NO_DEFAULT: Final = object()
_VERSION: Final = f"{PACKAGE_NAME} {__version__}"


_PROJECT_OPTION: Final = Option(
    flags=("project_dir",),
    dest="project_dir",
    default=None,
    metavar="PROJECT_DIR",
    help="project directory (default: current directory)",
    positional=True,
)
_PRESET_OPTION: Final = Option(
    flags=("-p", "--preset"),
    dest="preset",
    default=_NO_DEFAULT,
    kind="append",
    metavar="PRESET",
    help="read options from a preset file (relative to presets/, repeatable)",
)
_BUNDLE_PATH_OPTION: Final = Option(
    flags=("--bundle-path",),
    dest="bundle_path",
    default=(),
    kind="append",
    metavar="DIR",
    help="load bundles from an extra directory (repeatable)",
)
_FILES_PATH_OPTION: Final = Option(
    flags=("--files-path",),
    dest="files_path",
    default=(),
    kind="append",
    metavar="DIR",
    help="load overlay files from an extra directory (repeatable)",
)
_MODULES_PATH_OPTION: Final = Option(
    flags=("--modules-path",),
    dest="modules_path",
    default=(),
    kind="append",
    metavar="DIR",
    help="load custom modules from an extra directory (repeatable)",
)
_VAR_FILE_OPTION: Final = Option(
    flags=("--var-file",),
    dest="var_file",
    default=(),
    kind="append",
    metavar="PATH",
    help="load an extra var file (repeatable)",
)
_SELECTION_OPTIONS: Final = (
    Option(
        flags=("-b", "--include-bundles"),
        dest="include_bundles",
        default=(),
        kind="append",
        metavar="LIST",
        help="only include these bundles and their dependencies",
    ),
    Option(
        flags=("-B", "--exclude-bundles"),
        dest="exclude_bundles",
        default=(),
        kind="append",
        metavar="LIST",
        help="exclude these bundles",
    ),
    Option(
        flags=("-i", "--include-vars"),
        dest="include_vars",
        default=(),
        kind="append",
        metavar="LIST",
        help="only include these vars",
    ),
    Option(
        flags=("-E", "--exclude-vars"),
        dest="exclude_vars",
        default=(),
        kind="append",
        metavar="LIST",
        help="exclude these vars",
    ),
)
_RUN_OPTIONS: Final = (
    Option(
        flags=("-n", "--dry-run"),
        dest="dry_run",
        default=False,
        kind="flag",
        help="report without mutating",
    ),
    Option(
        flags=("-d", "--diff"),
        dest="diff",
        default=False,
        kind="flag",
        help="show unified diffs",
    ),
    Option(
        flags=("-s", "--sudo"),
        dest="sudo",
        default=False,
        kind="flag",
        help="validate sudo credentials up front",
    ),
    Option(
        flags=("-t", "--tags"),
        dest="tags",
        default=(),
        kind="append",
        metavar="TAGS",
        help="only matching tags",
    ),
    Option(
        flags=("-x", "--skip-tags"),
        dest="skip_tags",
        default=(),
        kind="append",
        metavar="TAGS",
        help="skip matching tags",
    ),
)
_VERSION_OPTION: Final = Option(
    flags=("-V", "--version"),
    dest="version",
    default=_NO_DEFAULT,
    kind="version",
    version=_VERSION,
)
_COMMON_OPTIONS: Final = (
    Option(
        flags=("-v", "--verbose"),
        dest="verbose",
        default=False,
        kind="flag",
        help="verbose output",
    ),
    Option(
        flags=("-c", "--no-color"),
        dest="no_color",
        default=False,
        kind="flag",
        help="disable colors",
    ),
    Option(
        flags=("--no-pycache",),
        dest="no_pycache",
        default=False,
        kind="flag",
        help="do not write any bytecode cache for project code",
    ),
    _VERSION_OPTION,
)
_FORCE_OPTION: Final = Option(
    flags=("--force",),
    dest="force",
    default=False,
    kind="flag",
    help="overwrite existing project files",
)

_APPLY_OPTIONS: Final = (
    _PROJECT_OPTION,
    _PRESET_OPTION,
    _BUNDLE_PATH_OPTION,
    _FILES_PATH_OPTION,
    _MODULES_PATH_OPTION,
    _VAR_FILE_OPTION,
    *_SELECTION_OPTIONS,
    *_RUN_OPTIONS,
    *_COMMON_OPTIONS,
)
_LIST_OPTIONS: Final = (
    _PROJECT_OPTION,
    _PRESET_OPTION,
    _BUNDLE_PATH_OPTION,
    _FILES_PATH_OPTION,
    _MODULES_PATH_OPTION,
    _VAR_FILE_OPTION,
    *_SELECTION_OPTIONS,
    *_COMMON_OPTIONS,
)
_CHECK_OPTIONS: Final = _LIST_OPTIONS
_INIT_OPTIONS: Final = (_PROJECT_OPTION, _FORCE_OPTION, *_COMMON_OPTIONS)
_LIST_MODULES_OPTIONS: Final = (_PROJECT_OPTION, _MODULES_PATH_OPTION, *_COMMON_OPTIONS)


def _examples(*lines: str) -> str:
    return "examples:\n" + "\n".join(f"  {line}" for line in lines)


_COMMANDS: Final = (
    Command(
        name="apply",
        help="apply a project",
        options=_APPLY_OPTIONS,
        epilog=_examples("kitup apply . --preset laptop", "kitup apply -b base,workstation -n"),
    ),
    Command(
        name="list",
        help="list bundles and tasks",
        options=_LIST_OPTIONS,
        epilog=_examples("kitup list", "kitup list my-machine -v"),
    ),
    Command(
        name="list-modules",
        help="list built-in and custom task modules",
        options=_LIST_MODULES_OPTIONS,
        epilog=_examples("kitup list-modules", "kitup list-modules my-machine -v"),
    ),
    Command(
        name="check",
        help="discover, resolve, and parse without running",
        options=_CHECK_OPTIONS,
        epilog=_examples("kitup check", "kitup check . --preset laptop"),
    ),
    Command(
        name="init",
        help="scaffold a new project",
        options=_INIT_OPTIONS,
        epilog=_examples("kitup init", "kitup init my-machine --force"),
    ),
)

_COMMAND_DEFAULTS: Final[dict[str, dict[str, Any]]] = {
    command.name: {option.dest: option.default for option in command.options if option.default is not _NO_DEFAULT}
    for command in _COMMANDS
}


def build_parser() -> Parser:
    """Build the command-line argument parser.

    Defaults are suppressed so preset merging can distinguish an option
    that was supplied from one that was absent. ``apply_defaults`` fills the
    final values from the parsed command's option table.
    """
    return Parser(
        prog=PACKAGE_NAME,
        description="The simple python-driven system configuration tool.",
        commands=_COMMANDS,
        top_options=(_VERSION_OPTION,),
    )


def apply_defaults(args: Args) -> None:
    """Fill in the defaults of the parsed command's options that were not supplied.

    Only the parsed command's own options receive defaults, so a command's
    namespace never carries attributes for options it does not accept.
    """
    command = getattr(args, "command", None)
    if not isinstance(command, str):
        return
    for key, value in _COMMAND_DEFAULTS.get(command, {}).items():
        if not hasattr(args, key):
            setattr(args, key, value)
