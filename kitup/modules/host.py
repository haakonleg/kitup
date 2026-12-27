"""System-level host settings through systemd tools.

Mutations trust the tools' exit status, except ``ntp``: timedated answers
``set-ntp`` asynchronously and discards the job result, so the NTP property
is re-read afterwards.
"""

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils.locale import parsable_env
from ..utils.text import parse_properties
from ..utils.validation import (
    has_control_characters,
    require_bool,
    require_choice,
    require_collection,
    require_success,
    require_text,
)

module("host", "Hostname, time zone, NTP, RTC, and locale.")


_LOCALE_KEYS: Final = frozenset(
    {
        "LANG",
        "LANGUAGE",
        "LC_CTYPE",
        "LC_NUMERIC",
        "LC_TIME",
        "LC_COLLATE",
        "LC_MONETARY",
        "LC_MESSAGES",
        "LC_PAPER",
        "LC_NAME",
        "LC_ADDRESS",
        "LC_TELEPHONE",
        "LC_MEASUREMENT",
        "LC_IDENTIFICATION",
    }
)

type _HostnameKind = Literal["static", "pretty"]


_DNS_LABEL_RE: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# Delay before the single NTP read-back retry; see ``_verify_ntp``.
_NTP_VERIFY_RETRY_DELAY: Final = 0.2


@dataclass(slots=True, kw_only=True)
class HostnameResult(CallResult):
    """Result of ``host.hostname``."""

    hostnames: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _HostnameOutcome:
    """Unrecorded per-kind convergence outcome composed into ``HostnameResult``."""

    changed: bool
    summary: str


def hostname(name: str | None = None, *, pretty: str | None = None) -> HostnameResult:
    """Ensure the static and/or pretty system hostname.

    ``name`` manages the static hostname. ``pretty`` manages the pretty
    hostname; an empty string clears it. At least one must be given.
    """
    ctx = current_context()
    if name is None and pretty is None:
        raise TaskFailed("hostname requires name or pretty")

    static = None if name is None else _require_hostname(name)
    pretty_name = None if pretty is None else _require_pretty(pretty)

    outcomes: list[_HostnameOutcome] = []
    hostnames: dict[str, str] = {}
    if static is not None:
        outcomes.append(_converge_hostname(ctx, "static", static))
        hostnames["static"] = static
    if pretty_name is not None:
        outcomes.append(_converge_hostname(ctx, "pretty", pretty_name))
        hostnames["pretty"] = pretty_name
    return ctx.changed(
        HostnameResult(
            changed=any(outcome.changed for outcome in outcomes),
            summary="; ".join(outcome.summary for outcome in outcomes),
            hostnames=hostnames,
        )
    )


@dataclass(slots=True, kw_only=True)
class TimezoneResult(CallResult):
    """Result of ``host.timezone``."""

    timezone: str = ""


def timezone(zone: str) -> TimezoneResult:
    """Ensure the system time zone."""
    ctx = current_context()
    _require_token(zone, "time zone")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise TaskFailed(f"invalid time zone: {zone!r}") from exc

    current = _timedatectl_property(ctx, "Timezone")
    if current == zone:
        return ctx.changed(TimezoneResult(changed=False, summary=f"ensure time zone {zone}", timezone=zone))

    call = TimezoneResult(changed=True, summary=f"set time zone {zone}", timezone=zone)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run("timedatectl", "set-timezone", zone, sudo=True)
    return ctx.changed(call)


@dataclass(slots=True, kw_only=True)
class NtpResult(CallResult):
    """Result of ``host.ntp``."""

    ntp: bool = False


def ntp(enabled: bool) -> NtpResult:  # noqa: FBT001 - positional boolean matches the module API
    """Enable or disable network time synchronization."""
    ctx = current_context()
    require_bool(enabled, "enabled")

    values = _timedatectl_show(ctx, "CanNTP", "NTP")
    current = _parse_yes_no(values["NTP"], "NTP")
    action = "enable" if enabled else "disable"
    if current == enabled:
        return ctx.changed(
            NtpResult(changed=False, summary=f"ensure network time synchronization is {action}d", ntp=enabled)
        )
    if not _parse_yes_no(values["CanNTP"], "CanNTP"):
        raise TaskFailed("network time synchronization is not available (CanNTP=no)")

    call = NtpResult(changed=True, summary=f"{action} network time synchronization", ntp=enabled)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run("timedatectl", "set-ntp", "true" if enabled else "false", sudo=True)
    _verify_ntp(ctx, enabled=enabled)
    return ctx.changed(call)


@dataclass(slots=True, kw_only=True)
class RtcLocalResult(CallResult):
    """Result of ``host.rtc_local``."""

    rtc_local: bool = False


def rtc_local(enabled: bool = False) -> RtcLocalResult:  # noqa: FBT001, FBT002 - positional boolean matches the module API
    """Configure whether the hardware clock is interpreted as local time."""
    ctx = current_context()
    require_bool(enabled, "enabled")

    current = _parse_yes_no(_timedatectl_property(ctx, "LocalRTC"), "LocalRTC")
    mode = "local time" if enabled else "UTC"
    if current == enabled:
        return ctx.changed(RtcLocalResult(changed=False, summary=f"ensure RTC is {mode}", rtc_local=enabled))

    call = RtcLocalResult(changed=True, summary=f"set RTC to {mode}", rtc_local=enabled)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run("timedatectl", "set-local-rtc", "1" if enabled else "0", "--adjust-system-clock", sudo=True)
    return ctx.changed(call)


@dataclass(slots=True, kw_only=True)
class LocaleResult(CallResult):
    """Result of ``host.locale``."""

    locale: dict[str, str] = field(default_factory=dict)


