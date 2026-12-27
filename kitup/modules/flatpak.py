"""Flatpak remote repository and package management."""

from collections.abc import Iterable
from dataclasses import dataclass, field

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult, format_items
from ..utils.executables import require_command
from ..utils.validation import (
    State,
    normalize_strings,
    require_bool,
    require_collection,
    require_no_leading_dash,
    require_scope,
    require_state,
    require_success,
    require_text,
    require_texts,
    unique_strings,
)

module("flatpak", "Flatpak remotes, applications, and runtimes.")


@dataclass(slots=True, kw_only=True)
class RemoteResult(CallResult):
    """Result of ``flatpak.remote``."""

    remote: str = ""
    scope: str = ""
    url: str | None = None


@dataclass(slots=True, kw_only=True)
class PackagesResult(CallResult):
    """Result of ``flatpak.packages``."""

    scope: str = ""
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def remote(
    name: str, url: str | None = None, *, state: State = "present", scope: str = "system", gpg_verify: bool = True
) -> RemoteResult:
    """Ensure a Flatpak remote repository is present or absent."""
    ctx = current_context()
    require_state(state, "flatpak")
    flag = _scope_flag(ctx, scope)
    require_text(name, "flatpak remote name")
    require_no_leading_dash(name, "flatpak remote name")
    require_bool(gpg_verify, "flatpak gpg_verify")

    if state == "present":
        if url is None:
            raise TaskFailed("flatpak remote URL is required when state is present")
        require_text(url, "flatpak remote URL")
        if name in _remote_names(ctx, flag):
            return ctx.changed(
                RemoteResult(changed=False, summary=f"ensure remote {name}", remote=name, url=url, scope=scope)
            )

        call = RemoteResult(changed=True, summary=f"add remote {name}", remote=name, url=url, scope=scope)
        if ctx.dry_run:
            return ctx.changed(call)
        command = [
            _flatpak(ctx),
            "remote-add",
            "--if-not-exists",
            flag,
        ]
        if not gpg_verify:
            command.append("--no-gpg-verify")
        command.extend([name, url])
        ctx.run(*command, sudo=scope == "system")
        return ctx.changed(call)

    if name not in _remote_names(ctx, flag):
        return ctx.changed(
            RemoteResult(changed=False, summary=f"ensure remote {name} is absent", remote=name, scope=scope)
        )

    call = RemoteResult(changed=True, summary=f"remove remote {name}", remote=name, scope=scope)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(_flatpak(ctx), "remote-delete", flag, name, sudo=scope == "system")
    return ctx.changed(call)


def packages(
    names: Iterable[str] | str, *, state: State = "present", scope: str = "system", remote: str | None = None
) -> PackagesResult:
    """Ensure Flatpak applications or runtimes are present or absent."""
    ctx = current_context()
    require_state(state, "flatpak")
    flag = _scope_flag(ctx, scope)
    if remote is not None:
        require_text(remote, "flatpak remote")
        require_no_leading_dash(remote, "flatpak remote")
        if state == "absent":
            raise TaskFailed("remote is only supported when state is 'present'")

    wanted = unique_strings(normalize_strings(names))
    require_collection(wanted, "flatpak refs")
    require_texts(wanted, "flatpak ref")
    for name in wanted:
        require_no_leading_dash(name, "flatpak ref")

    installed = _installed_refs(ctx, flag)

    if state == "present":
        missing = [name for name in wanted if not _matching_refs(name, installed)]
        if not missing:
            return ctx.changed(
                PackagesResult(
                    changed=False,
                    summary="ensure flatpaks are present: " + " ".join(wanted),
                    scope=scope,
                )
            )
        call = PackagesResult(changed=True, summary=format_items(missing, sign="+"), added=missing, scope=scope)
        if ctx.dry_run:
            return ctx.changed(call)
        command = [
            _flatpak(ctx),
            "install",
            "-y",
            "--noninteractive",
            flag,
        ]
        if remote is not None:
            command.append(remote)
        command.extend(missing)
        ctx.run(*command, sudo=scope == "system")
        remaining_installed = _installed_refs(ctx, flag)
        remaining = [name for name in missing if not _matching_refs(name, remaining_installed)]
        if remaining:
            raise TaskFailed(f"flatpak refs still missing after install: {', '.join(remaining)}")
        return ctx.changed(call)

    present = [name for name in wanted if _matching_refs(name, installed)]
    if not present:
        return ctx.changed(
            PackagesResult(
                changed=False,
                summary="ensure flatpaks are absent: " + " ".join(wanted),
                scope=scope,
            )
        )
    targets = unique_strings(ref for name in present for ref in _matching_refs(name, installed))
    call = PackagesResult(changed=True, summary=format_items(targets, sign="-"), removed=targets, scope=scope)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(_flatpak(ctx), "uninstall", "-y", "--noninteractive", flag, *targets, sudo=scope == "system")
    remaining_installed = _installed_refs(ctx, flag)
    remaining = [name for name in present if _matching_refs(name, remaining_installed)]
    if remaining:
        raise TaskFailed(f"flatpak refs still installed after removal: {', '.join(remaining)}")
    return ctx.changed(call)


def _scope_flag(ctx: TaskContext, scope: str) -> str:
    require_scope(scope, "flatpak", is_root=ctx.sudo.is_root)
    return "--system" if scope == "system" else "--user"


def _flatpak(ctx: TaskContext) -> str:
    return require_command(ctx, "flatpak")


def _remote_names(ctx: TaskContext, flag: str) -> list[str]:
    result = ctx.probe(_flatpak(ctx), "remotes", flag, "--columns=name", sudo=False)
    require_success(result, "could not list flatpak remotes")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _installed_refs(ctx: TaskContext, flag: str) -> list[tuple[str, str]]:
    result = ctx.probe(_flatpak(ctx), "list", flag, "--columns=application,ref", sudo=False)
    require_success(result, "could not list installed flatpak refs")

    installed: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        application, separator, ref = line.partition("\t")
        if not separator:
            raise TaskFailed(
                "could not parse flatpak list output",
                command=result.args,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        installed.append((application, ref))
    return installed


def _matching_refs(name: str, installed: list[tuple[str, str]]) -> list[str]:
    if "/" in name:
        wanted = _strip_kind(name)
        return [ref for _, ref in installed if ref == wanted]
    return [ref for application, ref in installed if application == name]


def _strip_kind(ref: str) -> str:
    for prefix in ("app/", "runtime/"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref
