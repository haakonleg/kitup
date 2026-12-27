"""Podman registry drop-ins and registry authentication."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ...context import TaskContext, current_context
from ...errors import TaskFailed
from ...results import CallResult
from ...utils import file_actions
from ...utils.paths import expand_path
from ...utils.toml import toml_string
from ...utils.validation import (
    State,
    normalize_mode,
    normalize_strings,
    require_bool,
    require_no_leading_dash,
    require_path,
    require_scope,
    require_state,
    require_text,
    require_texts,
    unique_strings,
)
from .common import (
    default_dir,
    podman,
    require_object_name,
)


@dataclass(slots=True, kw_only=True)
class RegistryResult(CallResult):
    """Result of ``podman.registry``."""

    path: str = ""
    registry: str = ""


def registry(
    name: str,
    *,
    state: State = "present",
    location: str | None = None,
    prefix: str | None = None,
    insecure: bool = False,
    blocked: bool = False,
    mirrors: str | Iterable[str] = (),
    scope: str = "system",
    path: str | Path | None = None,
    mode: int | str | None = 0o644,
) -> RegistryResult:
    """Ensure a ``registries.conf.d`` drop-in exists or is absent.

    The parent directory must already exist in a real run; create it with
    :func:`kitup.modules.files.directory` first.
    """
    ctx = current_context()
    require_scope(scope, "podman", is_root=ctx.sudo.is_root)
    require_state(state, "registry")
    require_object_name(name, "registry name")
    require_bool(insecure, "registry insecure")
    require_bool(blocked, "registry blocked")
    mode = normalize_mode(mode)

    sudo = scope == "system"
    target = _registry_path(name, scope=scope, path=path)
    if state == "absent":
        info = file_actions.stat(ctx, target, sudo=sudo)
        outcome = file_actions.remove(
            ctx,
            target,
            info,
            force=False,
            sudo=sudo,
            summary=f"remove registry {name} from {target}",
            unchanged_summary=f"ensure registry {name} is absent from {target}",
            allow_directory=False,
        )
        return ctx.changed(
            RegistryResult(changed=outcome.changed, summary=outcome.summary, path=str(target), registry=name)
        )

    if location is None or not location.strip():
        raise TaskFailed("registry location is required when state is present")
    if prefix is not None:
        require_text(prefix, "registry prefix")
    wanted_mirrors = unique_strings(normalize_strings(mirrors))
    require_texts(wanted_mirrors, "registry mirror")

    content = _registry_document(
        location,
        prefix=prefix,
        insecure=insecure,
        blocked=blocked,
        mirrors=wanted_mirrors,
    )
    outcome = file_actions.apply_bytes(
        ctx,
        target,
        content.encode(),
        mode=mode,
        owner=None,
        group=None,
        summary=f"write registry {name} to {target}",
        unchanged_summary=f"ensure registry {name} in {target}",
        sudo=sudo,
    )
    return ctx.changed(
        RegistryResult(changed=outcome.changed, summary=outcome.summary, path=str(target), registry=name)
    )


@dataclass(slots=True, kw_only=True)
class LoginResult(CallResult):
    """Result of ``podman.login``."""

    registry: str = ""
    username: str = ""


def login(
    registry: str,
    *,
    username: str,
    password: str,
    authfile: str | Path | None = None,
    tls_verify: bool | None = None,
    force: bool = False,
    sudo: bool = False,
) -> LoginResult:
    """Log in to a container registry using a password from stdin."""
    ctx = current_context()
    require_text(registry, "registry")
    require_no_leading_dash(registry, "registry")
    require_text(username, "registry username")
    require_text(password, "registry password")
    if any(character in password for character in ("\n", "\r", "\0")):
        raise TaskFailed("registry password must not contain newlines or null bytes")
    authfile_args = _authfile_args(authfile)
    if tls_verify is not None:
        require_bool(tls_verify, "registry tls_verify")
    require_bool(force, "registry force")
    require_bool(sudo, "registry sudo")

    podman_command = podman(ctx)
    if not force and _login_status(ctx, podman_command, registry, authfile_args=authfile_args, sudo=sudo) == username:
        return ctx.changed(
            LoginResult(
                changed=False,
                summary=f"ensure login to {registry} as {username}",
                registry=registry,
                username=username,
            )
        )

    call = LoginResult(changed=True, summary=f"login to {registry} as {username}", registry=registry, username=username)
    if ctx.dry_run:
        return ctx.changed(call)
    command = [podman_command, "login", f"--username={username}", "--password-stdin", *authfile_args]
    if tls_verify is not None:
        command.append(f"--tls-verify={'true' if tls_verify else 'false'}")
    command.append(registry)
    ctx.run(*command, stdin=f"{password}\n", sudo=sudo)
    return ctx.changed(call)


@dataclass(slots=True, kw_only=True)
class LogoutResult(CallResult):
    """Result of ``podman.logout``."""

    registry: str = ""


def logout(registry: str, *, authfile: str | Path | None = None, sudo: bool = False) -> LogoutResult:
    """Log out of a container registry."""
    ctx = current_context()
    require_text(registry, "registry")
    require_no_leading_dash(registry, "registry")
    authfile_args = _authfile_args(authfile)
    require_bool(sudo, "registry sudo")

    podman_command = podman(ctx)
    if _login_status(ctx, podman_command, registry, authfile_args=authfile_args, sudo=sudo) is None:
        return ctx.changed(LogoutResult(changed=False, summary=f"ensure logout from {registry}", registry=registry))

    call = LogoutResult(changed=True, summary=f"logout from {registry}", registry=registry)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(podman_command, "logout", *authfile_args, registry, sudo=sudo)
    return ctx.changed(call)


def _registry_path(name: str, *, scope: str, path: str | Path | None) -> Path:
    if path is None:
        directory = default_dir(
            scope,
            "/etc/containers/registries.conf.d",
            Path(".config/containers/registries.conf.d"),
        )
        return directory / f"{name}.conf"
    target = expand_path(path, error=TaskFailed)
    if not str(target).endswith(".conf"):
        target = Path(f"{target}.conf")
    return target


def _registry_document(
    location: str, *, prefix: str | None, insecure: bool, blocked: bool, mirrors: Sequence[str]
) -> str:
    lines = [
        "# Managed by kitup.",
        "[[registry]]",
        f"location = {toml_string(location)}",
    ]
    if prefix is not None:
        lines.append(f"prefix = {toml_string(prefix)}")
    lines.append(f"insecure = {'true' if insecure else 'false'}")
    lines.append(f"blocked = {'true' if blocked else 'false'}")
    for mirror in mirrors:
        lines.extend(["", "[[registry.mirror]]", f"location = {toml_string(mirror)}"])
    return "\n".join(lines) + "\n"


def _authfile_args(authfile: str | Path | None) -> list[str]:
    """Validate and encode the ``--authfile`` option."""
    if authfile is None:
        return []
    require_path(authfile, "registry authfile")
    return [f"--authfile={expand_path(authfile, error=TaskFailed)}"]


def _login_status(
    ctx: TaskContext, podman_command: str, registry: str, *, authfile_args: list[str], sudo: bool
) -> str | None:
    command = [podman_command, "login", "--get-login", *authfile_args, registry]
    result = ctx.probe(*command, sudo=sudo)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None
