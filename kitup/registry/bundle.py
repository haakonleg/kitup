"""Bundle class: task ownership, module adoption, and dependency resolution."""

import importlib
from collections.abc import Callable, Iterable, Sequence
from functools import cached_property
from pathlib import Path
from types import ModuleType
from typing import Any, overload, override

from ..errors import BundleError
from ..utils.importer import load_task_module
from ..utils.paths import expand_path
from .common import (
    _DEPENDS_ON_ITEM,
    _DEPENDS_ON_SEQUENCE,
    _LOWEST_ORDER,
    _MODULES_SEQUENCE,
    MAIN_FILE,
    MAIN_STEM,
    _make_task_spec,
    _namespace_task_specs,
    _normalize_tags,
    _validate_name,
)
from .discover import parse_bundle_folder
from .types import Condition, Task, TaskFunc, TaskSpec


class Bundle:
    """A bundle and the tasks it owns.

    A bundle is identified by its ``id``, which discovery sets from the bundle
    folder name. Use :func:`bundle` from a bundle folder's ``main.py`` to create
    and register one; the optional ``name`` is the display name and defaults to
    the id during discovery.

    A directly constructed ``Bundle`` does not auto-discover task modules; pass
    ``modules`` to adopt them. :func:`bundle` auto-discovers sibling ``*.py``
    task modules when ``modules`` is omitted inside ``main.py``; pass an
    explicit sequence to control order, or ``modules=[]`` to disable discovery.
    Entries may be module objects or filesystem paths; string and ``Path``
    values are always treated as paths, never import names. ``var_paths`` is
    populated by project discovery with the bundle's optional ``vars/*.py``
    files.

    Bundles with a higher ``order`` run first among bundles sharing the same
    numeric folder prefix, and equal orders keep discovery order. Numeric folder
    prefixes rank first, with lower numbers before higher ones and numbered
    folders before unnumbered ones; ``order`` never moves a bundle ahead of a
    lower prefix. ``depends_on`` always wins over both. An omitted ``order`` is
    treated as negative infinity, so any explicitly ordered bundle runs first.

    ``depends_on`` accepts bundle ids, :class:`Bundle` objects, and bundle
    modules or packages. A module dependency is stored as its bundle id, which
    is derived from the bundle folder name.
    """

    def __init__(
        self,
        name: str | None = None,
        description: str = "",
        *,
        modules: Sequence[ModuleType | str | Path] | None = None,
        depends_on: Sequence[str | Bundle | ModuleType] = (),
        path: str | Path | None = None,
        order: int | None = None,
    ) -> None:
        if name is not None:
            if not isinstance(name, str):
                raise BundleError("bundle name must be a string")
            if not name.strip():
                raise BundleError("bundle name must not be empty")
            name = name.strip()
        if not isinstance(description, str):
            raise BundleError("bundle description must be a string")
        if order is not None and (not isinstance(order, int) or isinstance(order, bool)):
            raise BundleError("bundle order must be an integer")

        self._frozen = False
        self._tasks: list[Task] = []
        self._task_ids: set[str] = set()
        self.id = name or ""
        self.name = name or ""
        self.description = description
        self.order: int | float = _LOWEST_ORDER if order is None else order
        self.path = expand_path(Path(path), error=BundleError, resolve=True) if path is not None else None
        self.var_paths: tuple[Path, ...] = ()
        self.depends_on = self._normalize_dependencies(depends_on)

        self._adopt_modules(self._normalize_modules(modules))

    @override
    def __repr__(self) -> str:
        return f"Bundle({self.name!r}, tasks={len(self.tasks)})"

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError(f"bundle {self.id!r} is immutable after discovery")
        super().__setattr__(name, value)

    @cached_property
    def tasks(self) -> tuple[Task, ...]:
        """Tasks owned by this bundle, in declaration order."""
        return tuple(self._tasks)

    def _finalize(self, *, id: str, name: str, var_paths: tuple[Path, ...]) -> None:
        """Apply discovery-owned metadata once and freeze the bundle."""
        if self._frozen:
            raise BundleError(f"bundle {id!r} is already finalized")
        self.id = id
        self.name = name
        self.var_paths = var_paths
        self._frozen = True

    def _normalize_modules(self, modules: Sequence[ModuleType | str | Path] | None) -> tuple[ModuleType, ...]:
        if modules is None:
            return ()
        if isinstance(modules, (ModuleType, str, Path)):
            raise BundleError(f"{_MODULES_SEQUENCE}, not a single value")
        try:
            values = tuple(modules)
        except TypeError as exc:
            raise BundleError(_MODULES_SEQUENCE) from exc

        normalized: list[ModuleType] = []
        seen_modules: set[ModuleType] = set()
        seen_paths: set[Path] = set()
        for value in values:
            if isinstance(value, ModuleType):
                if value in seen_modules:
                    raise BundleError(f"duplicate task module: {value.__name__}")
                seen_modules.add(value)
                normalized.append(value)
                continue
            if isinstance(value, (str, Path)):
                path = self._resolve_module_path(value)
                if path in seen_paths:
                    raise BundleError(f"duplicate task module path: {path}")
                seen_paths.add(path)
                try:
                    module = load_task_module(path)
                except Exception as exc:
                    raise BundleError(f"failed to import task module {path}: {exc}") from exc
                normalized.append(module)
                continue
            raise BundleError(
                f"bundle modules must contain task modules or task module paths, not {type(value).__name__}"
            )
        return tuple(normalized)

    def _resolve_module_path(self, value: str | Path) -> Path:
        path = expand_path(value, error=BundleError)
        if not path.is_absolute():
            if self.path is None:
                raise BundleError(f"relative task module path requires a bundle path: {value}")
            path = self.path / path
        path = path.resolve()
        if not path.exists():
            raise BundleError(f"task module not found: {path}")
        if not path.is_file():
            raise BundleError(f"task module is not a file: {path}")
        if path.suffix != ".py":
            raise BundleError(f"task module must end in .py: {path}")
        if path.name in {"__init__.py", MAIN_FILE}:
            raise BundleError(f"task module must not be {path.name}: {path}")
        return path

    def _adopt_modules(self, modules: tuple[ModuleType, ...]) -> None:
        for module in modules:
            self._adopt_module(module)

    def _adopt_module(self, module: ModuleType, *, require_tasks: bool = True) -> None:
        """Copy a module's task declarations into this bundle."""
        specs = _namespace_task_specs(vars(module))
        if not specs and require_tasks:
            raise BundleError(
                f"task module {module.__name__!r} does not register any tasks; "
                "rename it to a _private helper or list task modules explicitly"
            )
        for spec in specs:
            self._add_task(spec)

    def _add_task(self, spec: TaskSpec) -> None:
        if self._frozen:
            raise BundleError(f"bundle {self.id!r} is immutable after discovery")
        task = Task(spec=spec, bundle=self, bundle_path=self.path)
        task_id = task.id
        if task_id in self._task_ids:
            raise BundleError(f"duplicate task id {task_id!r}")
        self._tasks.append(task)
        self._task_ids.add(task_id)
        self.__dict__.pop("tasks", None)

    def _normalize_dependencies(self, depends_on: Sequence[str | Bundle | ModuleType]) -> tuple[str | Bundle, ...]:
        if isinstance(depends_on, (str, Bundle, ModuleType)):
            raise BundleError(_DEPENDS_ON_SEQUENCE)
        try:
            values = tuple(depends_on)
        except TypeError as exc:
            raise BundleError(_DEPENDS_ON_SEQUENCE) from exc

        normalized: list[str | Bundle] = []
        for value in values:
            if isinstance(value, Bundle):
                normalized.append(value)
            elif isinstance(value, str):
                if not value.strip():
                    raise BundleError("bundle dependency id must not be empty")
                normalized.append(value.strip())
            elif isinstance(value, ModuleType):
                normalized.append(_dependency_id(value))
            else:
                raise BundleError(f"{_DEPENDS_ON_ITEM}, not {type(value).__name__}")
        return tuple(normalized)

    @overload
    def task(
        self,
        name: TaskFunc,
        *,
        tags: Iterable[str] = (),
        description: str | None = None,
        when: Condition | Callable[[], bool] | None = None,
    ) -> TaskFunc: ...

    @overload
    def task(
        self,
        name: str | None = None,
        *,
        tags: Iterable[str] = (),
        description: str | None = None,
        when: Condition | Callable[[], bool] | None = None,
    ) -> Callable[[TaskFunc], TaskFunc]: ...

    def task(
        self,
        name: str | TaskFunc | None = None,
        *,
        tags: Iterable[str] = (),
        description: str | None = None,
        when: Condition | Callable[[], bool] | None = None,
    ) -> TaskFunc | Callable[[TaskFunc], TaskFunc]:
        """Register a task and return the original function.

        Use as a bare decorator, with a display name, or with only options.
        The default name is humanized from the function name and the default
        description is its docstring. See :class:`Condition` for ``when``
        behavior.
        """
        tag_values = _normalize_tags(tags)
        if callable(name) and not isinstance(name, str):
            return self._register_task(name, None, tag_values, description, when=when)
        if name is not None:
            _validate_name(name, "task name")
        return lambda func: self._register_task(func, name, tag_values, description, when=when)

    def _register_task(
        self,
        func: TaskFunc,
        name: str | None,
        tags: tuple[str, ...],
        description: str | None,
        *,
        when: Condition | Callable[[], bool] | None = None,
    ) -> TaskFunc:
        self._add_task(_make_task_spec(func, name, tags, description, when=when, declared_in=None))
        return func


