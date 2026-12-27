"""Shared constants and validation helpers for the registry package."""

import inspect
import keyword
import re
from collections.abc import Callable, Iterable, Mapping
from itertools import count
from pathlib import Path
from typing import Any, Final

from ..errors import BundleError
from ..utils.paths import expand_path
from ..utils.validation import split_tags
from .types import Condition, TaskFunc, TaskSpec

MAIN_STEM: Final = "main"
MAIN_FILE: Final = f"{MAIN_STEM}.py"
_SPECS_ATTR: Final = "__kitup_task_specs__"
_MODULE_ATTR: Final = "__kitup_module__"
_MODULES_SEQUENCE: Final = "bundle modules must be a sequence of task modules or task module paths"
_DEPENDS_ON_SEQUENCE: Final = "bundle depends_on must be a sequence of bundle ids, Bundle objects, or bundle modules"
_DEPENDS_ON_ITEM: Final = "bundle depends_on must contain bundle ids, Bundle objects, or bundle modules"
_ORDER: Final = count()
_LOWEST_ORDER: Final = float("-inf")

# A bundle folder may start with digits and an underscore, for example
# ``01_setup``. The prefix orders bundles and is stripped from the bundle id.
_BUNDLE_PREFIX: Final = re.compile(r"(?P<number>\d+)_(?P<id>.+)")


def _is_main_file(caller_file: str | None) -> bool:
    """Return whether the given module ``__file__`` names a ``main.py``."""
    return bool(caller_file and Path(caller_file).name == MAIN_FILE)


def _caller_dir(caller_file: str | None) -> Path | None:
    if not caller_file:
        return None
    return expand_path(caller_file, error=BundleError, resolve=True).parent


def _validate_name(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise BundleError(f"{label} must be a string")
    if not value.strip():
        raise BundleError(f"{label} must not be empty")
    return value.strip()


def _require_task_function(func: TaskFunc) -> None:
    if not inspect.isfunction(func):
        raise BundleError(f"task decorator requires a Python function, not {type(func).__name__}")


def _normalize_tags(tags: Iterable[str]) -> tuple[str, ...]:
    """Return validated tags, splitting comma-separated entries and stripping whitespace."""
    if isinstance(tags, str):
        raise BundleError("task tags must be a sequence of strings, not a single string")
    try:
        values = tuple(tags)
    except TypeError as exc:
        raise BundleError("task tags must be a sequence of strings") from exc

    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise BundleError(f"task tags must contain strings, not {type(value).__name__}")
        try:
            normalized.extend(split_tags([value], allow_empty=False))
        except ValueError as exc:
            raise BundleError("task tags must not contain empty tags") from exc
    return tuple(normalized)


def _validate_module_name(name: object) -> str:
    value = _validate_name(name, "module name")
    if not value.isidentifier() or keyword.iskeyword(value):
        raise BundleError(f"module name must be a valid, non-keyword Python identifier: {value!r}")
    return value


def _humanize_name(func: TaskFunc) -> str:
    name = " ".join(part for part in func.__name__.split("_") if part)
    if not name:
        return func.__name__
    return name[:1].upper() + name[1:]


def _resolve_task_name(name: str | None, func: TaskFunc) -> str:
    if name is None:
        return _humanize_name(func)
    return _validate_name(name, "task name")


def _resolve_side_effect_name(name: str | None, func: TaskFunc) -> str:
    if name is None:
        return _humanize_name(func)
    return _validate_name(name, "side effect name")


def _resolve_description(description: str | None, func: TaskFunc) -> str:
    if description is None:
        return inspect.getdoc(func) or ""
    if not isinstance(description, str):
        raise BundleError("description must be a string")
    return description


def _validate_when(when: object, label: str) -> None:
    """Reject values that are not zero-argument callables."""
    if when is not None and not callable(when):
        raise BundleError(f"{label} when must be a callable")


def _make_task_spec(
    func: TaskFunc,
    name: str | None,
    tags: tuple[str, ...],
    description: str | None,
    *,
    when: Condition | Callable[[], bool] | None = None,
    declared_in: str | None,
) -> TaskSpec:
    _require_task_function(func)
    _validate_when(when, "task")
    return TaskSpec(
        func=func,
        name=_resolve_task_name(name, func),
        tags=frozenset(tags),
        description=_resolve_description(description, func),
        declared_in=declared_in,
        order=next(_ORDER),
        when=when,
    )


def _namespace_task_specs(namespace: Mapping[str, Any]) -> tuple[TaskSpec, ...]:
    """Return the task declarations made in a module namespace, in declaration order."""
    module_name = namespace.get("__name__")
    found: dict[int, TaskSpec] = {}
    for value in namespace.values():
        if not inspect.isfunction(value):
            continue
        for spec in getattr(value, _SPECS_ATTR, ()):
            if isinstance(spec, TaskSpec) and spec.declared_in == module_name:
                found[spec.order] = spec
    return tuple(found[order] for order in sorted(found))
