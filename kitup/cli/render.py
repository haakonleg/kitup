"""Plan, environment, and module rendering for the command-line interface."""

import inspect
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType

from ..output import Output
from ..project import Project
from ..registry import Bundle, Condition, Module
from ..resolver import BundlePlan


def print_environment(project: Project, var_paths: Sequence[Path], output: Output, *, verbose: bool) -> None:
    """Write the project environment summary (roots, presets, and vars)."""
    output.write()
    output.write(f"project: {project_label(project, verbose=verbose)}")
    write_paths(output, "bundle path", project.bundle_roots, verbose=verbose)
    write_paths(output, "files path", project.files_roots, verbose=verbose)
    write_paths(output, "modules path", project.module_roots, verbose=verbose)
    write_paths(output, "preset", project.preset_paths, verbose=verbose)
    write_paths(output, "vars", var_paths, verbose=verbose)


def project_label(project: Project, *, verbose: bool) -> str:
    """Return the display label for a project root."""
    return str(project.root) if verbose else (project.root.name or str(project.root))


def _path_label(path: Path, *, verbose: bool) -> str:
    return str(path) if verbose else path.name


def write_paths(output: Output, label: str, paths: Sequence[Path], *, verbose: bool) -> None:
    """Write a labeled comma-separated list of paths, if any were given."""
    if paths:
        labels = ", ".join(_path_label(path, verbose=verbose) for path in paths)
        output.write(f"{label}: {labels}")


def print_plan(plan: BundlePlan, output: Output, *, verbose: bool) -> None:
    """Write the resolved bundle and task plan."""
    for bundle in plan.bundles:
        output.bundle_plan_header(bundle, verbose=verbose)
        if verbose:
            dependencies = ", ".join(_dependency_id(dependency) for dependency in bundle.depends_on)
            output.write(f"  depends:{f' {dependencies}' if dependencies else ''}")
            if bundle.var_paths:
                var_labels = ", ".join(_path_label(path, verbose=verbose) for path in bundle.var_paths)
                output.write(f"  vars: {var_labels}")
            output.write("  tasks:")
        for task in bundle.tasks:
            output.write(f"    - {task.name}")
            if not verbose:
                continue
            tags = ", ".join(sorted(map(str, task.tags)))
            output.write(f"      id: {task.id}")
            output.write(f"      tags:{f' {tags}' if tags else ''}")
            if task.spec.when is not None:
                output.write(f"      when: {_when_label(task.spec.when)}")
            if task.description:
                description = task.description.replace("\n", "\n      ")
                output.write(f"      description: {description}")

    bundles = len(plan.bundles)
    tasks = sum(len(bundle.tasks) for bundle in plan.bundles)
    output.write()
    output.write(f"{bundles} {_plural(bundles, 'bundle')}, {tasks} {_plural(tasks, 'task')}")


def _when_label(when: Condition | Callable[[], bool]) -> str:
    """Return the underlying predicate name for a ``when`` condition."""
    target: object = inspect.unwrap(when)
    if isinstance(target, Condition):
        target = inspect.unwrap(target.predicate)
    return getattr(target, "__qualname__", None) or repr(target)


def _plural(count: int, noun: str) -> str:
    """Return ``noun`` with a plural suffix unless ``count`` is one."""
    return noun if count == 1 else f"{noun}s"


def _dependency_id(dependency: str | Bundle) -> str:
    if isinstance(dependency, str):
        return dependency
    return dependency.id


def print_module_group(
    label: str, modules: Sequence[Module], output: Output, *, verbose: bool, show_path: bool
) -> None:
    """Write a labeled group of task modules with their descriptions."""
    output.write()
    output.write(f"{label}:")
    if not modules:
        output.write("  (none)")
        return
    label_width = max(len(entry.name) for entry in modules) + 1
    for index, entry in enumerate(modules):
        if verbose and index:
            output.write()
        if verbose:
            output.write(f"  - {entry.name}")
            _print_module_details(entry, output, show_path=show_path)
        elif entry.description:
            description = entry.description.replace("\n", "\n      ")
            label_text = f"{entry.name}:"
            output.write(f"  - {label_text:<{label_width}}  {output.dim(description)}")
        else:
            output.write(f"  - {entry.name}")


def _print_module_details(entry: Module, output: Output, *, show_path: bool) -> None:
    if entry.description:
        description = entry.description.replace("\n", "\n      ")
        output.write(f"      description: {description}")
    module = sys.modules[entry.module_name]
    if show_path:
        path = getattr(module, "__file__", None)
        if path:
            output.write(f"      path: {path}")
    functions = _module_functions(module)
    if not functions:
        output.write("      functions: (none)")
        return
    output.write("      functions:")
    for name, description in functions:
        suffix = f": {description}" if description else ""
        output.write(f"        - {name}{suffix}")


def _module_functions(module: ModuleType) -> list[tuple[str, str]]:
    """Return public functions with the first line of their docstring."""
    exported = getattr(module, "__all__", None)
    if exported is None:
        candidates = [
            (name, value)
            for name, value in vars(module).items()
            if not name.startswith("_") and _declared_in(value, module.__name__)
        ]
    else:
        candidates = [(name, getattr(module, name, None)) for name in exported if isinstance(name, str)]
    return [
        (name, _first_line(getattr(value, "__doc__", None))) for name, value in candidates if inspect.isroutine(value)
    ]


def _declared_in(value: object, module_name: str) -> bool:
    """Return whether ``value`` was defined by ``module_name`` or its submodules."""
    owner = getattr(value, "__module__", "")
    return owner == module_name or owner.startswith(f"{module_name}.")


def _first_line(doc: str | None) -> str:
    """Return the first non-empty line of a docstring."""
    if not doc:
        return ""
    return next((line.strip() for line in doc.splitlines() if line.strip()), "")


def warn_empty_bundles(plan: BundlePlan, output: Output) -> None:
    """Warn about bundles in the plan that contain no tasks."""
    empty = [bundle.id for bundle in plan.bundles if not bundle.tasks]
    if not empty:
        return
    output.write()
    for bundle_id in empty:
        output.warning(f"bundle {bundle_id!r} has no tasks", to_stderr=False)
