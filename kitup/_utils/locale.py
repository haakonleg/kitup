"""Language-neutral locale selection for parsing command output."""

from collections.abc import Mapping
from typing import Final

from ..context import TaskContext
from ..errors import TaskFailed

_PREFERENCE: Final = ("C.utf8", "C.UTF-8", "en_US.utf8", "en_US.UTF-8", "C", "POSIX")
_OVERLAY_KEYS: Final = ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG")
_FALLBACK: Final = "C"


def parsable_locale(ctx: TaskContext) -> str:
    """Return the best available locale for language-neutral output parsing."""
    return ctx.memo("parsable-locale", lambda: _detect(ctx))


def parsable_env(ctx: TaskContext, *, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an env overlay pinning message locales to the parsable locale.

    All four gettext keys are set because ``LANGUAGE`` overrides ``LC_*``
    outside the ``C`` locale.
    """
    locale = parsable_locale(ctx)
    return {**(env or {}), **dict.fromkeys(_OVERLAY_KEYS, locale)}


def _detect(ctx: TaskContext) -> str:
    try:
        result = ctx.probe("locale", "-a", sudo=False)
    except TaskFailed:
        return _FALLBACK
    if result.returncode != 0:
        return _FALLBACK
    available = {line.strip() for line in result.stdout.splitlines()}
    for candidate in _PREFERENCE:
        if candidate in available:
            return candidate
    return _FALLBACK
