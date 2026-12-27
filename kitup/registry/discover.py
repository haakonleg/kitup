"""Filesystem discovery for task modules and bundle folder parsing."""

import importlib
from pathlib import Path
from types import ModuleType

from ..errors import BundleError
from .common import _BUNDLE_PREFIX, MAIN_STEM


def parse_bundle_folder(folder_name: str) -> tuple[int | None, str]:
    """Return the optional numeric prefix and bundle id for a bundle folder name."""
    match = _BUNDLE_PREFIX.fullmatch(folder_name)
    if match is None:
        return None, folder_name
    return int(match.group("number")), match.group("id")


def discover_task_modules(package: str, folder: Path) -> tuple[ModuleType, ...]:
    """Import a bundle package's public sibling task modules in filename order."""
    modules: list[ModuleType] = []
    for path in sorted(folder.glob("*.py"), key=lambda item: item.name):
        stem = path.stem
        if stem in {"__init__", MAIN_STEM} or stem.startswith("_"):
            continue
        module_name = f"{package}.{stem}"
        try:
            modules.append(importlib.import_module(module_name))
        except Exception as exc:
            raise BundleError(f"failed to import task module {module_name!r}: {exc}") from exc
    return tuple(modules)
