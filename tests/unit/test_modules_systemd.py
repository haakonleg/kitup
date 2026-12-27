import pytest

from kitup.errors import TaskFailed
from kitup.modules import systemd

from .helpers import FakeCommandRunner, FakeSudo, argvs, call_data, make_context, response

_SHOW_PROPERTIES = ["-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState", "-p", "LoadError", "-p", "Type"]


def show_argv(unit, scope="system"):
    base = ["systemctl"] if scope == "system" else ["systemctl", "--user"]
    return [*base, "show", unit, *_SHOW_PROPERTIES]


def show(load="loaded", active="inactive", unit_file="disabled", load_error="", unit_type="simple"):
    """Script a ``systemctl show`` answer."""
    return response(
        0,
        f"LoadState={load}\nActiveState={active}\nUnitFileState={unit_file}\nLoadError={load_error}\nType={unit_type}\n",
    )


def test_unit_noop_enable_start_and_idempotency(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(unit_file="enabled", active="active")]
    ctx = make_context(tmp_path, command=command)

    systemd.unit("sshd.service", enabled=True, state="started")

    assert argvs(command) == [show_argv("sshd.service")]
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [show(), response(0), response(0), show(unit_file="enabled", active="active")]
    ctx = make_context(tmp_path, command=command)

    first = systemd.unit("sshd.service", enabled=True, state="started")

    assert first.changed is True
    assert isinstance(first, systemd.UnitResult)
    assert argvs(command) == [
        show_argv("sshd.service"),
        ["systemctl", "enable", "sshd.service"],
        ["systemctl", "start", "sshd.service"],
        show_argv("sshd.service"),
    ]
    assert command.calls[1][1]["sudo"] is True
    assert command.calls[2][1]["sudo"] is True
    assert ctx.changes[0].action == "systemd.unit"

    command.responses = [show(unit_file="enabled", active="active")]
    second = systemd.unit("sshd.service", enabled=True, state="started")

    assert argvs(command)[4:] == [show_argv("sshd.service")]
    assert second.changed is False
    assert isinstance(second, systemd.UnitResult)
    assert second.summary == "ensure sshd.service is enabled and started"


def test_disable_and_stop(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        show(unit_file="enabled", active="active"),
        response(0),
        response(0),
        show(unit_file="disabled", active="inactive"),
    ]
    make_context(tmp_path, command=command)

    systemd.unit("sshd.service", enabled=False, state="stopped")

    assert command.calls[1][0] == ["systemctl", "disable", "sshd.service"]
    assert command.calls[2][0] == ["systemctl", "stop", "sshd.service"]


def test_user_scope_uses_user_commands_and_refuses_root(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(), response(0), response(0), show(unit_file="enabled", active="active")]
    make_context(tmp_path, command=command)

    systemd.unit("app.service", enabled=True, state="started", scope="user")

    assert command.calls[0][0] == show_argv("app.service", scope="user")
    assert command.calls[1][0] == ["systemctl", "--user", "enable", "app.service"]
    assert command.calls[1][1]["sudo"] is False
    assert command.calls[2][0] == ["systemctl", "--user", "start", "app.service"]

    make_context(tmp_path, sudo=FakeSudo(is_root=True))

    with pytest.raises(TaskFailed, match="cannot run as root"):
        systemd.unit("app.service", state="started", scope="user")


def test_invalid_arguments_are_rejected(tmp_path):
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="invalid systemd scope"):
        systemd.unit("app.service", state="started", scope="session")
    with pytest.raises(TaskFailed, match="invalid systemd state"):
        systemd.unit("app.service", state="sleeping")
    with pytest.raises(TaskFailed, match="invalid systemd state"):
        systemd.unit("app.service", state="running")
    with pytest.raises(TaskFailed, match="systemd unit must not be empty"):
        systemd.unit("  ")
    with pytest.raises(TaskFailed, match="requires enabled or state"):
        systemd.unit("app.service")
    with pytest.raises(TaskFailed, match="systemd enabled must be a boolean"):
        systemd.unit("app.service", enabled="yes")  # type: ignore[arg-type]
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        systemd.unit("--now", enabled=True)


def test_dry_run_does_not_enable_or_start(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show()]
    make_context(tmp_path, dry_run=True, command=command)

    result = systemd.unit("sshd.service", enabled=True, state="started")

    assert argvs(command) == [show_argv("sshd.service")]
    assert result.changed is True
    assert isinstance(result, systemd.UnitResult)
    assert result.action == "systemd.unit"
    assert result.summary == "enabled sshd.service; started sshd.service"
    assert call_data(result) == {
        "unit": "sshd.service",
        "scope": "system",
        "actions": ["enable", "start"],
    }