def bundle_of(value: ModuleType | Bundle) -> Bundle:
    """Return a module's bundle.

    Pass a bundle module, its bundle package, or a :class:`Bundle` object. A
    package resolves through its ``main`` submodule.
    """
    if isinstance(value, Bundle):
        return value
    if isinstance(value, ModuleType):
        return _bundle_of_module(value)
    raise BundleError(f"expected a bundle module or Bundle object, not {type(value).__name__}")


def _bundle_of_module(value: ModuleType) -> Bundle:
    """Return the bundle declared by a module or its package's ``main`` module."""
    bundle = getattr(value, "__kitup_bundle__", None)
    if bundle is not None:
        if isinstance(bundle, Bundle):
            return bundle
        raise BundleError(f"module {value.__name__!r} has a non-Bundle __kitup_bundle__")

    main = _package_main_module(value)
    if main is not None:
        return _bundle_of_module(main)
    raise BundleError(f"module {value.__name__!r} does not define a bundle; call bundle(...) in its {MAIN_FILE}")


def _package_main_module(value: ModuleType) -> ModuleType | None:
    """Return a package's ``main`` submodule when the package contains one."""
    if not any((Path(root) / MAIN_FILE).is_file() for root in getattr(value, "__path__", None) or ()):
        return None
    module_name = f"{value.__name__}.{MAIN_STEM}"
    try:
        return importlib.import_module(module_name)
    except Exception as exc:
        raise BundleError(f"failed to import bundle module {module_name!r}: {exc}") from exc


def _dependency_id(value: ModuleType) -> str:
    """Return the bundle id a module dependency refers to."""
    bundle = _bundle_of_module(value)
    if bundle.path is not None:
        _, bundle_id = parse_bundle_folder(bundle.path.name)
    else:
        bundle_id = bundle.id
    if not bundle_id:
        raise BundleError(f"cannot determine the bundle id for module {value.__name__!r}; pass a Bundle object instead")
    return bundle_id
