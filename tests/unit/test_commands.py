import subprocess

import pytest

from kitup import commands as command_module
from kitup.commands import CommandRunner, raise_for_status
from kitup.errors import TaskFailed
from kitup.privileges import PrivilegeManager

from .helpers import FakeSudo


class FakeProcess:
    def __init__(self, *, pid: int = 12345, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.pid = pid
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def communicate(self, input=None, timeout=None):
        return self.stdout, self.stderr


class TimeoutProcess:
    pid = 12345
    returncode = None

    def __init__(self) -> None:
        self._comm_count = 0

    def communicate(self, input=None, timeout=None):
        self._comm_count += 1
        if self._comm_count == 1:
            raise subprocess.TimeoutExpired(
                ["tool"],
                timeout,
                output="partial out",
                stderr="partial err",
            )
        self.returncode = -9
        return "tail out", "tail err"


class HangingDrainProcess:
    """Simulates a process whose descendant retains the pipes after a kill."""

    pid = 12345
    returncode = None
    stdin = None
    stdout = None
    stderr = None

    def __init__(self) -> None:
        self._comm_count = 0

    def communicate(self, input=None, timeout=None):
        self._comm_count += 1
        if self._comm_count == 1:
            raise subprocess.TimeoutExpired(
                ["tool"],
                timeout,
                output="partial out",
                stderr="partial err",
            )
        # Drain call: descendant holds pipes open, so this blocks forever.
        raise subprocess.TimeoutExpired(["tool"], timeout)


class FakePipe:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def patch_popen(monkeypatch, process):
    calls = []

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return calls


def patch_popen_raises(monkeypatch, error):
    def fake_popen(argv, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "Popen", fake_popen)


def test_command_captures_output_argv_and_process_group(monkeypatch):
    calls = patch_popen(monkeypatch, FakeProcess(stdout="hello"))
    runner = CommandRunner(PrivilegeManager())

    result = runner.run("tool")

    assert result.returncode == 0
    assert result.stdout == "hello"
    assert calls[0][1]["process_group"] == 0
    assert "start_new_session" not in calls[0][1]

    calls = patch_popen(monkeypatch, FakeProcess())
    runner.run("tool --flag")
    assert calls[0][0] == ["tool --flag"]


def test_varargs_keep_arguments_separate(monkeypatch):
    calls = patch_popen(monkeypatch, FakeProcess())
    runner = CommandRunner(PrivilegeManager())
    arguments = ["--flag", "value"]

    runner.run("tool", *arguments)

    assert calls[0][0] == ["tool", "--flag", "value"]


def test_empty_command_is_rejected(monkeypatch):
    calls = patch_popen(monkeypatch, FakeProcess())
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed, match="command must not be empty"):
        runner.run()

    assert calls == []


def test_nonzero_exit_raises_or_can_be_probed(monkeypatch):
    patch_popen(monkeypatch, FakeProcess(returncode=3, stderr="oops"))
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed) as exc:
        runner.run("tool")

    assert exc.value.command == ["tool"]
    assert "exit code 3" in exc.value.message
    assert exc.value.stderr == "oops"

    patch_popen(monkeypatch, FakeProcess(returncode=4))
    runner = CommandRunner(PrivilegeManager())

    result = runner.run("tool", check=False)

    assert result.returncode == 4


def test_unstartable_command_can_be_probed_or_checked(monkeypatch):
    patch_popen_raises(monkeypatch, FileNotFoundError(2, "No such file or directory", "missing"))
    runner = CommandRunner(PrivilegeManager())

    result = runner.run("missing", check=False)

    assert result.args == ["missing"]
    assert result.returncode == 127
    assert "could not run missing" in result.stderr

    patch_popen_raises(monkeypatch, FileNotFoundError(2, "No such file or directory", "missing"))
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed, match="could not run missing"):
        runner.run("missing")


def test_stdin_is_piped_to_the_process(monkeypatch):
    received = []

    class StdinProcess(FakeProcess):
        def communicate(self, input=None, timeout=None):
            received.append(input)
            return "", ""

    calls = patch_popen(monkeypatch, StdinProcess())
    runner = CommandRunner(PrivilegeManager())

    runner.run("tool", stdin="secret\n")

    assert calls[0][1]["stdin"] == subprocess.PIPE
    assert received == ["secret\n"]


def test_sudo_is_wrapped_and_checks_availability(monkeypatch):
    calls = patch_popen(monkeypatch, FakeProcess())
    sudo = FakeSudo()
    runner = CommandRunner(sudo)  # type: ignore[arg-type]

    runner.run("dnf5", "install", sudo=True)

    assert sudo.refresh_count == 0
    assert sudo.require_count == 1
    assert calls[0][0] == ["sudo", "-n", "--", "dnf5", "install"]


def test_timeout_kills_the_process_group(monkeypatch):
    process = TimeoutProcess()
    patch_popen(monkeypatch, process)
    killed = []
    monkeypatch.setattr(
        command_module,
        "_kill_process_group",
        lambda target: killed.append(target),
    )
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed, match="timed out") as exc:
        runner.run("tool", timeout=0.1)

    assert killed == [process]
    assert exc.value.stdout == "tail out"
    assert exc.value.stderr == "tail err"


def test_timeout_surfaces_kill_failure_in_message(monkeypatch):
    process = TimeoutProcess()
    patch_popen(monkeypatch, process)
    monkeypatch.setattr(
        command_module,
        "_kill_process_group",
        lambda target: PermissionError(1, "Operation not permitted"),
    )
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed, match="timed out") as exc:
        runner.run("tool", timeout=0.1)

    assert "cleanup: kill failed" in exc.value.message
    assert "Operation not permitted" in exc.value.message


def test_kill_process_group_returns_none_when_process_already_gone(monkeypatch):
    def raise_process_lookup(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(command_module.os, "killpg", raise_process_lookup)
    process = FakeProcess()
    result = command_module._kill_process_group(process)
    assert result is None


def test_kill_process_group_returns_error_on_permission_denied(monkeypatch):
    def raise_permission_error(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(command_module.os, "killpg", raise_permission_error)
    process = FakeProcess()
    result = command_module._kill_process_group(process)
    assert isinstance(result, PermissionError)


def test_drain_times_out_and_closes_pipes(monkeypatch):
    process = HangingDrainProcess()
    process.stdin = FakePipe()
    process.stdout = FakePipe()
    process.stderr = FakePipe()
    patch_popen(monkeypatch, process)
    monkeypatch.setattr(
        command_module,
        "_kill_process_group",
        lambda target: None,
    )
    runner = CommandRunner(PrivilegeManager())

    with pytest.raises(TaskFailed, match="timed out") as exc:
        runner.run("tool", timeout=0.1)

    # Drain timed out, pipes were closed, partial output from the first
    # communicate() call is used.
    assert process.stdin.closed
    assert process.stdout.closed
    assert process.stderr.closed
    assert exc.value.stdout == "partial out"
    assert exc.value.stderr == "partial err"


def test_drain_returns_empty_on_os_error():
    class OsErrorProcess(FakeProcess):
        def communicate(self, input=None, timeout=None):
            raise OSError("pipe broken")

    process = OsErrorProcess()
    result = command_module._drain(process, timeout=1.0)
    assert result == ("", "")


def test_raise_for_status_flattens_tuple_args():
    result = subprocess.CompletedProcess(("tool", "--flag"), 3, "out", "err")

    with pytest.raises(TaskFailed) as exc:
        raise_for_status(result)

    assert exc.value.command == ["tool", "--flag"]
