"""Orchestration for the apply, list, check, and list-modules commands."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .._utils.validation import split_tags
from ..args import Args
from ..commands import CommandRunner
from ..context import TaskContext
from ..errors import ProjectError
from ..host_facts import collect_facts
from ..modules import discover_builtin_modules
from ..output import Output
from ..privileges import PrivilegeManager
from ..project import BUNDLES_DIR, Project
from ..registry import Bundle
from ..resolver import BundlePlan, filter_plan, resolve
from ..runner import Runner
from ..session import Session
from ..variables import Vars, filter_var_paths, load_bundle_vars, load_vars
from .render import (
    print_environment,
    print_module_group,
    print_plan,
    project_label,
    warn_empty_bundles,
    write_paths,
)


def list_modules(args: Args, output: Output) -> int:
    """Run the ``list-modules`` command and return the exit code."""
    with Session(no_pycache=args.no_pycache) as session:
        project = session.load_project_modules(args.project_dir, modules_paths=args.modules_path)
        output.banner()
        output.write()
        output.write(f"project: {project_label(project, verbose=args.verbose)}")
        write_paths(output, "modules path", project.module_roots, verbose=args.verbose)
        print_module_group(
            "built-in modules", discover_builtin_modules(), output, verbose=args.verbose, show_path=False
        )
        print_module_group(
            "custom modules", session.discover_custom_modules(), output, verbose=args.verbose, show_path=True
        )
    return 0


def run_project(args: Args, preset_paths: Sequence[Path], output: Output) -> int:
    """Load the project and run the apply, list, or check command."""
    with Session(no_pycache=args.no_pycache) as session:
        project = session.load_project(
            args.project_dir,
            preset_paths=preset_paths,
            bundle_paths=args.bundle_path,
            files_paths=args.files_path,
            modules_paths=args.modules_path,
            extra_var_paths=args.var_file,
        )
        if not project.bundles and args.command in {"apply", "check"}:
            raise ProjectError(_missing_bundles_message(project))

        if args.command == "check":
            session.discover_custom_modules()

        registry = {bundle.id: bundle for bundle in project.bundles}
        plan = resolve(project.bundles, registry=registry)
        plan = filter_plan(
            plan,
            include=_value_filter(args.include_bundles),
            exclude=_value_filter(args.exclude_bundles),
            registry=registry,
        )
        var_paths = filter_var_paths(
            project.var_paths,
            include=_value_filter(args.include_vars),
            exclude=_value_filter(args.exclude_vars),
        )

        if args.command in {"list", "check"}:
            output.banner()
            if args.command == "check":
                values = load_vars(var_paths)
                load_bundle_vars(values, plan.bundles)
            print_environment(project, var_paths, output, verbose=args.verbose)
            print_plan(plan, output, verbose=args.verbose)
            if args.command == "check":
                warn_empty_bundles(plan, output)
            return 0

        facts = collect_facts()
        output.banner(facts)
        values = load_vars(var_paths)
        bundle_values = load_bundle_vars(values, plan.bundles)

        if args.verbose:
            print_environment(project, var_paths, output, verbose=args.verbose)
        return _apply(args, project, plan, values, facts, output, bundle_vars=bundle_values)


def _apply(
    args: Args,
    project: Project,
    plan: BundlePlan,
    values: Vars,
    facts: Mapping[str, Any],
    output: Output,
    *,
    bundle_vars: Mapping[Bundle, Vars],
) -> int:
    sudo = PrivilegeManager()
    if args.sudo:
        sudo.validate()

    command = CommandRunner(sudo, output=output)
    context = TaskContext(
        dry_run=args.dry_run,
        diff=args.diff,
        verbose=args.verbose,
        root=project.root,
        project=project,
        vars=values,
        facts=facts,
        sudo=sudo,
        command=command,
        bundle_vars=bundle_vars,
        output=output,
    )
    try:
        runner = Runner(
            plan,
            context,
            output,
            tags=_value_filter(args.tags),
            skip_tags=_value_filter(args.skip_tags),
        )
        if args.dry_run:
            output.dry_run_banner()
        return runner.run()
    finally:
        context.close()


def _missing_bundles_message(project: Project) -> str:
    locations = [project.root / BUNDLES_DIR, *project.bundle_roots]
    existing = [path for path in locations if path.exists()]
    if not existing:
        return f"no bundles found in {project.root}; run 'kitup init {project.root}' to create a project"
    return "no bundles found in " + ", ".join(str(path) for path in existing)


def _value_filter(values: Sequence[str]) -> frozenset[str] | None:
    """Return an active filter, or None when the option was not supplied.

    An option supplied with no usable values is still an active filter and
    therefore selects nothing.
    """
    if not values:
        return None
    return frozenset(split_tags(values))
