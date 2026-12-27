"""Public decorator API for declaring tasks, bundles, side effects, conditions, and module registration."""

import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from types import ModuleType
from typing import overload

from ..errors import BundleError
from .bundle import Bundle
from .common import (
    _MODULE_ATTR,
    _SPECS_ATTR,
    MAIN_FILE,
    _caller_dir,
    _is_main_file,
    _make_task_spec,
    _namespace_task_specs,
    _normalize_tags,
    _resolve_description,
    _resolve_side_effect_name,
    _validate_module_name,
    _validate_name,
    _validate_when,
)
from .discover import discover_task_modules
from .types import Condition, Module, SideEffect, TaskFunc


def bundle(
    name: str | None = None,
    description: str = "",
    *,
    modules: Sequence[ModuleType | str | Path] | None = None,
    depends_on: Sequence[str | Bundle | ModuleType] = (),
    path: str | Path | None = None,
    order: int | None = None,
) -> Bundle:
    """Create a bundle and register it on the calling ``main.py`` module.

    Call this before defining tasks in a bundle folder's ``main.py``. The
    bundle is attached to the module as ``__kitup_bundle__`` for discovery.
    A ``main.py`` that only defines tasks can skip this call; discovery
    creates a bundle automatically. When ``modules`` is omitted, sibling
    ``*.py`` task modules are discovered. See :class:`Bundle` for parameter
    details.
    """
    caller = sys._getframe(1).f_globals
    caller_file = caller.get("__file__")
    is_main = _is_main_file(caller_file)

    existing = caller.get("__kitup_bundle__")
    if is_main and existing is not None:
        if not isinstance(existing, Bundle):
            raise BundleError(f"{MAIN_FILE} has a non-Bundle __kitup_bundle__")
        raise BundleError(f"bundle() must be called at most once in {MAIN_FILE}")

    if is_main and _namespace_task_specs(caller):
        raise BundleError(f"bundle() must be called before defining tasks in {MAIN_FILE}")

    if path is None:
        path = _caller_dir(caller_file)
    if modules is None and is_main:
        package = caller.get("__package__") or caller.get("__name__")
        if not package:
            raise BundleError("cannot auto-discover task modules outside a package")
        modules = discover_task_modules(package, Path(str(caller_file)).parent)

    created = Bundle(name, description, modules=modules, depends_on=depends_on, path=path, order=order)
    if is_main:
        caller["__kitup_bundle__"] = created
    return created


def condition(message: str = "") -> Callable[[Callable[[], bool]], Condition]:
    """Return a decorator that attaches a skip message to a ``when`` predicate.

    See :class:`Condition` for memoization and skip behavior.
    """
    if not isinstance(message, str):
        raise BundleError("condition message must be a string")

    def decorate(predicate: Callable[[], bool]) -> Condition:
        return Condition(predicate, message)

    return decorate


