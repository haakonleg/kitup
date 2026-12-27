import json
import stat

import pytest

from kitup.errors import TaskFailed
from kitup.modules import podman
from kitup.modules.podman.common import CONFIG_HASH_LABEL, config_hash, container_command, option_args
from kitup.modules.podman.containers import ContainerResult
from kitup.modules.podman.images import BuildResult, ImageResult, TagResult
from kitup.modules.podman.quadlet import QuadletResult
from kitup.modules.podman.registries import LoginResult, LogoutResult, RegistryResult
from kitup.modules.podman.units import GenerateSystemdResult
from kitup.registry import Bundle

from .helpers import (
    FakeCommandRunner,
    FakeSudo,
    argvs,
    call_data,
    make_context,
    response,
)

PODMAN = "/usr/bin/podman"
IMAGE = "localhost/example:latest"
IMAGE_ID = "sha256:0123456789abcdef"
CONTAINER = "example"
REGISTRY = "registry.example.com"
UNIT = "[Unit]\nDescription=test\n\n[Service]\nExecStart=/usr/bin/podman start example\n"


@pytest.fixture(autouse=True)
def podman_available(monkeypatch):
    monkeypatch.setattr(
        "kitup.utils.executables.shutil.which",
        lambda name: PODMAN if name == "podman" else None,
    )


def missing_container():
    return response(1)


def missing_image():
    return response(1)


def image_id_response(image_id=IMAGE_ID):
    return response(0, f"{image_id}\n")


def desired_digest(*, image_id=IMAGE_ID, command=None, options=None, stop_timeout=None):
    return config_hash(
        image_id=image_id,
        command=container_command(command),
        option_tokens=option_args(options),
        stop_timeout=stop_timeout,
    )


def labels_response(digest):
    return response(0, json.dumps({CONFIG_HASH_LABEL: digest}) + "\n")


def context(tmp_path, *, dry_run=False, command=None, sudo=None):
    return make_context(
        tmp_path,
        dry_run=dry_run,
        command=command or FakeCommandRunner(),
        sudo=sudo or FakeSudo(),
    )


def bundle_context(tmp_path, *, command=None):
    bundle_dir = tmp_path / "bundles" / "base"
    (bundle_dir / "files").mkdir(parents=True)
    bundle = Bundle("base", path=bundle_dir)
    bundle.task("Task")(lambda: None)
    ctx = context(tmp_path, command=command)
    ctx.begin_task(bundle.tasks[0])
    return ctx, bundle_dir


def test_image_present_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1), response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE)
    assert argvs(command) == [
        [PODMAN, "image", "exists", IMAGE],
        [PODMAN, "pull", IMAGE],
    ]
    assert call_data(ctx.changes[0]) == {"image": IMAGE, "source": None}
    assert ctx.changes[0].action == "podman.image"

    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE)
    assert argvs(command) == [[PODMAN, "image", "exists", IMAGE]]
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, pull="always")
    assert argvs(command) == [[PODMAN, "pull", IMAGE]]
    assert len(ctx.changes) == 1


def test_image_pull_never_fails_when_missing(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1)]
    context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="not present locally"):
        podman.image(IMAGE, pull="never")


def test_image_platform_adds_flag(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1), response(0)]
    context(tmp_path, command=command)

    podman.image(IMAGE, platform="linux/arm64")

    assert argvs(command)[1] == [
        PODMAN,
        "pull",
        "--platform",
        "linux/arm64",
        IMAGE,
    ]


def test_image_absent_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0), response(1)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, state="absent")
    assert argvs(command) == [
        [PODMAN, "image", "exists", IMAGE],
        [PODMAN, "rmi", IMAGE],
        [PODMAN, "image", "exists", IMAGE],
    ]
    assert call_data(ctx.changes[0]) == {"image": IMAGE, "source": None}
    assert ctx.changes[0].action == "podman.image"

    command = FakeCommandRunner()
    command.responses = [response(1)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, state="absent")
    assert argvs(command) == [[PODMAN, "image", "exists", IMAGE]]
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(0), response(0), response(1)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, state="absent", force=True)
    assert argvs(command)[1] == [PODMAN, "rmi", "--force", IMAGE]

    command = FakeCommandRunner()
    command.responses = [response(0), response(0), response(0)]
    ctx = context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="still present after removal"):
        podman.image(IMAGE, state="absent")


def test_image_exists_storage_error_is_reported(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(125, stderr="storage error")]
    context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not check image"):
        podman.image(IMAGE)


def test_image_source_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1), response(0), response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, source="oci-archive:/tmp/pull.tar")
    assert argvs(command) == [
        [PODMAN, "image", "exists", IMAGE],
        [PODMAN, "pull", "oci-archive:/tmp/pull.tar"],
        [PODMAN, "image", "exists", IMAGE],
    ]
    assert call_data(ctx.changes[0]) == {
        "image": IMAGE,
        "source": "oci-archive:/tmp/pull.tar",
    }

    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, source="oci-archive:/tmp/pull.tar")
    assert argvs(command) == [[PODMAN, "image", "exists", IMAGE]]
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(0), response(0)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, source="oci-archive:/tmp/pull.tar", pull="always")
    assert argvs(command) == [
        [PODMAN, "pull", "oci-archive:/tmp/pull.tar"],
        [PODMAN, "image", "exists", IMAGE],
    ]

    command = FakeCommandRunner()
    command.responses = [response(0), response(0), response(1)]
    ctx = context(tmp_path, command=command)
    podman.image(IMAGE, source="oci-archive:/tmp/pull.tar", state="absent")
    assert argvs(command) == [
        [PODMAN, "image", "exists", IMAGE],
        [PODMAN, "rmi", IMAGE],
        [PODMAN, "image", "exists", IMAGE],
    ]
    assert call_data(ctx.changes[0]) == {"image": IMAGE, "source": None}
    assert ctx.changes[0].action == "podman.image"

    command = FakeCommandRunner()
    command.responses = [response(1), response(0), response(1)]
    ctx = context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="missing after pull"):
        podman.image(IMAGE, source="oci-archive:/tmp/pull.tar")