def locale(values: Mapping[str, str]) -> LocaleResult:
    """Ensure system locale variables, leaving unmanaged variables unchanged."""
    ctx = current_context()
    if not isinstance(values, Mapping):
        raise TaskFailed("locale values must be a mapping")
    require_collection(values, "locale values")

    desired: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TaskFailed("locale keys and values must be strings")
        require_choice(key, _LOCALE_KEYS, "locale variable")
        _require_token(value, f"locale variable {key}")
        if key == "LANGUAGE" and ":" in value:
            raise TaskFailed("LANGUAGE must be a single locale name")
        desired[key] = value

    assignments = [f"{key}={value}" for key, value in desired.items()]
    current = _localectl_status(ctx)
    if all(_locale_satisfied(current, key, value) for key, value in desired.items()):
        return ctx.changed(
            LocaleResult(changed=False, summary=f"ensure locale {' '.join(assignments)}", locale=desired)
        )

    call = LocaleResult(changed=True, summary=f"set locale {' '.join(assignments)}", locale=desired)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run("localectl", "set-locale", *assignments, sudo=True)
    return ctx.changed(call)


def _converge_hostname(ctx: TaskContext, kind: _HostnameKind, desired: str) -> _HostnameOutcome:
    current = _hostnamectl_get(ctx, kind)
    clearing = kind == "pretty" and desired == ""
    if current == desired:
        summary = "ensure pretty hostname is cleared" if clearing else f"ensure {kind} hostname {desired}"
        return _HostnameOutcome(changed=False, summary=summary)

    summary = "clear pretty hostname" if clearing else f"set {kind} hostname {desired}"
    if ctx.dry_run:
        return _HostnameOutcome(changed=True, summary=summary)
    ctx.run("hostnamectl", "hostname", f"--{kind}", desired, sudo=True)
    return _HostnameOutcome(changed=True, summary=summary)


def _hostnamectl_get(ctx: TaskContext, kind: _HostnameKind) -> str:
    result = ctx.probe("hostnamectl", "hostname", f"--{kind}", sudo=False)
    require_success(result, f"hostnamectl hostname --{kind} failed")
    return result.stdout.strip()


def _verify_ntp(ctx: TaskContext, *, enabled: bool) -> None:
    """Fail when ``set-ntp`` reported success without the desired state.

    timedated answers SetNTP asynchronously and discards the job result, so
    the exit status cannot show whether the NTP service actually started or
    stopped; the NTP property reads live unit state and catches that. The
    property is forced while a request is in flight, so a mismatching first
    read is retried once after a short delay before failing.
    """
    for attempt in range(2):
        if _parse_yes_no(_timedatectl_property(ctx, "NTP"), "NTP") == enabled:
            return
        if attempt == 0:
            time.sleep(_NTP_VERIFY_RETRY_DELAY)
    mode = "enabled" if enabled else "disabled"
    raise TaskFailed(f"network time synchronization did not become {mode}")


def _timedatectl_show(ctx: TaskContext, *properties: str) -> dict[str, str]:
    argv = ["timedatectl", "show", *(f"--property={property}" for property in properties)]
    result = ctx.probe(*argv, sudo=False)
    require_success(result, "timedatectl show failed")

    values = parse_properties(result.stdout)

    for property in properties:
        if not values.get(property):
            raise TaskFailed(f"timedatectl did not report {property}")
    return values


def _timedatectl_property(ctx: TaskContext, property: str) -> str:
    return _timedatectl_show(ctx, property)[property]


def _localectl_status(ctx: TaskContext) -> dict[str, str]:
    result = ctx.probe("localectl", "status", sudo=False, env=parsable_env(ctx))
    require_success(result, "localectl status failed")

    status: dict[str, str] = {}
    for raw in result.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("Command Line:"):
            continue
        if line.startswith("System Locale:"):
            line = line.removeprefix("System Locale:").strip()
        status.update(_parse_locale_entries(line))
    return status


def _parse_locale_entries(line: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for token in line.split():
        key, separator, value = token.partition("=")
        if separator and key in _LOCALE_KEYS:
            entries[key] = value
    return entries


def _locale_satisfied(current: Mapping[str, str], key: str, desired: str) -> bool:
    value = current.get(key, "")
    if value == desired:
        return True
    # localectl simplifies LANGUAGE and LC_* values that equal LANG.
    collapsible = key == "LANGUAGE" or key.startswith("LC_")
    return value == "" and collapsible and current.get("LANG", "") == desired


def _parse_yes_no(value: str, label: str) -> bool:
    if value == "yes":
        return True
    if value == "no":
        return False
    raise TaskFailed(f"unexpected {label} value: {value!r}")


def _require_hostname(value: str) -> str:
    _require_token(value, "static hostname")
    if "?" in value:
        raise TaskFailed("static hostname must not contain '?'")
    # One trailing dot (the DNS root) is allowed; labels must be lower-case
    # DNS labels of at most 63 characters, 253 in total.
    candidate = value.removesuffix(".")
    if len(candidate) > 253 or not all(_DNS_LABEL_RE.fullmatch(label) for label in candidate.split(".")):
        raise TaskFailed(f"static hostname must be a valid lower-case DNS name: {value!r}")
    return value


def _require_pretty(value: str) -> str:
    if has_control_characters(value):
        raise TaskFailed("pretty hostname must not contain control characters")
    stripped = value.strip()
    if stripped.startswith("-"):
        raise TaskFailed("pretty hostname must not start with '-'")
    return stripped


def _require_token(value: str, label: str) -> None:
    require_text(value, label)
    if value.startswith("-"):
        raise TaskFailed(f"{label} must not start with '-'")
    if any(char.isspace() for char in value):
        raise TaskFailed(f"{label} must not contain whitespace")
    if has_control_characters(value):
        raise TaskFailed(f"{label} must not contain control characters")
