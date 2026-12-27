"""GNOME gsettings management.

Sets and resets are verified by re-reading the key afterwards: values are
validated in a throwaway scratch backend, and the real backend must read
back the same canonical form.
"""

import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils import gvariant
from ..utils.locale import parsable_env
from ..utils.validation import State, require_no_leading_dash, require_state, require_text

module("gsettings", "GNOME settings.")


@dataclass(slots=True, kw_only=True)
class KeyResult(CallResult):
    """Result of ``gsettings.key``."""

    schema: str = ""
    key: str = ""
    value: Any = None


def variant(text: str) -> gvariant.Variant:
    """Wrap verbatim GVariant text for values without a native Python mapping.

    The text is validated against the key's type with ``gsettings`` before the
    key is changed. Use it for variants (``<42>``), dictionary values of type
    ``v`` (``<'value'>``), and other GVariant types without a native mapping.
    """
    return gvariant.variant(text, "gsettings")


def key(schema: str, key: str, value: Any = gvariant.MISSING, *, state: State = "present") -> KeyResult:
    """Manage a gsettings key, or reset it to its schema default."""
    ctx = current_context()
    require_state(state, "gsettings")
    _require_key_args(ctx, schema, key)

    if state == "absent":
        if value is not gvariant.MISSING:
            raise TaskFailed("gsettings state 'absent' does not take a value")
        return ctx.changed(_reset(ctx, schema, key))
    if value is gvariant.MISSING:
        raise TaskFailed("value is required when state is present")

    text = gvariant.format_value(value, label="gsettings")
    canonical = _canonical(ctx, schema, key, text)
    if _get(ctx, schema, key) == canonical:
        return ctx.changed(
            KeyResult(
                changed=False,
                summary=f"ensure {schema} {key}={text}",
                schema=schema,
                key=key,
                value=value,
            )
        )

    call = KeyResult(changed=True, summary=f"set {schema} {key}={text}", schema=schema, key=key, value=value)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run("gsettings", "set", schema, key, text, sudo=False)
    # The CLI syncs before exiting, so the read reflects the completed write.
    if _get(ctx, schema, key) != canonical:
        raise TaskFailed(f"gsettings {schema} {key} did not change to {text}")
    return ctx.changed(call)


def get(schema: str, key: str) -> Any | None:
    """Read a key as a parsed Python value, or ``None`` when it does not exist."""
    ctx = current_context()
    _require_key_args(ctx, schema, key)
    # An absent schema or key is recognized by its English diagnostic.
    result = ctx.probe("gsettings", "get", schema, key, sudo=False, env=parsable_env(ctx))
    if result.returncode == 0:
        return gvariant.parse_value(result.stdout.strip(), label="gsettings")
    detail = gvariant.detail(result)
    if detail.startswith(("No such schema", "No such key")):
        return None
    raise TaskFailed(f"gsettings {schema} {key}: {detail}")


def _require_key_args(ctx: TaskContext, schema: str, key: str) -> None:
    """Validate a schema and key name and reject running as root."""
    require_text(schema, "gsettings schema")
    require_text(key, "gsettings key")
    require_no_leading_dash(schema, "gsettings schema")
    require_no_leading_dash(key, "gsettings key")
    gvariant.require_user_session(ctx, "gsettings")


def _reset(ctx: TaskContext, schema: str, key: str) -> KeyResult:
    # Read first so a missing schema or key fails before recording a change.
    current = _get(ctx, schema, key)
    default = _get(ctx, schema, key, env={"GSETTINGS_BACKEND": "memory"})
    if current == default:
        return KeyResult(changed=False, summary=f"ensure {schema} {key} is reset", schema=schema, key=key)

    call = KeyResult(changed=True, summary=f"reset {schema} {key}", schema=schema, key=key)
    if ctx.dry_run:
        return call
    ctx.run("gsettings", "reset", schema, key, sudo=False)
    if _get(ctx, schema, key) != default:
        raise TaskFailed(f"gsettings {schema} {key} did not reset to the schema default")
    return call


def _canonical(ctx: TaskContext, schema: str, key: str, text: str) -> str:
    """Validate value text against the key's type and return its canonical form.

    A throwaway ``keyfile`` backend both rejects invalid values before the key
    is touched and reports the same annotated form that ``gsettings get`` prints
    for the real backend, which makes idempotency a plain string comparison.
    """
    with tempfile.TemporaryDirectory(prefix="kitup-gsettings-") as home:
        env = {"GSETTINGS_BACKEND": "keyfile", "XDG_CONFIG_HOME": home}
        written = ctx.probe("gsettings", "set", schema, key, text, sudo=False, env=env)
        if written.returncode != 0:
            raise TaskFailed(f"gsettings {schema} {key}: {gvariant.detail(written)}")
        return _get(ctx, schema, key, env=env)


def _get(ctx: TaskContext, schema: str, key: str, *, env: Mapping[str, str] | None = None) -> str:
    result = ctx.probe("gsettings", "get", schema, key, sudo=False, env=env)
    if result.returncode != 0:
        raise TaskFailed(f"gsettings {schema} {key}: {gvariant.detail(result)}")
    return result.stdout.strip()