def test_image_rejects_invalid_arguments(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="name must be a local image name"):
        podman.image("oci-archive:/tmp/pull.tar")
    with pytest.raises(TaskFailed, match="source must be a transport-qualified"):
        podman.image(IMAGE, source="localhost/other:latest")
    with pytest.raises(TaskFailed, match="invalid image state"):
        podman.image(IMAGE, state="invalid")
    with pytest.raises(TaskFailed, match="invalid image pull policy"):
        podman.image(IMAGE, pull="newer")
    with pytest.raises(TaskFailed, match="image force must be a boolean"):
        podman.image(IMAGE, force="yes")
    with pytest.raises(TaskFailed, match="image name must not be empty"):
        podman.image("  ")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.image("--help")


def test_build_scenarios(tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()

    command = FakeCommandRunner()
    command.responses = [response(1), response(0), response(0)]
    ctx = context(tmp_path, command=command)
    podman.build(build_dir, tag=IMAGE)
    assert argvs(command)[1] == [PODMAN, "build", "-t", IMAGE, str(build_dir)]
    assert call_data(ctx.changes[0]) == {
        "image": IMAGE,
        "context": str(build_dir),
    }
    assert isinstance(ctx.changes[0], BuildResult)
    assert ctx.changes[0].action == "podman.build"

    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = context(tmp_path, command=command)
    podman.build(build_dir, tag=IMAGE)
    assert argvs(command) == [[PODMAN, "image", "exists", IMAGE]]
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(0), response(0)]
    ctx = context(tmp_path, command=command)
    podman.build(build_dir, tag=IMAGE, force=True)
    assert argvs(command)[0] == [PODMAN, "build", "-t", IMAGE, str(build_dir)]

    containerfile = tmp_path / "Containerfile"
    containerfile.write_text("FROM scratch\n")
    command = FakeCommandRunner()
    command.responses = [response(1), response(0), response(0)]
    context(tmp_path, command=command)

    podman.build(
        build_dir,
        tag=IMAGE,
        containerfile=containerfile,
        build_args={"MESSAGE": "kitup", "COUNT": 2, "ENABLED": True},
        pull=True,
        no_cache=True,
    )

    assert argvs(command)[1] == [
        PODMAN,
        "build",
        "-t",
        IMAGE,
        "-f",
        str(containerfile),
        "--build-arg",
        "MESSAGE=kitup",
        "--build-arg",
        "COUNT=2",
        "--build-arg",
        "ENABLED=true",
        "--pull=always",
        "--no-cache",
        str(build_dir),
    ]


def test_build_resolves_bundle_relative_paths(tmp_path):
    command = FakeCommandRunner()
    _ctx, bundle_dir = bundle_context(tmp_path, command=command)
    bare = bundle_dir / "files" / "container"
    bare.mkdir()
    command.responses = [response(1), response(0), response(0)]
    podman.build("container", tag=IMAGE)
    assert argvs(command)[1] == [PODMAN, "build", "-t", IMAGE, str(bare)]

    nested = bundle_dir / "nested" / "container"
    nested.mkdir(parents=True)
    command.responses = [response(1), response(0), response(0)]
    podman.build("nested/container", tag=IMAGE)
    assert argvs(command)[4] == [PODMAN, "build", "-t", IMAGE, str(nested)]

    containerfile = bundle_dir / "files" / "Containerfile"
    containerfile.write_text("FROM scratch\n")
    command.responses = [response(1), response(0), response(0)]
    podman.build("container", tag=IMAGE, containerfile="Containerfile")
    assert argvs(command)[7] == [
        PODMAN,
        "build",
        "-t",
        IMAGE,
        "-f",
        str(containerfile),
        str(bare),
    ]

    command.responses = [response(1), response(0), response(0)]
    podman.build(".", tag=IMAGE)
    assert argvs(command)[10] == [PODMAN, "build", "-t", IMAGE, str(bundle_dir)]


def test_build_rejects_invalid_arguments(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="cannot resolve relative source path"):
        podman.build("container", tag=IMAGE)

    missing = tmp_path / "missing"
    with pytest.raises(TaskFailed, match="not a directory"):
        podman.build(missing, tag=IMAGE)

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    with pytest.raises(TaskFailed, match="not a regular file"):
        podman.build(build_dir, tag=IMAGE, containerfile=tmp_path / "missing")
    with pytest.raises(TaskFailed, match="invalid build argument name"):
        podman.build(build_dir, tag=IMAGE, build_args={"bad-name": "value"})
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.build(build_dir, tag="--help")


