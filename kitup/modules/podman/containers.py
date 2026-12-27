"""Podman container lifecycle management."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from ...context import TaskContext, current_context
from ...errors import TaskFailed
from ...results import CallResult
from ...utils.validation import (
    require_bool,
    require_non_negative_int,
    require_state,
    require_text,
    require_timeout,
)
from .common import (
    CONFIG_HASH_LABEL,
    CONTAINER_STATES,
    CONTAINER_STATUSES,
    ContainerState,
    PodmanOption,
    config_hash,
    container_command,
    container_labels,
    container_status,
    image_id,
    image_id_or_none,
    option_args,
    podman,
    require_object_name,
    require_unreserved_labels,
)


@dataclass(slots=True, kw_only=True)
class ContainerResult(CallResult):
    """Result of ``podman.container``."""

    container: str = ""
    image: str | None = None
    actions: list[str] = field(default_factory=list)


def container(
    name: str,
    *,
    state: ContainerState = "started",
    image: str | None = None,
    command: str | Sequence[str] | None = None,
    options: Mapping[str, PodmanOption] | None = None,
    recreate: bool = False,
    stop_timeout: int | None = None,
    timeout: float = 600,
    sudo: bool = False,
) -> ContainerResult:
    """Ensure a container is created, started, stopped, or absent.

    With ``image`` given, config drift recreates an existing container
    (tracked by the ``io.kitup.hash`` label); ``recreate=True`` forces it.
    ``state="started"`` verifies the container is running after start.
    """
    ctx = current_context()
    require_object_name(name, "container name")
    require_state(state, "container", CONTAINER_STATES)
    require_bool(recreate, "container recreate")
    require_bool(sudo, "container sudo")
    require_timeout(timeout)
    if stop_timeout is not None:
        require_non_negative_int(stop_timeout, "container stop_timeout")
    if recreate and state not in ("present", "started"):
        raise TaskFailed("recreate is only supported when state is 'present' or 'started'")
    if recreate and image is None:
        raise TaskFailed("container image is required when recreate is True")
    if image is not None:
        require_text(image, "container image")

    option_tokens = option_args(options)
    require_unreserved_labels(option_tokens)
    command_argv = container_command(command)

    podman_command = podman(ctx)
    status = container_status(ctx, podman_command, name, sudo=sudo)
    if status == "paused":
        raise TaskFailed(f"container is paused and cannot be managed: {name}")
    if status is not None and status not in CONTAINER_STATUSES:
        raise TaskFailed(f"unexpected container status for {name}: {status!r}")

    # Decide on recreation before mutating, so a missing image fails before removal.
    must_recreate = False
    if status is not None and state in ("present", "started") and image is not None:
        must_recreate = recreate
        if not ctx.dry_run or not recreate:
            desired_id = _desired_image_id(ctx, podman_command, image, sudo=sudo)
            if desired_id is None:
                # Dry-run only: real runs raise for a missing image.
                ctx.note(f"cannot verify drift of container {name}: image {image} is not present locally")
                must_recreate = True
            elif not recreate:
                digest = config_hash(
                    image_id=desired_id,
                    command=command_argv,
                    option_tokens=option_tokens,
                    stop_timeout=stop_timeout,
                )
                must_recreate = _config_drifted(ctx, podman_command, name, digest, sudo=sudo)

    actions: list[str] = []
    if must_recreate:
        actions.append("remove")
        if not ctx.dry_run:
            _remove_container(ctx, podman_command, name, timeout=timeout, sudo=sudo)
        status = None

    if status is None:
        if state in ("present", "started"):
            if image is None:
                raise TaskFailed(f"container image is required to create {name}")
            actions.append("create")
            if not ctx.dry_run:
                _create_container(
                    ctx,
                    podman_command,
                    name,
                    image,
                    command=command_argv,
                    option_tokens=option_tokens,
                    stop_timeout=stop_timeout,
                    timeout=timeout,
                    sudo=sudo,
                )
            if state == "started":
                actions.append("start")
                if not ctx.dry_run:
                    _start_container(ctx, podman_command, name, timeout=timeout, sudo=sudo)
    elif state == "started":
        if status != "running":
            actions.append("start")
            if not ctx.dry_run:
                _start_container(ctx, podman_command, name, timeout=timeout, sudo=sudo)
    elif state == "stopped":
        if status == "running":
            actions.append("stop")
            if not ctx.dry_run:
                _stop_container(
                    ctx,
                    podman_command,
                    name,
                    stop_timeout=stop_timeout,
                    timeout=timeout,
                    sudo=sudo,
                )
    elif state == "absent":
        actions.append("remove")
        if not ctx.dry_run:
            _remove_container(ctx, podman_command, name, timeout=timeout, sudo=sudo)

    summary = "; ".join(f"{action} container {name}" for action in actions)
    return ctx.changed(
        ContainerResult(
            changed=bool(actions),
            summary=summary or f"ensure container {name} is {state}",
            container=name,
            image=image,
            actions=actions,
        )
    )


def _desired_image_id(ctx: TaskContext, podman_command: str, image: str, *, sudo: bool) -> str | None:
    """Resolve the local image ID, or ``None`` in dry-run when it is missing."""
    key = f"podman:image-id:{image}:{sudo}"
    if ctx.dry_run:
        return ctx.memo(key, lambda: image_id_or_none(ctx, podman_command, image, sudo=sudo))
    return ctx.memo(key, lambda: image_id(ctx, podman_command, image, sudo=sudo))


def _config_digest(
    ctx: TaskContext,
    podman_command: str,
    image: str,
    command_argv: list[str],
    option_tokens: list[str],
    stop_timeout: int | None,
    *,
    sudo: bool,
) -> str:
    """Return the desired config hash, failing when the image is not local."""
    desired_id = _desired_image_id(ctx, podman_command, image, sudo=sudo)
    if desired_id is None:
        # Unreachable outside dry-run, where creates never happen.
        raise TaskFailed(f"image is not present locally: {image}")
    return config_hash(
        image_id=desired_id,
        command=command_argv,
        option_tokens=option_tokens,
        stop_timeout=stop_timeout,
    )


def _config_drifted(ctx: TaskContext, podman_command: str, name: str, digest: str, *, sudo: bool) -> bool:
    """Return whether the stored hash differs; a missing label counts as drift."""
    stored = container_labels(ctx, podman_command, name, sudo=sudo).get(CONFIG_HASH_LABEL)
    if stored is None:
        ctx.note(f"container {name} has no {CONFIG_HASH_LABEL} label; recreating to adopt it")
        return True
    return stored != digest


def _run_and_verify(
    ctx: TaskContext,
    podman_command: str,
    name: str,
    arguments: list[str],
    *,
    timeout: float,
    sudo: bool,
    verify: Callable[[str | None], str | None],
) -> None:
    """Run a command and raise the error ``verify`` returns for the resulting status."""
    ctx.run(*arguments, timeout=timeout, sudo=sudo)
    message = verify(container_status(ctx, podman_command, name, sudo=sudo))
    if message is not None:
        raise TaskFailed(message)


def _create_container(
    ctx: TaskContext,
    podman_command: str,
    name: str,
    image: str,
    *,
    command: list[str],
    option_tokens: list[str],
    stop_timeout: int | None,
    timeout: float,
    sudo: bool,
) -> None:
    digest = _config_digest(ctx, podman_command, image, command, option_tokens, stop_timeout, sudo=sudo)
    arguments = [podman_command, "create", "--name", name]
    if stop_timeout is not None:
        arguments.append(f"--stop-timeout={stop_timeout}")
    arguments.extend(option_tokens)
    arguments.append(f"--label={CONFIG_HASH_LABEL}={digest}")
    arguments.append(image)
    arguments.extend(command)
    _run_and_verify(
        ctx,
        podman_command,
        name,
        arguments,
        timeout=timeout,
        sudo=sudo,
        verify=lambda status: None if status is not None else f"container is missing after create: {name}",
    )


def _start_container(ctx: TaskContext, podman_command: str, name: str, *, timeout: float, sudo: bool) -> None:
    def verify(status: str | None) -> str | None:
        if status is None:
            return f"container is missing after start: {name}"
        if status != "running":
            return (
                f"container is not running after start: {name} (status: {status}); "
                "if this is a one-shot container, use state='present'"
            )
        return None

    _run_and_verify(
        ctx, podman_command, name, [podman_command, "start", name], timeout=timeout, sudo=sudo, verify=verify
    )


def _stop_container(
    ctx: TaskContext, podman_command: str, name: str, *, stop_timeout: int | None, timeout: float, sudo: bool
) -> None:
    arguments = [podman_command, "stop"]
    if stop_timeout is not None:
        arguments.append(f"--time={stop_timeout}")
    arguments.append(name)
    _run_and_verify(
        ctx,
        podman_command,
        name,
        arguments,
        timeout=timeout,
        sudo=sudo,
        verify=lambda status: f"container did not stop: {name}" if status == "running" else None,
    )


def _remove_container(ctx: TaskContext, podman_command: str, name: str, *, timeout: float, sudo: bool) -> None:
    _run_and_verify(
        ctx,
        podman_command,
        name,
        [podman_command, "rm", "--force", name],
        timeout=timeout,
        sudo=sudo,
        verify=lambda status: f"container is still present after removal: {name}" if status is not None else None,
    )
