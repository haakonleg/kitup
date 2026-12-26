"""The simple python-driven system configuration tool."""

from typing import Final

__version__: Final = "3.0.0"

PACKAGE_NAME: Final = __name__

# PACKAGE_NAME and __version__ must exist before these imports: submodules such
# as ``output`` and ``_privileged.client`` read them from the package root.
from ._proxy import ctx, facts, vars  # noqa: E402
from .context import TaskContext, memo  # noqa: E402
from .registry import (  # noqa: E402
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
from .results import CallResult  # noqa: E402
from .session import Session  # noqa: E402

__all__: Final = [
    "PACKAGE_NAME",
    "Bundle",
    "CallResult",
    "Condition",
    "Module",
    "Session",
    "TaskContext",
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