def test_tag_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        image_id_response("sha256:source"),
        missing_image(),
        response(0),
        image_id_response("sha256:other"),
        response(0),
    ]
    ctx = context(tmp_path, command=command)
    podman.tag(IMAGE, ["localhost/one:latest", "localhost/two:latest"])
    assert argvs(command) == [
        [PODMAN, "image", "inspect", "--format", "{{.Id}}", IMAGE],
        [PODMAN, "image", "exists", "localhost/one:latest"],
        [PODMAN, "image", "exists", "localhost/two:latest"],
        [PODMAN, "image", "inspect", "--format", "{{.Id}}", "localhost/two:latest"],
        [PODMAN, "tag", IMAGE, "localhost/one:latest", "localhost/two:latest"],
    ]
    assert call_data(ctx.changes[0]) == {
        "source": IMAGE,
        "targets": ["localhost/one:latest", "localhost/two:latest"],
    }
    assert isinstance(ctx.changes[0], TagResult)
    assert ctx.changes[0].action == "podman.tag"

    command = FakeCommandRunner()
    command.responses = [
        image_id_response("sha256:source"),
        response(0),
        image_id_response("sha256:source"),
    ]
    ctx = context(tmp_path, command=command)
    podman.tag(IMAGE, ["localhost/one:latest", "localhost/one:latest"])
    assert len(command.calls) == 3
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(1)]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect image"):
        podman.tag(IMAGE, "localhost/target:latest")

    command = FakeCommandRunner()
    command.responses = [image_id_response("sha256:source"), response(0), response(125, stderr="storage error")]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect image"):
        podman.tag(IMAGE, "localhost/target:latest")

    # An operational error from the existence probe raises, not reads as missing.
    command = FakeCommandRunner()
    command.responses = [image_id_response("sha256:source"), response(125, stderr="storage error")]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not check image"):
        podman.tag(IMAGE, "localhost/target:latest")


def test_container_started_scenarios(tmp_path):
    # Missing container: create (stamped with the config hash) then start.
    command = FakeCommandRunner()
    command.responses = [
        missing_container(),
        image_id_response(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert argvs(command) == [
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "image", "inspect", "--format", "{{.Id}}", IMAGE],
        [PODMAN, "create", "--name", CONTAINER, f"--label={CONFIG_HASH_LABEL}={desired_digest()}", IMAGE],
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
        [PODMAN, "start", CONTAINER],
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
    ]
    assert [change.summary for change in ctx.changes] == [
        f"create container {CONTAINER}; start container {CONTAINER}",
    ]
    assert isinstance(ctx.changes[0], ContainerResult)
    assert ctx.changes[0].action == "podman.container"
    assert ctx.changes[0].actions == ["create", "start"]

    # Existing stopped container without an image: start it, no drift check.
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "exited\n"), response(0), response(0), response(0, "running\n")]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="started")
    assert argvs(command)[2] == [PODMAN, "start", CONTAINER]
    assert len(ctx.changes) == 1

    # Already running: no-op.
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n")]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="started")
    assert len(command.calls) == 2
    assert ctx.changes == []


def test_container_present_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [missing_container(), image_id_response(), response(0), response(0), response(0, "created\n")]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="present", image=IMAGE)
    assert [change.summary for change in ctx.changes] == [f"create container {CONTAINER}"]
    assert argvs(command)[2] == [
        PODMAN,
        "create",
        "--name",
        CONTAINER,
        f"--label={CONFIG_HASH_LABEL}={desired_digest()}",
        IMAGE,
    ]

    # Existing container with a matching config hash: no-op.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "created\n"),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="present", image=IMAGE)
    assert ctx.changes == []
    assert len(command.calls) == 5


def test_container_stopped_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), response(0), response(0), response(0, "exited\n")]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="stopped", stop_timeout=5)
    assert argvs(command)[2] == [PODMAN, "stop", "--time=5", CONTAINER]
    assert len(ctx.changes) == 1

    command = FakeCommandRunner()
    command.responses = [missing_container()]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="stopped")
    assert ctx.changes == []

    # An operational error from the existence probe raises, not reads as missing.
    command = FakeCommandRunner()
    command.responses = [response(125, stderr="storage error")]
    ctx = context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not check container"):
        podman.container(CONTAINER, state="stopped")


def test_container_absent_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "exited\n"), response(0), missing_container()]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="absent")
    assert argvs(command)[2] == [PODMAN, "rm", "--force", CONTAINER]
    assert len(ctx.changes) == 1

    command = FakeCommandRunner()
    command.responses = [missing_container()]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="absent")
    assert ctx.changes == []


def test_container_recreate_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE, recreate=True)
    assert [change.summary for change in ctx.changes] == [
        f"remove container {CONTAINER}; create container {CONTAINER}; start container {CONTAINER}",
    ]
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert argvs(command)[5] == [
        PODMAN,
        "create",
        "--name",
        CONTAINER,
        f"--label={CONFIG_HASH_LABEL}={desired_digest()}",
        IMAGE,
    ]

    ctx = context(tmp_path)
    with pytest.raises(TaskFailed, match="recreate is only supported"):
        podman.container(CONTAINER, state="stopped", image=IMAGE, recreate=True)
    with pytest.raises(TaskFailed, match="recreate is only supported"):
        podman.container(CONTAINER, state="absent", image=IMAGE, recreate=True)
    with pytest.raises(TaskFailed, match="image is required when recreate"):
        podman.container(CONTAINER, recreate=True)


