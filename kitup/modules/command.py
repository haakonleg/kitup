"""Guarded one-off command module."""

import os
import pwd
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils.paths import expand_path
from ..utils.timing import timed
from ..utils.validation import (
    normalize_strings,
    require_bool,
    require_collection,
    require_path,
    require_text,
    require_timeout,
)

module("command", "Guarded one-off commands.")


@dataclass(slots=True, kw_only=True)
class RunResult(CallResult):
    """Result of ``command.run`` and ``command.shell``."""

    cmd: list[str] = field(default_factory=list)
    failed: bool = False
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    start: str | None = None
    end: str | None = None
    duration: float = 0.0


def run(
    *cmd: str,
    creates: str | Path | None = None,
    unless: str | Sequence[str] | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    changed: bool = True,
    sudo: bool = False,
    timeout: float = 600,
    check: bool | None = None,
    ignore_errors: bool = False,
) -> RunResult:
    """Run a command unless a guard says it is already satisfied.

    Arguments are passed as separate positional values, so a lone string is
    kept as a single argument and is never split or run through a shell. With
    ``ignore_errors=True``, failures and start errors return a result with
    ``failed=True`` instead of failing the task.
    """
    ctx = current_context()
    return ctx.changed(
        _run(
            ctx,
            cmd,
            creates=creates,
            unless=unless,
            cwd=cwd,
            env=env,
            changed=changed,
            sudo=sudo,
            timeout=timeout,
            check=check,
            ignore_errors=ignore_errors,
        )
    )


def shell(
    cmd: str,
    *,
    shell: str | Path | None = None,
    creates: str | Path | None = None,
    unless: str | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    changed: bool = True,
    sudo: bool = False,
    timeout: float = 600,
    check: bool | None = None,
    ignore_errors: bool = False,
) -> RunResult:
    """Run a command string through a shell.

    Uses the shell from ``SHELL`` or the current user's passwd entry when
    ``shell`` is not specified. ``unless`` is also run through that shell.
    Other arguments match :func:`run`.
    """
    ctx = current_context()
    require_text(cmd, "shell command")
    if shell is not None:
        require_path(shell, "shell")
    executable = str(expand_path(shell, error=TaskFailed)) if shell is not None else _default_shell()
    unless_command = None
    if unless is not None:
        require_text(unless, "shell unless")
        unless_command = [executable, "-c", unless]
    return ctx.changed(
        _run(
            ctx,
            [executable, "-c", cmd],
            creates=creates,
            unless=unless_command,
            cwd=cwd,
            env=env,
            changed=changed,
            sudo=sudo,
            timeout=timeout,
            check=check,
            ignore_errors=ignore_errors,
        )
    )


def _run(
    ctx: TaskContext,
    cmd: Sequence[str],
    *,
    creates: str | Path | None,
    unless: str | Sequence[str] | None,
    cwd: str | Path | None,
    env: Mapping[str, str] | None,
    changed: bool,
    sudo: bool,
    timeout: float,
    check: bool | None,
    ignore_errors: bool,
) -> RunResult:
    require_collection(cmd, "cmd")
    require_bool(changed, "changed")
    require_bool(sudo, "sudo")
    require_bool(ignore_errors, "ignore_errors")
    if check is not None:
        require_bool(check, "check")
    if ignore_errors and check is True:
        raise TaskFailed("ignore_errors cannot be combined with check=True")
    require_timeout(timeout)
    unless_argv = None
    if unless is not None:
        unless_argv = normalize_strings(unless)
        require_collection(unless_argv, "unless")
        require_text(unless_argv[0], "unless")
    if creates is not None:
        require_path(creates, "creates path")
    if cwd is not None:
        require_path(cwd, "cwd")

    cwd_path = expand_path(cwd, error=TaskFailed) if cwd is not None else None
    cmd = list(cmd)
    if creates is not None:
        marker = expand_path(creates, error=TaskFailed)
        if cwd_path is not None and not marker.is_absolute():
            marker = cwd_path / marker
        if os.path.lexists(marker):
            return RunResult(changed=False, summary=f"skip {' '.join(cmd)}", cmd=cmd)

    if unless_argv is not None:
        probe = ctx.probe(*unless_argv, cwd=cwd_path, env=env, sudo=sudo, timeout=timeout)
        if probe.returncode == 0:
            return RunResult(changed=False, summary=f"skip {' '.join(cmd)}", cmd=cmd)

    if ctx.dry_run:
        return RunResult(changed=changed, summary=f"would run: {' '.join(cmd)}", cmd=cmd)

    if ignore_errors:
        check = False
    elif check is None:
        check = True

    with timed() as timing:
        process = ctx.run(
            *cmd,
            cwd=cwd_path,
            env=env,
            sudo=sudo,
            timeout=timeout,
            check=check,
        )
    return RunResult(
        changed=changed,
        summary=" ".join(cmd),
        cmd=cmd,
        failed=process.returncode != 0,
        returncode=process.returncode,
        stdout=process.stdout,
        stderr=process.stderr,
        start=timing.start_iso,
        end=timing.end_iso,
        duration=timing.duration,
    )


def _default_shell() -> str:
    configured = os.environ.get("SHELL")
    if configured:
        return configured
    try:
        return pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    except KeyError:
        return "/bin/sh"
