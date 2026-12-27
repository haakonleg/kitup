"""Linux sysctl parameter management."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils import file_actions, ini
from ..utils.paths import expand_path
from ..utils.validation import State, require_state, require_text

module("sysctl", "Kernel parameters at runtime and in sysctl files.")


@dataclass(slots=True, kw_only=True)
class KeyResult(CallResult):
    """Result of ``sysctl.key``."""

    key: str = ""
    value: str | None = None
    runtime: bool = False
    path: str | None = None


_KEY_PATTERN: Final = r"[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*"


def key(
    name: str,
    value: str | int | float | bool | None = None,  # noqa: FBT001, PYI041 - positional value; int listed per the public docs
    *,
    state: State = "present",
    file: str | Path | None = None,
) -> KeyResult:
    """Set a sysctl key at runtime and optionally persist it in a file.

    ``file=None`` changes only the runtime value. When ``file`` is an absolute
    path, a ``name = value`` entry is also managed in that file. An existing
    entry with the desired value is left untouched. ``state="absent"``
    requires ``file`` and only edits the file. Boolean values are written as
    ``1`` or ``0``.

    The runtime value is set before the file is written, so a rejected
    ``sysctl -w`` leaves the file untouched. The runtime value is read back
    after setting to confirm it converged.
    """
    ctx = current_context()
    require_state(state, "sysctl")
    key_name = _normalize_name(name)
    if state == "absent" and value is not None:
        raise TaskFailed("sysctl state 'absent' does not take a value")
    target = _resolve_file(file)

    if state == "absent":
        if target is None:
            raise TaskFailed("state 'absent' requires a sysctl file")
        return ctx.changed(_remove_entry(ctx, target, key_name))

    if value is None:
        raise TaskFailed("value is required when state is present")
    desired = _format_value(value)

    current = _read_runtime(ctx, key_name)
    runtime_changed = _normalize_ws(current) != _normalize_ws(desired)
    if runtime_changed and not ctx.dry_run:
        _set_runtime(ctx, key_name, desired)
    file_call = _write_entry(ctx, target, key_name, desired) if target is not None else None
    summaries: list[str] = []
    if file_call is not None and file_call.changed:
        summaries.append(file_call.summary)
    if runtime_changed:
        summaries.append(f"set {key_name}={desired}")
    changed = runtime_changed or (file_call is not None and file_call.changed)
    result = KeyResult(
        changed=changed,
        summary="; ".join(summaries) if summaries else f"ensure {key_name}={desired}",
        key=key_name,
        value=desired,
        runtime=runtime_changed,
        path=None if target is None else str(target),
    )
    return ctx.changed(result)


def _normalize_name(name: str) -> str:
    require_text(name, "sysctl key")
    normalized = name.strip().replace("/", ".")
    if re.fullmatch(_KEY_PATTERN, normalized) is None:
        raise TaskFailed(f"invalid sysctl key: {name!r}")
    return normalized


def _resolve_file(file: str | Path | None) -> Path | None:
    if file is None:
        return None
    target = expand_path(file, error=TaskFailed)
    if not target.is_absolute():
        raise TaskFailed("sysctl file must be an absolute path")
    return target


def _format_value(value: str | int | float | bool) -> str:  # noqa: FBT001, PYI041 - mirrors the public key() value types
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if "\n" in value or "\r" in value or "\0" in value:
            raise TaskFailed("sysctl value must not contain newlines or null bytes")
        return value
    raise TaskFailed(f"unsupported sysctl value type: {type(value).__name__}")


def _read_runtime(ctx: TaskContext, name: str) -> str:
    result = ctx.probe("sysctl", "-n", name, sudo=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "key unavailable"
        raise TaskFailed(f"sysctl {name}: {detail}")
    return result.stdout.strip()


def _set_runtime(ctx: TaskContext, name: str, desired: str) -> None:
    """Set a runtime sysctl value and verify it converged."""
    ctx.run("sysctl", "-w", f"{name}={desired}", sudo=True)
    verified = _read_runtime(ctx, name)
    if _normalize_ws(verified) != _normalize_ws(desired):
        raise TaskFailed(f"sysctl {name}: runtime value is {verified!r} after set, expected {desired!r}")


def _normalize_ws(value: str) -> str:
    return " ".join(value.split())


def _write_entry(ctx: TaskContext, target: Path, name: str, desired: str) -> file_actions.ApplyOutcome:
    pattern = ini.option_re(name)
    snapshot = file_actions.read_snapshot(ctx, target, sudo=True)
    text = snapshot.text(target)
    lines = text.splitlines(keepends=True)
    matches = [line for line in lines if pattern.match(line) is not None]
    if len(matches) == 1 and _entry_value(matches[0]) == _normalize_ws(desired):
        # Keep the existing line, including its spacing and position.
        return file_actions.ApplyOutcome(changed=False, summary=f"ensure {name} in {target}")
    remaining = [line for line in lines if pattern.match(line) is None]
    if remaining and not remaining[-1].endswith("\n"):
        remaining[-1] += "\n"
    remaining.append(ini.render_option(name, desired))
    return file_actions.apply_text(
        ctx,
        target,
        "".join(remaining),
        snapshot=snapshot,
        summary=f"set {name} in {target}",
        unchanged_summary=f"ensure {name} in {target}",
        sudo=True,
    )


def _entry_value(line: str) -> str:
    parsed = ini.parse_option(line)
    if parsed is None:
        return ""
    return _normalize_ws(parsed[1])


def _remove_entry(ctx: TaskContext, target: Path, name: str) -> KeyResult:
    pattern = ini.option_re(name)
    snapshot = file_actions.read_snapshot(ctx, target, sudo=True)
    if snapshot.info is None:
        # Ensure-absent must not create a missing file.
        return KeyResult(changed=False, summary=f"ensure {name} is absent from {target}", key=name, path=str(target))
    text = snapshot.text(target)
    new_text = "".join(line for line in text.splitlines(keepends=True) if pattern.match(line) is None)
    applied = file_actions.apply_text(
        ctx,
        target,
        new_text,
        snapshot=snapshot,
        summary=f"remove {name} from {target}",
        unchanged_summary=f"ensure {name} is absent from {target}",
        sudo=True,
    )
    return KeyResult(changed=applied.changed, summary=applied.summary, key=name, path=str(target))