def test_enable_verification_failure_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(), response(0), show(unit_file="disabled")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"sshd\.service did not become enabled: UnitFileState=disabled"):
        systemd.unit("sshd.service", enabled=True)


def test_start_verification_failure_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(), response(0), show(active="failed")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"sshd\.service did not become active: ActiveState=failed"):
        systemd.unit("sshd.service", state="started")


def test_stop_verification_failure_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(active="active"), response(0), show(active="active")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"sshd\.service did not become inactive: ActiveState=active"):
        systemd.unit("sshd.service", state="stopped")


def test_disable_on_a_static_unit_fails_verification(tmp_path):
    # systemctl disable exits 0 on a static unit without changing anything,
    # so the read-back surfaces the unachievable desired state.
    command = FakeCommandRunner()
    command.responses = [
        show(unit_file="static", active="active"),
        response(0),
        response(0),
        show(unit_file="static", active="inactive"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"sshd\.service did not become disabled: UnitFileState=static"):
        systemd.unit("sshd.service", enabled=False, state="stopped")


def test_oneshot_start_trusts_the_exit_status(tmp_path):
    # A oneshot start job reports the exec outcome through its exit status,
    # and a completed oneshot legitimately ends inactive, so ActiveState is
    # not re-checked after start.
    command = FakeCommandRunner()
    command.responses = [
        show(active="inactive", unit_type="oneshot"),
        response(0),
        show(active="inactive", unit_type="oneshot"),
    ]
    ctx = make_context(tmp_path, command=command)

    result = systemd.unit("backup.service", state="started")

    assert result.changed is True
    assert argvs(command) == [
        show_argv("backup.service"),
        ["systemctl", "start", "backup.service"],
        show_argv("backup.service"),
    ]
    assert len(ctx.changes) == 1


def test_daemon_reload_dry_run_and_real_change(tmp_path):
    command = FakeCommandRunner()
    make_context(tmp_path, dry_run=True, command=command)

    result = systemd.daemon_reload()

    assert argvs(command) == []
    assert result.changed is True
    assert isinstance(result, systemd.DaemonReloadResult)
    assert result.action == "systemd.daemon_reload"
    assert result.summary == "would reload systemd (system)"
    assert call_data(result) == {"scope": "system"}

    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)

    result = systemd.daemon_reload()

    assert command.calls[0][0] == ["systemctl", "daemon-reload"]
    assert len(ctx.changes) == 1
    assert isinstance(result, systemd.DaemonReloadResult)
    assert ctx.changes[0].action == "systemd.daemon_reload"
    assert call_data(ctx.changes[0]) == {"scope": "system"}


@pytest.mark.parametrize(
    "kwargs",
    [{"enabled": True}, {"enabled": False}, {"state": "started"}, {"state": "stopped"}],
    ids=["enable", "disable", "start", "stop"],
)
def test_missing_unit_raises(tmp_path, kwargs):
    command = FakeCommandRunner()
    command.responses = [
        show(load="not-found", unit_file="", load_error='org.freedesktop.systemd1.NoSuchUnit "Unit x not found."')
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"systemd unit not found: sshd\.service"):
        systemd.unit("sshd.service", **kwargs)


def test_missing_unit_raises_in_dry_run(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(load="not-found", unit_file="")]
    make_context(tmp_path, dry_run=True, command=command)

    with pytest.raises(TaskFailed, match=r"systemd unit not found: sshd\.service"):
        systemd.unit("sshd.service", enabled=True)

    assert argvs(command) == [show_argv("sshd.service")]


def test_unit_load_error_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [show(load="error", load_error="Failed to parse unit file")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"could not load systemd unit sshd\.service: Failed to parse unit file"):
        systemd.unit("sshd.service", enabled=True)

    # a LoadError on an otherwise loaded unit also raises
    command = FakeCommandRunner()
    command.responses = [show(load_error="Unit is bound to a non-existent device")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"could not load systemd unit sshd\.service"):
        systemd.unit("sshd.service", state="started")


def test_show_probe_failure_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1, stderr="Failed to connect to bus\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"could not inspect systemd unit sshd\.service"):
        systemd.unit("sshd.service", enabled=True)


def test_unparseable_show_output_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "garbage without properties\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match=r"could not parse systemctl show output"):
        systemd.unit("sshd.service", enabled=True)
