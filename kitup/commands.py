"""Low-level command execution."""

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Mapping
from typing import Final

from .errors import TaskFailed
from .output import Output
from .privileges import PrivilegeManager
from .utils.paths import expand_path
from .utils.validation import require_collection

_DRAIN_TIMEOUT: Final = 5.0


class CommandRunner:
    """Run argv-style commands with captured output and optional sudo."""

    def __init__(self, privileges: PrivilegeManager, *, output: Output | None = None) -> None:
        self.privileges = privileges
        self.output = output

    def run(
        self,
        *argv: str,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        sudo: bool = False,
        timeout: float = 600,
        check: bool = True,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run an argv-style command and return its completed process.

        Arguments are passed as separate positional values, so a lone string is
        kept as a single argument and is never split or run through a shell.
        When ``stdin`` is set, it is written to the command's standard input.
        Callers that use ``sudo=True`` must ensure credentials are valid. With
        ``check=False``, a command that cannot be started is returned with exit
        code 127 and the startup error in ``stderr``.
        """
        require_collection(argv, "command")
        command = list(argv)

        if sudo:
            self.privileges.require_available()
            command = self.privileges.wrap(command)

        command_env = None
        if env is not None:
            command_env = {**os.environ, **env}

        working_dir = None if cwd is None else expand_path(os.fspath(cwd), error=TaskFailed)

        started = time.monotonic()
        try:
            process = subprocess.Popen(
                command,
                cwd=working_dir,
                env=command_env,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                # A new process group lets timeouts kill the whole command tree,
                # while staying in the parent session so sudo can use its
                # controlling-terminal credential cache.
                process_group=0,
            )
        except OSError as exc:
            message = f"could not run {' '.join(command)}: {exc}"
            if check:
                raise TaskFailed(message, command=command) from exc
            self._report(command, started, 127, "", message)
            return subprocess.CompletedProcess(command, 127, "", message)

        try:
            stdout, stderr = process.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            kill_error = _kill_process_group(process)
            tail_out, tail_err = _drain(process, timeout=_DRAIN_TIMEOUT)
            stdout = tail_out or _text(exc.stdout)
            stderr = tail_err or _text(exc.stderr)
            self._report(command, started, process.returncode or -1, stdout, stderr)
            message = f"command timed out after {timeout:g}s: {' '.join(command)}"
            if kill_error is not None:
                message += f" (cleanup: kill failed: {kill_error})"
            raise TaskFailed(
                message,
                command=command,
                stdout=stdout,
                stderr=stderr,
            ) from exc

        self._report(command, started, process.returncode, stdout, stderr)

        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        if check:
            raise_for_status(result)
        return result

    def _report(self, command: list[str], started: float, returncode: int, stdout: str, stderr: str) -> None:
        if self.output is not None and self.output.verbose:
            self.output.command(
                command,
                time.monotonic() - started,
                returncode,
                stdout,
                stderr,
            )


def raise_for_status(result: subprocess.CompletedProcess[str]) -> None:
    """Raise ``TaskFailed`` when a completed command failed."""
    if result.returncode == 0:
        return
    command = list(result.args) if isinstance(result.args, (list, tuple)) else [result.args]
    raise TaskFailed(
        f"command failed with exit code {result.returncode}",
        command=command,
        stdout=result.stdout,
        stderr=result.stderr,
    )


def _kill_process_group(process: subprocess.Popen[str]) -> OSError | None:
    """Kill the command and any children in its process group.

    Returns ``None`` on success or when the process is already gone.
    Returns the ``OSError`` when the kill fails for any other reason.
    """
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as exc:
        return exc
    return None


def _drain(process: subprocess.Popen[str], *, timeout: float) -> tuple[str, str]:
    """Collect remaining output after a kill, bounded by ``timeout``.

    A descendant that inherited the pipes and survived the kill would
    otherwise block ``communicate()`` indefinitely. On drain timeout the
    pipes are closed and empty strings are returned.
    """
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _close_pipes(process)
        return "", ""
    except OSError, ValueError:
        return "", ""
    return stdout or "", stderr or ""


def _close_pipes(process: subprocess.Popen[str]) -> None:
    """Close the process's stdin/stdout/stderr pipes."""
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value
