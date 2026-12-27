"""The simple python-driven system configuration tool."""

from typing import Final

from .context import TaskContext, memo

# These imports must come after PACKAGE_NAME and __version__ are available:
# submodules read them from the package root during their own import.
from .proxy import ctx, facts, vars
from .registry import (
    Bundle,
    Condition,
    Module,
    bundle,
    bundle_of,
    condition,
    module,
    side_effect,
    task,
)
from .results import CallResult, UntypedCallResult
from .session import Session
from .version import PACKAGE_NAME, __version__

__all__: Final = [
    "PACKAGE_NAME",
    "Bundle",
    "CallResult",
    "Condition",
    "Module",
    "Session",
    "TaskContext",
    "UntypedCallResult",
    "__version__",
    "bundle",
    "bundle_of",
    "condition",
    "ctx",
    "facts",
    "memo",
    "module",
    "side_effect",
    "task",
    "vars",
]