@overload
def task(
    name: TaskFunc,
    *,
    tags: Iterable[str] = (),
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> TaskFunc: ...


@overload
def task(
    name: str | None = None,
    *,
    tags: Iterable[str] = (),
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> Callable[[TaskFunc], TaskFunc]: ...


def task(
    name: str | TaskFunc | None = None,
    *,
    tags: Iterable[str] = (),
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> TaskFunc | Callable[[TaskFunc], TaskFunc]:
    """Declare a task for the module's bundle.

    The task is recorded on the calling module and registered when the module
    is discovered or listed in a bundle's ``modules`` argument. See
    :class:`Condition` for ``when`` behavior.
    """
    tag_values = _normalize_tags(tags)
    caller = sys._getframe(1).f_globals
    declared_in = caller.get("__name__")

    def register(func: TaskFunc, task_name: str | None) -> TaskFunc:
        owner = caller.get("__kitup_bundle__")
        if isinstance(owner, Bundle):
            return owner._register_task(func, task_name, tag_values, description, when=when)
        spec = _make_task_spec(func, task_name, tag_values, description, when=when, declared_in=declared_in)
        existing = getattr(func, _SPECS_ATTR, ())
        setattr(func, _SPECS_ATTR, (*existing, spec))
        return func

    if callable(name) and not isinstance(name, str):
        return register(name, None)
    if name is not None:
        _validate_name(name, "task name")
    return lambda func: register(func, name)


@overload
def side_effect(
    name: TaskFunc,
    *,
    one_shot: bool = True,
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> SideEffect: ...


@overload
def side_effect(
    name: str | None = None,
    *,
    one_shot: bool = True,
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> Callable[[TaskFunc], SideEffect]: ...


def side_effect(
    name: str | TaskFunc | None = None,
    *,
    one_shot: bool = True,
    description: str | None = None,
    when: Condition | Callable[[], bool] | None = None,
) -> SideEffect | Callable[[TaskFunc], SideEffect]:
    """Declare a side effect that tasks can register.

    See :class:`Condition` for ``when`` behavior.
    """
    if not isinstance(one_shot, bool):
        raise BundleError("side effect one_shot must be a boolean")
    _validate_when(when, "side effect")

    def decorate(func: TaskFunc, effect_name: str | None) -> SideEffect:
        return SideEffect(
            name=_resolve_side_effect_name(effect_name, func),
            func=func,
            one_shot=one_shot,
            description=_resolve_description(description, func),
            when=when,
        )

    if callable(name) and not isinstance(name, str):
        return decorate(name, None)
    if name is not None:
        _validate_name(name, "side effect name")
    return lambda func: decorate(func, name)


def module(name: str, description: str = "") -> Module:
    """Register the calling Python module as a kitup task module.

    Call this once at the top of a module file, or in a package
    ``__init__.py`` to cover every file in that package. Public functions that
    record calls with ``ctx.changed(...)`` then get actions of the form
    ``"<name>.<function>"`` without passing ``action`` explicitly.

    ``name`` must be a valid, non-keyword Python identifier because it becomes
    the first segment of every action id. ``description`` is an optional
    human-readable summary shown by ``kitup list-modules``.
    """
    caller = sys._getframe(1).f_globals
    module_name = caller.get("__name__")
    if not module_name:
        raise BundleError("module() must be called from a Python module")
    if not isinstance(description, str):
        raise BundleError("module description must be a string")
    registered = Module(
        name=_validate_module_name(name),
        module_name=module_name,
        description=description,
    )
    caller[_MODULE_ATTR] = registered
    return registered


def _stamp(value: ModuleType) -> Module | None:
    """Read the registration stamp from a module's namespace.

    Dict access never invokes PEP 562 module ``__getattr__``.
    """
    registered = vars(value).get(_MODULE_ATTR)
    return registered if isinstance(registered, Module) else None


def module_of(value: ModuleType) -> Module | None:
    """Return the module registered on a Python module, if any."""
    return _stamp(value)


def registered_modules(prefix: str | None = None) -> tuple[Module, ...]:
    """Return registered modules sorted by action prefix.

    Pass ``prefix`` to keep only modules declared by that dotted module or its
    submodules. Registrations are derived from ``sys.modules``: a module that
    leaves ``sys.modules`` loses its registration automatically.
    """
    entries = [
        stamp
        for name, candidate in sys.modules.items()
        if (stamp := _stamp(candidate)) is not None
        and stamp.module_name == name
        and (prefix is None or name == prefix or name.startswith(f"{prefix}."))
    ]
    return tuple(sorted(entries, key=lambda entry: entry.name))


def action_prefix(module_name: str) -> str | None:
    """Return the registered action prefix for a dotted module name, if any.

    Submodules inherit the prefix of a registered package, so
    ``modules.webserver.nginx`` resolves through ``modules.webserver``.
    """
    name = module_name
    while name:
        candidate = sys.modules.get(name)
        if candidate is not None:
            registered = _stamp(candidate)
            if registered is not None:
                return registered.name
        name = name.rpartition(".")[0]
    return None