def test_container_options_and_command_encoding(tmp_path):
    command = FakeCommandRunner()
    command.responses = [missing_container(), image_id_response(), response(0), response(0), response(0, "created\n")]
    context(tmp_path, command=command)

    options = {
        "publish": "8080:80",
        "env": ["FOO=bar", "BAZ=qux"],
        "label": {"app": "web"},
        "read_only": True,
        "rm": False,
        "stop_timeout": 10,
    }
    podman.container(
        CONTAINER,
        state="present",
        image=IMAGE,
        command="sh -c 'echo hello world'",
        options=options,
    )

    digest = desired_digest(command="sh -c 'echo hello world'", options=options)
    assert argvs(command)[2] == [
        PODMAN,
        "create",
        "--name",
        CONTAINER,
        "--publish=8080:80",
        "--env=FOO=bar",
        "--env=BAZ=qux",
        "--label=app=web",
        "--read-only",
        "--rm=false",
        "--stop-timeout=10",
        f"--label={CONFIG_HASH_LABEL}={digest}",
        IMAGE,
        "sh",
        "-c",
        "echo hello world",
    ]

    # Sequence commands are preserved verbatim.
    command = FakeCommandRunner()
    command.responses = [missing_container(), image_id_response(), response(0), response(0), response(0, "created\n")]
    context(tmp_path, command=command)
    podman.container(CONTAINER, state="present", image=IMAGE, command=["/init", "exit"])
    assert argvs(command)[2][-2:] == ["/init", "exit"]
    assert f"--label={CONFIG_HASH_LABEL}={desired_digest(command=['/init', 'exit'])}" in argvs(command)[2]


def test_container_inspect_failures(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "paused\n")]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="paused"):
        podman.container(CONTAINER)

    command = FakeCommandRunner()
    command.responses = [response(0), response(125, stderr="storage error")]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect container"):
        podman.container(CONTAINER, image=IMAGE)

    # An operational error from the existence probe itself is reported.
    command = FakeCommandRunner()
    command.responses = [response(125, stderr="storage error")]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not check container"):
        podman.container(CONTAINER, image=IMAGE)


def test_container_verification_failures_are_reported(tmp_path):
    create = FakeCommandRunner()
    create.responses = [missing_container(), image_id_response(), response(0), missing_container()]
    with pytest.raises(TaskFailed, match="missing after create"):
        context(tmp_path, command=create)
        podman.container(CONTAINER, image=IMAGE)

    start = FakeCommandRunner()
    start.responses = [
        missing_container(),
        image_id_response(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "created\n"),
    ]
    with pytest.raises(TaskFailed, match="not running after start"):
        context(tmp_path, command=start)
        podman.container(CONTAINER, image=IMAGE)

    stop = FakeCommandRunner()
    stop.responses = [
        response(0),
        response(0, "running\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    with pytest.raises(TaskFailed, match="did not stop"):
        context(tmp_path, command=stop)
        podman.container(CONTAINER, state="stopped")

    remove = FakeCommandRunner()
    remove.responses = [response(0), response(0, "exited\n"), response(0), response(0), response(0, "exited\n")]
    with pytest.raises(TaskFailed, match="still present after removal"):
        context(tmp_path, command=remove)
        podman.container(CONTAINER, state="absent")

    command = FakeCommandRunner()
    command.responses = [
        missing_container(),
        image_id_response(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "exited\n"),
    ]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match=r"not running after start.*one-shot"):
        podman.container(CONTAINER, image=IMAGE)

    command = FakeCommandRunner()
    command.responses = [
        missing_container(),
        image_id_response(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        missing_container(),
    ]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="missing after start"):
        podman.container(CONTAINER, image=IMAGE)


def test_container_drift_recreates_on_config_change(tmp_path):
    # A changed command invalidates the stamped hash.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE, command=["/init", "serve"])
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert argvs(command)[7] == [
        PODMAN,
        "create",
        "--name",
        CONTAINER,
        f"--label={CONFIG_HASH_LABEL}={desired_digest(command=['/init', 'serve'])}",
        IMAGE,
        "/init",
        "serve",
    ]

    # Changed options invalidate the stamped hash.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="present", image=IMAGE, options={"env": ["FOO=bar"]})
    assert ctx.changes[0].actions == ["remove", "create"]
    assert f"--label={CONFIG_HASH_LABEL}={desired_digest(options={'env': ['FOO=bar']})}" in argvs(command)[7]


def test_container_drift_recreates_on_image_repoint(tmp_path):
    # The tag now resolves to a different image ID than the stamped hash.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response("sha256:newimageid"),
        response(0),
        labels_response(desired_digest(image_id="sha256:oldimageid")),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert f"--label={CONFIG_HASH_LABEL}={desired_digest(image_id='sha256:newimageid')}" in argvs(command)[7]


def test_container_matching_hash_skips_recreate(tmp_path):
    # Running container with unchanged config: only the drift probes run.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes == []
    assert len(command.calls) == 5

    # Stopped container with unchanged config: started without recreating.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "exited\n"),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes[0].actions == ["start"]
    assert argvs(command)[5] == [PODMAN, "start", CONTAINER]


def test_container_unmanaged_container_is_adopted(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        response(0, "null\n"),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert any(f"no {CONFIG_HASH_LABEL} label" in note for note in ctx.notes)
    assert f"--label={CONFIG_HASH_LABEL}={desired_digest()}" in argvs(command)[7]


def test_container_recreate_forces_despite_matching_hash(tmp_path):
    # The force path never consults the stored label.
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        image_id_response(),
        response(0),
        missing_container(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE, recreate=True)
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert all("{{json .Config.Labels}}" not in argv for argv in argvs(command))


def test_container_dry_run_reports_drift_without_mutating(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        response(0),
        image_id_response(),
        response(0),
        labels_response(desired_digest(command=["/other"])),
    ]
    ctx = context(tmp_path, dry_run=True, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert argvs(command) == [
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
        [PODMAN, "image", "exists", IMAGE],
        [PODMAN, "image", "inspect", "--format", "{{.Id}}", IMAGE],
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{json .Config.Labels}}", CONTAINER],
    ]


def test_container_dry_run_matching_hash_records_no_change(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(0),
        response(0, "running\n"),
        response(0),
        image_id_response(),
        response(0),
        labels_response(desired_digest()),
    ]
    ctx = context(tmp_path, dry_run=True, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes == []
    assert len(command.calls) == 6


def test_container_unresolvable_image_fails_before_mutation(tmp_path):
    # Drift path: the image is resolved before any removal.
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), missing_image()]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect image"):
        podman.container(CONTAINER, image=IMAGE)
    assert argvs(command) == [
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
        [PODMAN, "image", "inspect", "--format", "{{.Id}}", IMAGE],
    ]

    # Force path: same fail-fast before the removal.
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), missing_image()]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect image"):
        podman.container(CONTAINER, image=IMAGE, recreate=True)
    assert len(command.calls) == 3

    # Fresh create: fails before the create command.
    command = FakeCommandRunner()
    command.responses = [missing_container(), missing_image()]
    context(tmp_path, command=command)
    with pytest.raises(TaskFailed, match="could not inspect image"):
        podman.container(CONTAINER, image=IMAGE)
    assert len(command.calls) == 2


