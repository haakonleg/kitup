"""Project-scoped import session: sole owner of project loading lifecycle.

A :class:`Session` owns every piece of process-global import state that project
loading creates: the active-importer slot, the project root's ``sys.path``
entry, and every ``sys.modules`` name under the owned prefixes (``bundles``,
``modules``, ``vars``, and the importer's synthetic ``_kitup_task_*`` /
``_kitup_var_*`` names). Opening fails fast when another session is active or
when owned names already exist in ``sys.modules``; closing removes exactly what
the session added. Module registrations are derived from ``sys.modules``, so
they clean themselves up when close prunes the owned names.
"""

import contextlib
import importlib
import sys
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from typing import Final, Self

from ._utils.importer import (
    TASK_PREFIX,
    VAR_PREFIX,
    Importer,
    claim_active,
    release_active,
)
from .errors import ProjectError
from .project import (
    BUNDLES_DIR,
    MODULES_DIR,
    VARS_DIR,
    Project,
    _discover_custom_modules,
    _load_project,
    _load_project_modules,
    resolve_project_root,
)
from .registry import Module

# Root package names the loading machinery installs or imports beneath.
_OWNED_ROOTS: Final = frozenset({BUNDLES_DIR, MODULES_DIR, VARS_DIR})
# Synthetic name prefixes the importer mints.
_OWNED_PREFIXES: Final = (TASK_PREFIX, VAR_PREFIX)


def _is_owned_name(name: str) -> bool:
    """Return whether a ``sys.modules`` key falls under a session-owned prefix."""
    if name.startswith(_OWNED_PREFIXES):
        return True
    root, _, _ = name.partition(".")
    return root in _OWNED_ROOTS


class Session:
    """Own project loading and import state for one project lifecycle.

    Use as a context manager; loading happens inside the with-body so a
    load-time exception propagates through ``__exit__``, which cleans up
    everything and releases the active-importer slot::

        with Session(no_pycache=args.no_pycache) as session:
            project = session.load_project(root, ...)
            ... resolve, run ...

    At most one session can be open process-wide. Opening fails fast when the
    active-importer slot is occupied or when any owned name already exists in
    ``sys.modules`` — leaked prior state is detected and refused, not repaired.
    One project per session: a second call to either loader raises.

    Root package initializer semantics: ``bundles`` and ``modules`` are
    synthetic packages whose ``__init__.py`` (when present in the project's
    own directory) executes on installation; ``vars`` is a namespace package
    imported through the project root's ``sys.path`` entry.
    """

    def __init__(self, *, no_pycache: bool = False) -> None:
        self._importer = Importer(no_pycache=no_pycache)
        self._project: Project | None = None
        self._path_entry: str | None = None
        self._open = False

    def __enter__(self) -> Self:
        """Open the session, claiming the active-importer slot."""
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the session, removing all owned import state."""
        self.close()

    @property
    def project(self) -> Project | None:
        """The project loaded in this session, or None when not yet loaded."""
        return self._project

    def open(self) -> None:
        """Claim the active-importer slot and reject pre-existing owned names."""
        if self._open:
            raise ProjectError("session is already open")
        claim_active(self._importer)
        try:
            self._reject_preexisting_owned_names()
        except BaseException:
            release_active()
            raise
        self._open = True

    def close(self) -> None:
        """Remove owned ``sys.modules`` names, the ``sys.path`` entry, and the slot."""
        if not self._open:
            return
        try:
            for name in tuple(sys.modules):
                if _is_owned_name(name):
                    sys.modules.pop(name, None)
            if self._path_entry is not None:
                _remove_path_entry(self._path_entry)
                self._path_entry = None
            importlib.invalidate_caches()
        finally:
            release_active()
            self._importer.reset()
            self._open = False
            self._project = None

    def load_project(
        self,
        root: str | Path | None = None,
        *,
        preset_paths: Sequence[Path] = (),
        bundle_paths: Sequence[str | Path] = (),
        files_paths: Sequence[str | Path] = (),
        modules_paths: Sequence[str | Path] = (),
        extra_var_paths: Sequence[str | Path] = (),
    ) -> Project:
        """Discover and load a project rooted at ``root`` (default: cwd)."""
        self._require_loadable()
        project_root = resolve_project_root(root)
        self._activate_root(project_root)
        self._project = _load_project(
            project_root,
            preset_paths=preset_paths,
            bundle_paths=bundle_paths,
            files_paths=files_paths,
            modules_paths=modules_paths,
            extra_var_paths=extra_var_paths,
        )
        return self._project

    def load_project_modules(
        self,
        root: str | Path | None = None,
        *,
        modules_paths: Sequence[str | Path] = (),
    ) -> Project:
        """Discover a project's root and custom module paths without loading bundles."""
        self._require_loadable()
        project_root = resolve_project_root(root)
        self._activate_root(project_root)
        self._project = _load_project_modules(project_root, modules_paths=modules_paths)
        return self._project

    def discover_custom_modules(self) -> tuple[Module, ...]:
        """Import the session's project custom modules and return their registrations."""
        if not self._open:
            raise ProjectError("session is not open")
        if self._project is None:
            raise ProjectError("no project loaded in this session")
        return _discover_custom_modules(self._project)

    def _require_loadable(self) -> None:
        """Guard the loader entry points: open session, no project yet."""
        if not self._open:
            raise ProjectError("session is not open")
        if self._project is not None:
            raise ProjectError("a project is already loaded in this session")

    def _activate_root(self, root: Path) -> None:
        """Insert the project root at ``sys.path[0]`` for the session's lifetime."""
        entry = str(root)
        sys.path.insert(0, entry)
        importlib.invalidate_caches()
        self._path_entry = entry

    def _reject_preexisting_owned_names(self) -> None:
        """Fail fast when any owned name already exists in ``sys.modules``."""
        for name in sys.modules:
            if _is_owned_name(name):
                raise ProjectError(f"cannot open session: {name!r} already exists in sys.modules")


def _remove_path_entry(entry: str) -> None:
    """Remove exactly one occurrence of ``entry`` from ``sys.path``."""
    with contextlib.suppress(ValueError):
        sys.path.remove(entry)
