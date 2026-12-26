"""Integration tests for real systemd unit management."""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from .helpers import run, run_kitup, sudo, systemctl, write_bundle

pytestmark = pytest.mark.integration


@pytest.fixture
def unit(tmp_path: Path) -> Iterator[str]:
    name = f"kitup-integration-{uuid.uuid4().hex[:8]}.service"
    unit_path = Path("/etc/systemd/system") / name
    staged = tmp_path / name
    staged.write_text(
        "[Unit]\n"
        "Description=kitup integration test\n"
        "\n"
        "[Service]\n"
        "ExecStart=/bin/sleep 300\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n",
        encoding="utf-8",
    )
    run(sudo("install", "-m", "0644", str(staged), str(unit_path)))

    yield name

    run(sudo("systemctl", "disable", "--now", name), check=False)
    run(sudo("rm", "-f", str(unit_path)), check=False)
    run(sudo("systemctl", "daemon-reload"), check=False)


def test_enable_start_and_disable_stop(tmp_path: Path, unit: str) -> None:
    start_root = write_bundle(
        tmp_path / "start",
        "systemd_start",
        f"""
        from kitup.modules import systemd

        @task("reload, enable, and start unit")
        def enable_and_start():
            systemd.daemon_reload()
            systemd.unit({unit!r}, enabled=True, state="started")
        """,
    )
    assert run_kitup("apply", start_root) == 0
    assert systemctl("is-enabled", unit).stdout.strip() == "enabled"
    assert systemctl("is-active", unit).stdout.strip() == "active"

    stop_root = write_bundle(
        tmp_path / "stop",
        "systemd_stop",
        f"""
        from kitup.modules import systemd

        @task("disable and stop unit")
        def disable_and_stop():
            systemd.unit({unit!r}, enabled=False, state="stopped")
        """,
    )
    assert run_kitup("apply", stop_root) == 0
    assert systemctl("is-enabled", unit).stdout.strip() == "disabled"
    assert systemctl("is-active", unit).stdout.strip() != "active"


def test_missing_unit_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = write_bundle(
        tmp_path / "missing",
        "systemd_missing",
        """
        from kitup.modules import systemd

        @task("enable a missing unit")
        def enable_missing():
            systemd.unit("kitup-no-such-unit.service", enabled=True)
        """,
    )
    assert run_kitup("apply", root) == 1
    captured = capsys.readouterr()
    assert "systemd unit not found: kitup-no-such-unit.service" in captured.out + captured.err