def test_container_dry_run_unresolvable_image_degrades_to_note(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), missing_image()]
    ctx = context(tmp_path, dry_run=True, command=command)
    podman.container(CONTAINER, image=IMAGE)
    assert ctx.changes[0].actions == ["remove", "create", "start"]
    assert any("cannot verify drift" in note for note in ctx.notes)
    assert argvs(command) == [
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
        [PODMAN, "image", "exists", IMAGE],
    ]


def test_container_rejects_reserved_hash_label(tmp_path):
    context(tmp_path)
    with pytest.raises(TaskFailed, match="reserved label"):
        podman.container(CONTAINER, image=IMAGE, options={"label": {CONFIG_HASH_LABEL: "abc"}})
    with pytest.raises(TaskFailed, match="reserved label"):
        podman.container(CONTAINER, image=IMAGE, options={"label": f"{CONFIG_HASH_LABEL}=abc"})


def test_container_run_twice_converges(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        # First run: create and start.
        missing_container(),
        image_id_response(),
        response(0),
        response(0),
        response(0, "created\n"),
        response(0),
        response(0),
        response(0, "running\n"),
        # Second run: existence and status probes, memoized image ID, matching label.
        response(0),
        response(0, "running\n"),
        response(0),
        labels_response(desired_digest()),
    ]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, image=IMAGE)
    podman.container(CONTAINER, image=IMAGE)
    assert len(ctx.changes) == 1
    assert len(command.calls) == 12


def test_container_without_image_skips_drift_check(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "created\n")]
    ctx = context(tmp_path, command=command)
    podman.container(CONTAINER, state="present", options={"env": ["A=1"]})
    assert ctx.changes == []
    assert len(command.calls) == 2


def test_container_stopped_and_absent_skip_drift_check(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), response(0), response(0), response(0, "exited\n")]
    context(tmp_path, command=command)
    podman.container(CONTAINER, state="stopped", image=IMAGE, options={"env": ["A=1"]})
    assert argvs(command) == [
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
        [PODMAN, "stop", CONTAINER],
        [PODMAN, "container", "exists", CONTAINER],
        [PODMAN, "container", "inspect", "--format", "{{.State.Status}}", CONTAINER],
    ]

    command = FakeCommandRunner()
    command.responses = [response(0), response(0, "running\n"), response(0), missing_container()]
    context(tmp_path, command=command)
    podman.container(CONTAINER, state="absent", image=IMAGE)
    assert argvs(command)[2] == [PODMAN, "rm", "--force", CONTAINER]
    assert len(command.calls) == 4


def test_config_hash_stability():
    base = config_hash(
        image_id="sha256:a",
        command=["/init"],
        option_tokens=["--env=A=1", "--publish=80:80"],
        stop_timeout=10,
    )
    # Token order does not affect the digest.
    assert (
        config_hash(
            image_id="sha256:a",
            command=["/init"],
            option_tokens=["--publish=80:80", "--env=A=1"],
            stop_timeout=10,
        )
        == base
    )
    # Option mapping order does not affect the digest.
    assert (
        desired_digest(
            image_id="sha256:a",
            command=["/init"],
            options={"publish": "80:80", "env": ["A=1"]},
            stop_timeout=10,
        )
        == base
    )
    assert (
        desired_digest(
            image_id="sha256:a",
            command=["/init"],
            options={"env": ["A=1"], "publish": "80:80"},
            stop_timeout=10,
        )
        == base
    )
    # Underscore and dash key spellings encode identically.
    assert desired_digest(options={"read_only": True}) == desired_digest(options={"read-only": True})
    # Sequence order is hash-neutral.
    assert desired_digest(options={"env": ["A=1", "B=2"]}) == desired_digest(options={"env": ["B=2", "A=1"]})
    # Any real change alters the digest.
    assert (
        config_hash(
            image_id="sha256:b",
            command=["/init"],
            option_tokens=["--env=A=1", "--publish=80:80"],
            stop_timeout=10,
        )
        != base
    )
    assert (
        config_hash(
            image_id="sha256:a",
            command=["/init", "serve"],
            option_tokens=["--env=A=1", "--publish=80:80"],
            stop_timeout=10,
        )
        != base
    )
    assert (
        config_hash(
            image_id="sha256:a",
            command=["/init"],
            option_tokens=["--env=A=2", "--publish=80:80"],
            stop_timeout=10,
        )
        != base
    )
    assert (
        config_hash(
            image_id="sha256:a",
            command=["/init"],
            option_tokens=["--env=A=1", "--publish=80:80"],
            stop_timeout=None,
        )
        != base
    )


