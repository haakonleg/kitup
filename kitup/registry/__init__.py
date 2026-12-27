"""Task and bundle registration objects used by bundle authors."""

from .bundle import Bundle, bundle_of
from .common import MAIN_FILE, MAIN_STEM
from .declare import (
    action_prefix,
    bundle,
    condition,
    module,
    module_of,
    registered_modules,
    side_effect,
    task,
)
from .discover import discover_task_modules, parse_bundle_folder
from .types import Condition, Module, SideEffect, Task, TaskFunc, TaskSpec

__all__ = [
    "MAIN_FILE",
    "MAIN_STEM",
    "Bundle",
    "Condition",
    "Module",
    "SideEffect",
    "Task",
    "TaskFunc",
    "TaskSpec",
    "action_prefix",
    "bundle",
    "bundle_of",
    "condition",
    "discover_task_modules",
    "module",
    "module_of",
    "parse_bundle_folder",
    "registered_modules",
    "side_effect",
    "task",
]
