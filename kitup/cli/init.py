"""Project scaffold generation for the ``init`` command."""

import textwrap
from pathlib import Path

from .._utils.paths import expand_path
from ..args import Args
from ..errors import ProjectError
from ..output import Output
from ..project import BUNDLES_DIR, PRESETS_DIR, VARS_DIR
from ..registry import MAIN_FILE


def init_project(args: Args, output: Output) -> int:
    """Scaffold a new kitup project and return the exit code."""
    root = expand_path(args.project_dir or ".", error=ProjectError, resolve=True)
    files = _init_files(root)
    existing = [path for path in files if path.exists()]
    if existing and not args.force:
        names = ", ".join(str(path.relative_to(root)) for path in existing)
        raise ProjectError(f"refusing to overwrite existing files in {root}: {names} (use --force)")

    for path, content in files.items():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ProjectError(f"cannot create {path}: {exc}") from exc

    output.write(f"Initialized kitup project in {root}")
    output.write(output.dim("Next steps:"))
    output.write("  kitup check")
    output.write("  kitup apply -n")
    return 0


def _init_files(root: Path) -> dict[Path, str]:
    bundle = root / BUNDLES_DIR / "example"
    return {
        bundle / MAIN_FILE: textwrap.dedent(
            """
            from kitup import bundle

            bundle("Example bundle")
            """
        ).lstrip(),
        bundle / "tasks.py": textwrap.dedent(
            """
            from kitup import ctx, task


            @task
            def hello():
                \"\"\"Say hello from the example bundle.\"\"\"
                ctx.note("Hello from the example bundle")
            """
        ).lstrip(),
        root / VARS_DIR / "base.py": textwrap.dedent(
            """
            PACKAGES = ["git"]
            """
        ).lstrip(),
        root / VARS_DIR / "example.py": textwrap.dedent(
            """
            # Machine-specific values for the example vars.
            EXAMPLE_VALUE = "change me"
            """
        ).lstrip(),
        root / PRESETS_DIR / "laptop": textwrap.dedent(
            """
            # Example preset. Run it with: kitup apply --preset laptop
            # Each line is split like a shell command line; options only.
            # --include-bundles example
            # -t example
            """
        ).lstrip(),
    }