def test_registry_write_scenarios(tmp_path):
    target = tmp_path / "registries.conf.d" / "example.conf"
    target.parent.mkdir()
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))

    podman.registry(
        "example",
        location="docker.io",
        prefix="mirror.example.com",
        insecure=True,
        blocked=False,
        mirrors=["mirror.example.com", "mirror.example.com"],
        path=target,
    )
    assert target.read_text() == (
        "# Managed by kitup.\n"
        "[[registry]]\n"
        'location = "docker.io"\n'
        'prefix = "mirror.example.com"\n'
        "insecure = true\n"
        "blocked = false\n"
        "\n"
        "[[registry.mirror]]\n"
        'location = "mirror.example.com"\n'
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert call_data(ctx.changes[0]) == {
        "path": str(target),
        "registry": "example",
    }
    assert isinstance(ctx.changes[0], RegistryResult)
    assert ctx.changes[0].action == "podman.registry"

    target = tmp_path / "example.conf"
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))
    podman.registry("example", location="docker.io", path=target)
    podman.registry("example", location="docker.io", path=target)
    assert len(ctx.changes) == 1
    assert ctx.calls[-1].summary == f"ensure registry example in {target}"
    assert "prefix =" not in target.read_text()

    podman.registry("example", location="quay.io", path=target)
    assert len(ctx.changes) == 2
    assert 'location = "quay.io"' in target.read_text()


def test_registry_absent_scenarios(tmp_path):
    target = tmp_path / "example.conf"
    target.write_text("old\n")
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))

    result = podman.registry("example", state="absent", path=target)
    assert not target.exists()
    assert len(ctx.changes) == 1
    assert result.action == "podman.registry"

    result = podman.registry("example", state="absent", path=target)
    assert len(ctx.changes) == 1
    assert result.action == "podman.registry"
    assert ctx.calls[-1].summary == f"ensure registry example is absent from {target}"

    target = tmp_path / "dir.conf"
    target.mkdir()
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))
    with pytest.raises(TaskFailed, match="path is a directory"):
        podman.registry("example", state="absent", path=target)
    assert target.is_dir()


def test_registry_user_scope_uses_user_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    directory = tmp_path / ".config" / "containers" / "registries.conf.d"
    directory.mkdir(parents=True)
    ctx = context(tmp_path)

    podman.registry("example", location="docker.io", scope="user")

    assert (directory / "example.conf").exists()
    assert ctx.sudo.refresh_count == 0


def test_login_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1), response(0)]
    ctx = context(tmp_path, command=command)
    podman.login(REGISTRY, username="kitup", password="secret")
    assert argvs(command)[1] == [
        PODMAN,
        "login",
        "--username=kitup",
        "--password-stdin",
        REGISTRY,
    ]
    assert command.calls[1][1]["stdin"] == "secret\n"
    assert call_data(ctx.changes[0]) == {
        "registry": REGISTRY,
        "username": "kitup",
    }
    assert isinstance(ctx.changes[0], LoginResult)
    assert ctx.changes[0].action == "podman.login"

    command = FakeCommandRunner()
    command.responses = [response(0, "kitup\n")]
    ctx = context(tmp_path, command=command)
    podman.login(REGISTRY, username="kitup", password="secret")
    assert len(command.calls) == 1
    assert ctx.changes == []

    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = context(tmp_path, command=command)
    podman.login(REGISTRY, username="kitup", password="secret", force=True)
    assert argvs(command) == [[PODMAN, "login", "--username=kitup", "--password-stdin", REGISTRY]]

    authfile = tmp_path / "auth.json"
    command = FakeCommandRunner()
    command.responses = [response(1), response(0)]
    ctx = context(tmp_path, command=command)
    podman.login(
        REGISTRY,
        username="kitup",
        password="secret",
        authfile=authfile,
        tls_verify=False,
    )
    assert argvs(command)[1] == [
        PODMAN,
        "login",
        "--username=kitup",
        "--password-stdin",
        f"--authfile={authfile}",
        "--tls-verify=false",
        REGISTRY,
    ]


def test_logout_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "kitup\n"), response(0)]
    ctx = context(tmp_path, command=command)
    podman.logout(REGISTRY)
    assert argvs(command)[1] == [PODMAN, "logout", REGISTRY]
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], LogoutResult)
    assert ctx.changes[0].action == "podman.logout"

    command = FakeCommandRunner()
    command.responses = [response(1)]
    ctx = context(tmp_path, command=command)
    podman.logout(REGISTRY)
    assert ctx.changes == []


def test_generate_systemd_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, UNIT), response(0, UNIT)]
    ctx = context(tmp_path, command=command, sudo=FakeSudo(is_root=True))

    podman.generate_systemd(CONTAINER, dest=tmp_path)
    target = tmp_path / f"container-{CONTAINER}.service"
    assert target.read_text() == UNIT
    assert argvs(command) == [[PODMAN, "generate", "systemd", "--name", "--no-header", CONTAINER]]
    assert call_data(ctx.changes[0]) == {
        "path": str(target),
        "container": CONTAINER,
    }
    assert isinstance(ctx.changes[0], GenerateSystemdResult)
    assert ctx.changes[0].action == "podman.generate_systemd"

    podman.generate_systemd(CONTAINER, dest=tmp_path)
    assert len(ctx.changes) == 1
    assert ctx.calls[-1].summary == f"ensure systemd unit for {CONTAINER} in {target}"


