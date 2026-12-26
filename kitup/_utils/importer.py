"""Shared helpers for importing filesystem-based task and variable modules.

All import machinery is owned by an :class:`Importer` instance whose lifetime
is bound to a project session. Module-level functions delegate to the active
importer and raise when no session is open, so no process-lifetime cache can
accumulate.
"""

import importlib.util
import itertools
import os
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Final

from ..errors import ProjectError

# Owned name prefixes minted by this module. The session removes every
# ``sys.modules`` key under these prefixes at close. Computed from
# ``__name__`` to avoid a module-level circular import on ``PACKAGE_NAME``.
_ROOT_PACKAGE: Final = __name__.partition(".")[0]
TASK_PREFIX: Final = f"_{_ROOT_PACKAGE}_task_"
VAR_PREFIX: Final = f"_{_ROOT_PACKAGE}_var_"

_active: Importer | None = None
_slot_lock: Final = threading.Lock()


class Importer:
    """Session-owned import machinery: caches, synthetic name counter, pycache setting."""

    def __init__(self, *, no_pycache: bool = False) -> None:
        self.no_pycache = no_pycache
        self._counter = itertools.count()
        self._task_modules: dict[Path, ModuleType] = {}
        self._packages: dict[tuple[str, Path], ModuleType] = {}

    def reset(self) -> None:
        """Clear all caches and reset the name counter.

        Called when the owning session closes, so a re-opened session starts
        with fresh state and never returns stale module objects.
        """
        self._counter = itertools.count()
        self._task_modules.clear()
        self._packages.clear()

    def load_task_module(self, path: Path) -> ModuleType:
        """Import a task module by path, cached by resolved path for the session.

        The module is loaded under a private synthetic package so sibling modules
        can be imported with ``from . import helper``. The directory's own
        ``__init__.py`` is never executed.
        """
        resolved = path.resolve()
        cached = self._task_modules.get(resolved)
        if cached is not None:
            return cached

        package = self._synthetic_package(resolved.parent, prefix=TASK_PREFIX)
        module = self._load_packaged_module(resolved, package, prefix=TASK_PREFIX)
        self._task_modules[resolved] = module
        return module

    def load_var_module(self, path: Path) -> ModuleType:
        """Import a variable file under a unique private module name.

        The module is removed from ``sys.modules`` after import, while its sibling
        helpers stay importable through the private parent package.
        """
        resolved = path.resolve()
        package = self._synthetic_package(resolved.parent, prefix=VAR_PREFIX)
        module = self._load_packaged_module(resolved, package, prefix=VAR_PREFIX)
        _purge(module.__name__)
        return module

    def load_package_module(self, path: Path, package_name: str) -> ModuleType:
        """Import a package ``__init__.py`` under an explicit synthetic package name."""
        return self._exec_module(package_name, path, search_path=path.parent)

    @contextmanager
    def project_bytecode_cache(self) -> Iterator[None]:
        """Redirect or disable bytecode caching while project code is imported.

        Project modules are imported both by name and by path, so every route wraps
        its imports in this context. Previous ``sys`` settings are restored
        afterwards, which keeps nesting safe.
        """
        previous_prefix = sys.pycache_prefix
        previous_disabled = sys.dont_write_bytecode
        if self.no_pycache:
            sys.dont_write_bytecode = True
        else:
            sys.pycache_prefix = str(default_pycache_prefix())
        try:
            yield
        finally:
            sys.pycache_prefix = previous_prefix
            sys.dont_write_bytecode = previous_disabled

    def _synthetic_package(self, directory: Path, *, prefix: str) -> ModuleType:
        """Return one synthetic package per directory, reusing it within the session."""
        key = (prefix, directory)
        cached = self._packages.get(key)
        if cached is not None:
            return cached

        name = f"{prefix}pkg_{next(self._counter)}"
        package = ModuleType(name)
        package.__path__ = [str(directory)]
        package.__package__ = name
        package.__file__ = None
        sys.modules[name] = package
        self._packages[key] = package
        return package

    def _load_packaged_module(self, path: Path, package: ModuleType, *, prefix: str) -> ModuleType:
        module_name = f"{package.__name__}.{prefix}module_{next(self._counter)}"
        return self._exec_module(module_name, path)

    def _exec_module(self, module_name: str, path: Path, *, search_path: Path | None = None) -> ModuleType:
        spec = importlib.util.spec_from_file_location(
            module_name,
            path,
            submodule_search_locations=[str(search_path)] if search_path is not None else None,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot import {path}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            with self.project_bytecode_cache():
                spec.loader.exec_module(module)
        except BaseException:
            _purge(module_name)
            raise
        return module


def default_pycache_prefix() -> Path:
    """Return the default bytecode cache directory for project code.

    Follows the XDG base directory specification: ``$XDG_CACHE_HOME`` is used
    when it holds an absolute path, otherwise ``~/.cache``. Falls back to the
    system temporary directory when the home directory cannot be determined.
    """
    base = os.environ.get("XDG_CACHE_HOME", "")
    if base and Path(base).is_absolute():
        return Path(base) / _ROOT_PACKAGE / "pycache"
    try:
        return Path.home() / ".cache" / _ROOT_PACKAGE / "pycache"
    except RuntimeError:
        return Path(tempfile.gettempdir()) / _ROOT_PACKAGE / "pycache"


def claim_active(importer: Importer) -> None:
    """Publish ``importer`` as the active one, failing when the slot is occupied."""
    global _active
    with _slot_lock:
        if _active is not None:
            raise ProjectError("another session is active in this process")
        _active = importer


def release_active() -> None:
    """Clear the active-importer slot."""
    global _active
    with _slot_lock:
        _active = None


def active_importer() -> Importer:
    """Return the active importer, raising when no session is open."""
    importer = _active
    if importer is None:
        raise ProjectError("no active session; project imports require an open Session")
    return importer


def load_task_module(path: Path) -> ModuleType:
    """Import a task module by path through the active session's importer."""
    return active_importer().load_task_module(path)


def load_var_module(path: Path) -> ModuleType:
    """Import a variable file through the active session's importer."""
    return active_importer().load_var_module(path)


def load_package_module(path: Path, package_name: str) -> ModuleType:
    """Import a package ``__init__.py`` through the active session's importer."""
    return active_importer().load_package_module(path, package_name)


@contextmanager
def project_bytecode_cache() -> Iterator[None]:
    """Wrap imports in the active session's bytecode cache configuration."""
    with active_importer().project_bytecode_cache():
        yield


def _purge(module_name: str) -> None:
    prefix = f"{module_name}."
    for name in tuple(sys.modules):
        if name == module_name or name.startswith(prefix):
            sys.modules.pop(name, None)
