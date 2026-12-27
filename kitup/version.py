"""Package name and version constants.

Kept in a leaf module with no internal imports so that submodules can read
these constants without creating circular import chains through ``__init__``.
"""

from typing import Final

__version__: Final = "3.0.0"
PACKAGE_NAME: Final = "kitup"