def test_generate_systemd_flags(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, UNIT)]
    context(tmp_path, command=command, sudo=FakeSudo(is_root=True))

    podman.generate_systemd(
        CONTAINER,
        dest=tmp_path,
        new=True,
        restart_policy="always",
        restart_sec=5,
        start_timeout=10,
        stop_timeout=20,
        container_prefix="svc",
        separator=".",
        env={"FOO": "bar", "COUNT": 2},
        wants=["network-online.target"],
        requires="network.target",
        after=["network.target"],
    )

    assert argvs(command)[0] == [
        PODMAN,
        "generate",
        "systemd",
        "--name",
        "--new",
        "--no-header",
        "--restart-policy=always",
        "--restart-sec=5",
        "--start-timeout=10",
        "--stop-timeout=20",
        "--container-prefix=svc",
        "--separator=.",
        "--env=FOO=bar",
        "--env=COUNT=2",
        "--wants=network-online.target",
        "--requires=network.target",
        "--after=network.target",
        CONTAINER,
    ]
    assert (tmp_path / f"svc.{CONTAINER}.service").exists()


def test_generate_systemd_failure_is_reported(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1, stderr="boom")]
    context(tmp_path, command=command, sudo=FakeSudo(is_root=True))

    with pytest.raises(TaskFailed, match="could not generate systemd unit"):
        podman.generate_systemd(CONTAINER, dest=tmp_path)


def test_quadlet_scenarios(tmp_path):
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))

    podman.quadlet(
        CONTAINER,
        image=IMAGE,
        dest=tmp_path,
        command=["/init", "serve"],
        stop_timeout=10,
        options={"publish": "8080:80", "env": ["FOO=bar"]},
        extra_options={"Volume": ["/srv/data:/data", "/srv/cache:/cache"]},
    )
    target = tmp_path / f"{CONTAINER}.container"
    assert target.read_text() == (
        "[Unit]\n"
        f"Description=kitup managed container {CONTAINER}\n"
        "\n"
        "[Container]\n"
        f"ContainerName={CONTAINER}\n"
        f"Image={IMAGE}\n"
        "Exec=/init serve\n"
        "StopTimeout=10\n"
        "PodmanArgs=--publish=8080:80\n"
        "PodmanArgs=--env=FOO=bar\n"
        "Volume=/srv/data:/data\n"
        "Volume=/srv/cache:/cache\n"
        "\n"
        "[Service]\n"
        "Restart=always\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    assert call_data(ctx.changes[0]) == {
        "path": str(target),
        "container": CONTAINER,
    }
    assert isinstance(ctx.changes[0], QuadletResult)
    assert ctx.changes[0].action == "podman.quadlet"

    # A command string is emitted verbatim.
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, command="/init exit")
    assert "Exec=/init exit\n" in target.read_text()

    # An empty install target omits the [Install] section.
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, install_target="")
    assert "[Install]" not in target.read_text()

    # Repeated runs are idempotent.
    ctx = context(tmp_path, sudo=FakeSudo(is_root=True))
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path)
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path)
    assert len(ctx.changes) == 1
    assert ctx.calls[-1].summary == f"ensure quadlet {CONTAINER} in {target}"


def test_scope_validation(tmp_path):
    context(tmp_path)
    for call in (
        lambda: podman.registry("example", location="docker.io", scope="session"),
        lambda: podman.generate_systemd(CONTAINER, scope="session"),
        lambda: podman.quadlet(CONTAINER, image=IMAGE, scope="session"),
    ):
        with pytest.raises(TaskFailed, match="invalid podman scope"):
            call()

    context(tmp_path, sudo=FakeSudo(is_root=True))
    for call in (
        lambda: podman.registry("example", location="docker.io", scope="user"),
        lambda: podman.generate_systemd(CONTAINER, scope="user"),
        lambda: podman.quadlet(CONTAINER, image=IMAGE, scope="user"),
    ):
        with pytest.raises(TaskFailed, match="cannot run as root"):
            call()


