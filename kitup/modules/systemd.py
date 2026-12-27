"""Systemd unit management."""

from dataclasses import dataclass, field
from typing import Final, Literal

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils.text import parse_properties
from ..utils.validation import (
    require_bool,
    require_no_leading_dash,
    require_scope,
    require_state,
    require_success,
    require_text,
)

module("systemd", "Systemd units.")


type SystemdState = Literal["started", "stopped"]

_ENABLED_STATES: Final = {
    "enabled",
    "enabled-runtime",
    "static",
    "alias",
    "indirect",
    "generated",
}

_PAST_TENSE: Final = {
    "enable": "enabled",
    "disable": "disabled",
    "start": "started",
    "stop": "stopped",
}

_SHOW_PROPERTIES: Final = ("LoadState", "ActiveState", "UnitFileState", "LoadError")


@dataclass(slots=True, kw_only=True)
class UnitResult(CallResult):
    """Result of ``systemd.unit``."""

    unit: str = ""
    scope: str = ""
    actions: list[str] = field(default_factory=list)


def unit(
    unit: str, *, enabled: bool | None = None, state: SystemdState | None = None, scope: str = "system"
) -> UnitResult:
    """Ensure a unit's enabled and active state."""
    ctx = current_context()
    require_text(unit, "systemd unit")
    require_no_leading_dash(unit, "systemd unit")
    if enabled is None and state is None:
        raise TaskFailed("systemd unit requires enabled or state")
    if enabled is not None:
        require_bool(enabled, "systemd enabled")
    base = _command(ctx, scope)
    desired = None if state is None else _desired_active(state)
    properties = _show(ctx, base, unit)

    actions: list[str] = []
    summaries: list[str] = []
    if enabled is not None:
        current_enabled = properties["UnitFileState"] in _ENABLED_STATES
        if current_enabled != enabled:
            action = "enable" if enabled else "disable"
            actions.append(action)
            summaries.append(f"{_PAST_TENSE[action]} {unit}")
            if not ctx.dry_run:
                ctx.run(*base, action, unit, sudo=scope == "system")

    if desired is not None:
        active = properties["ActiveState"] == "active"
        if active != desired:
            action = "start" if desired else "stop"
            actions.append(action)
            summaries.append(f"{_PAST_TENSE[action]} {unit}")
            if not ctx.dry_run:
                ctx.run(*base, action, unit, sudo=scope == "system")

    if not actions:
        wanted: list[str] = []
        if enabled is not None:
            wanted.append("enabled" if enabled else "disabled")
        if state is not None:
            wanted.append(state)
        summary = f"ensure {unit} is {' and '.join(wanted)}"
    else:
        summary = "; ".join(summaries)
    return ctx.changed(UnitResult(changed=bool(actions), summary=summary, unit=unit, scope=scope, actions=actions))


@dataclass(slots=True, kw_only=True)
class DaemonReloadResult(CallResult):
    """Result of ``systemd.daemon_reload``."""

    scope: str = ""


def daemon_reload(*, scope: str = "system") -> DaemonReloadResult:
    """Reload systemd manager configuration."""
    ctx = current_context()
    base = _command(ctx, scope)
    if ctx.dry_run:
        return ctx.changed(DaemonReloadResult(changed=True, summary=f"would reload systemd ({scope})", scope=scope))
    ctx.run(*base, "daemon-reload", sudo=scope == "system")
    return ctx.changed(DaemonReloadResult(changed=True, summary=f"reload systemd ({scope})", scope=scope))


def _command(ctx: TaskContext, scope: str) -> list[str]:
    require_scope(scope, "systemd", is_root=ctx.sudo.is_root)
    return ["systemctl"] if scope == "system" else ["systemctl", "--user"]


def _show(ctx: TaskContext, base: list[str], unit: str) -> dict[str, str]:
    """Return a unit's state properties, failing when it is missing or fails to load."""
    argv = [*base, "show", unit]
    for prop in _SHOW_PROPERTIES:
        argv.extend(["-p", prop])
    result = ctx.probe(*argv, sudo=False)
    require_success(result, f"could not inspect systemd unit {unit}")

    properties = parse_properties(result.stdout)
    absent = [prop for prop in _SHOW_PROPERTIES if prop not in properties]
    if absent:
        raise TaskFailed(f"could not parse systemctl show output for {unit}: missing {', '.join(absent)}")
    if properties["LoadState"] == "not-found":
        raise TaskFailed(f"systemd unit not found: {unit}")
    load_error = properties["LoadError"]
    if properties["LoadState"] == "error" or load_error:
        raise TaskFailed(f"could not load systemd unit {unit}: {load_error or properties['LoadState']}")
    return properties


def _desired_active(state: SystemdState) -> bool:
    require_state(state, "systemd", ("started", "stopped"))
    return state == "started"