def test_invalid_arguments_are_rejected(tmp_path):
    context(tmp_path, sudo=FakeSudo(is_root=True))

    with pytest.raises(TaskFailed, match="invalid registry name"):
        podman.registry("../escape", location="docker.io")
    with pytest.raises(TaskFailed, match="location is required"):
        podman.registry("example")
    with pytest.raises(TaskFailed, match="invalid registry state"):
        podman.registry("example", state="invalid")

    with pytest.raises(TaskFailed, match="username must not be empty"):
        podman.login(REGISTRY, username=" ", password="secret")
    with pytest.raises(TaskFailed, match="password must not be empty"):
        podman.login(REGISTRY, username="kitup", password=" ")
    with pytest.raises(TaskFailed, match="must not contain newlines"):
        podman.login(REGISTRY, username="kitup", password="secret\nmore")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.login("--help", username="kitup", password="secret")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.logout("--help")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.tag("--help", ["other"])
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.tag(IMAGE, ["--help"])
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        podman.generate_systemd("--help", dest=tmp_path)

    with pytest.raises(TaskFailed, match="invalid systemd restart policy"):
        podman.generate_systemd(CONTAINER, dest=tmp_path, restart_policy="sometimes")
    with pytest.raises(TaskFailed, match="non-negative integer"):
        podman.generate_systemd(CONTAINER, dest=tmp_path, restart_sec=-1)
    with pytest.raises(TaskFailed, match="invalid systemd wants"):
        podman.generate_systemd(CONTAINER, dest=tmp_path, wants=["bad unit"])
    with pytest.raises(TaskFailed, match="invalid environment variable name"):
        podman.generate_systemd(CONTAINER, dest=tmp_path, env={"bad-key": "value"})

    for command in ("", "   "):
        with pytest.raises(TaskFailed, match="quadlet command must not be empty"):
            podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, command=command)
    with pytest.raises(TaskFailed, match="options must be a mapping"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, options=["--rm"])
    with pytest.raises(TaskFailed, match="managed by kitup"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, extra_options={"Image": "other"})
    with pytest.raises(TaskFailed, match="must be a string or a sequence"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, extra_options={"Volume": 1})
    with pytest.raises(TaskFailed, match="must contain strings"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, extra_options={"Volume": [1]})

    # S4 regression: reject line breaks in all quadlet values to prevent
    # systemd unit-file directive injection.
    with pytest.raises(TaskFailed, match="container image must not contain line breaks"):
        podman.quadlet(CONTAINER, image="foo\nExecStart=/bin/sh", dest=tmp_path)
    with pytest.raises(TaskFailed, match="quadlet command must not contain line breaks"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, command="/init\nExecStartPost=/bin/sh")
    with pytest.raises(TaskFailed, match="quadlet command must not contain line breaks"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, command=["/init", "arg\nInjected=1"])
    with pytest.raises(TaskFailed, match="quadlet option must not contain line breaks"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, options={"env": "FOO=bar\nInjected=1"})
    with pytest.raises(TaskFailed, match="quadlet option Volume must not contain line breaks"):
        podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path, extra_options={"Volume": "/data\nInjected=1"})

    with pytest.raises(TaskFailed, match="image sudo must be a boolean"):
        podman.image(IMAGE, sudo="yes")
    with pytest.raises(TaskFailed, match="timeout must be a positive number"):
        podman.image(IMAGE, timeout=0)
    with pytest.raises(TaskFailed, match="container sudo must be a boolean"):
        podman.container(CONTAINER, sudo="yes")
    with pytest.raises(TaskFailed, match="timeout must be a positive number"):
        podman.container(CONTAINER, timeout=0)
    with pytest.raises(TaskFailed, match="build sudo must be a boolean"):
        podman.build(tmp_path, tag=IMAGE, sudo="yes")
    with pytest.raises(TaskFailed, match="timeout must be a positive number"):
        podman.build(tmp_path, tag=IMAGE, timeout=0)
    with pytest.raises(TaskFailed, match="tag sudo must be a boolean"):
        podman.tag(IMAGE, "other", sudo="yes")
    with pytest.raises(TaskFailed, match="registry sudo must be a boolean"):
        podman.login(REGISTRY, username="u", password="p", sudo="yes")
    with pytest.raises(TaskFailed, match="registry sudo must be a boolean"):
        podman.logout(REGISTRY, sudo="yes")

    assert not (tmp_path / f"{CONTAINER}.container").exists()


def test_missing_podman_binary_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("kitup.utils.executables.shutil.which", lambda name: None)
    context(tmp_path)

    with pytest.raises(TaskFailed, match="podman is required"):
        podman.image(IMAGE)
    with pytest.raises(TaskFailed, match="podman is required"):
        podman.container(CONTAINER, image=IMAGE)
    with pytest.raises(TaskFailed, match="podman is required"):
        podman.login(REGISTRY, username="kitup", password="secret")
    with pytest.raises(TaskFailed, match="podman is required"):
        podman.generate_systemd(CONTAINER, dest=tmp_path)

    context(tmp_path, sudo=FakeSudo(is_root=True))

    podman.registry("example", location="docker.io", path=tmp_path / "example.conf")
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path)

    assert (tmp_path / "example.conf").exists()
    assert (tmp_path / f"{CONTAINER}.container").exists()


def test_dry_run_does_not_write_files(tmp_path):
    ctx = context(tmp_path, dry_run=True, sudo=FakeSudo(is_root=True))

    podman.registry("example", location="docker.io", path=tmp_path / "example.conf")
    podman.quadlet(CONTAINER, image=IMAGE, dest=tmp_path)

    assert not (tmp_path / "example.conf").exists()
    assert not (tmp_path / f"{CONTAINER}.container").exists()
    assert len(ctx.changes) == 2

    ctx = context(tmp_path, dry_run=True, sudo=FakeSudo(is_root=True))
    missing = tmp_path / "missing"

    podman.registry("example", location="docker.io", path=missing / "example.conf")
    podman.quadlet(CONTAINER, image=IMAGE, dest=missing)

    assert not missing.exists()
    assert len(ctx.changes) == 2
    assert all(change.changed for change in ctx.changes)


def test_dry_run_does_not_mutate_containers(tmp_path):
    command = FakeCommandRunner()
    command.responses = [missing_container()]
    ctx = context(tmp_path, dry_run=True, command=command)

    podman.container(CONTAINER, image=IMAGE)

    assert argvs(command) == [[PODMAN, "container", "exists", CONTAINER]]
    assert len(ctx.changes) == 1
    assert ctx.changes[0].actions == ["create", "start"]


def test_image_results_have_a_typed_schema_across_branches(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1), response(0)]
    context(tmp_path, command=command)
    pulled = podman.image(IMAGE)

    command = FakeCommandRunner()
    command.responses = [response(0)]
    context(tmp_path, command=command)
    kept = podman.image(IMAGE)

    command = FakeCommandRunner()
    command.responses = [response(0), response(0), response(1)]
    context(tmp_path, command=command)
    removed = podman.image(IMAGE, state="absent")

    command = FakeCommandRunner()
    command.responses = [response(1)]
    context(tmp_path, command=command)
    already_absent = podman.image(IMAGE, state="absent")

    assert pulled.source is None
    assert removed.source is None
    for result in (pulled, kept, removed, already_absent):
        assert isinstance(result, ImageResult)
        assert result.action == "podman.image"
