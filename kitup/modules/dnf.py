"""RPM package, package-group, repository, and dnf.conf configuration management.

Package mutations are verified by re-querying the RPM database afterwards.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult, format_items
from ..utils import file_actions
from ..utils import ini as ini_ops
from ..utils.executables import require_command
from ..utils.locale import parsable_env
from ..utils.paths import expand_path
from ..utils.validation import (
    State,
    normalize_strings,
    require_bool,
    require_collection,
    require_no_leading_dash,
    require_path,
    require_state,
    require_success,
    require_text,
    require_texts,
    unique_strings,
)

module("dnf", "RPM packages, groups, repositories, COPR, and dnf.conf options.")


@dataclass(slots=True, kw_only=True)
class PackagesResult(CallResult):
    """Result of ``dnf.packages``."""

    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    packages: list[str] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class SwapResult(CallResult):
    """Result of ``dnf.swap``."""

    removed: str = ""
    installed: str = ""


@dataclass(slots=True, kw_only=True)
class AutoremoveResult(CallResult):
    """Result of ``dnf.autoremove``."""

    removed: list[str] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class CoprResult(CallResult):
    """Result of ``dnf.copr``."""

    repository: str = ""


@dataclass(slots=True, kw_only=True)
class RepositoryResult(CallResult):
    """Result of ``dnf.repository``."""

    repository: str = ""
    path: str = ""


@dataclass(slots=True, kw_only=True)
class RpmResult(CallResult):
    """Result of ``dnf.rpm``."""

    installed: list[str] = field(default_factory=list)


@dataclass(slots=True, kw_only=True)
class ConfigResult(CallResult):
    """Result of ``dnf.config``."""

    path: str = ""
    section: str | None = None
    option: str | None = None
    value: str | Sequence[str] | None = None
    ini_action: str = ""


_DEFAULT_CONFIG_PATH: Final = Path("/etc/dnf/dnf.conf")
_MISSING_PACKAGE: Final = re.compile(r"^package (.+) is not installed$")
_INSTALLED_MARKER: Final = "OK:"


def packages(
    names: Iterable[str] | str,
    *,
    state: State = "present",
    group: bool = False,
    weak_deps: bool = False,
    exclude: Iterable[str] | str | None = None,
    refresh: bool = False,
    allowerasing: bool = False,
    enablerepo: Iterable[str] | str | None = None,
    disablerepo: Iterable[str] | str | None = None,
) -> PackagesResult:
    """Ensure packages or package groups are present or absent.

    Names beginning with ``@`` are treated as package groups. With
    ``refresh=True`` the cache is refreshed before installing.
    ``disablerepo`` applies before ``enablerepo``, so ``disablerepo="*"``
    with ``enablerepo=["myrepo"]`` installs only from ``myrepo``.
    """
    ctx = current_context()
    require_state(state, "package")
    require_bool(group, "group")
    require_bool(weak_deps, "weak_deps")
    require_bool(refresh, "refresh")
    require_bool(allowerasing, "allowerasing")
    wanted = unique_strings(normalize_strings(names))
    require_collection(wanted, "package names")
    require_texts(wanted, "package name")

    excluded = _normalize_string_list(exclude, "excluded package")
    enabled_repos = _normalize_string_list(enablerepo, "enabled repository")
    disabled_repos = _normalize_string_list(disablerepo, "disabled repository")
    group_names, package_names = _split_names(wanted, group=group)
    if state == "present":
        result = _ensure_present(
            ctx,
            group_names=group_names,
            package_names=package_names,
            weak_deps=weak_deps,
            exclude=excluded,
            explicit_group=group,
            refresh=refresh,
            allowerasing=allowerasing,
            enablerepo=enabled_repos,
            disablerepo=disabled_repos,
        )
    else:
        if excluded:
            raise TaskFailed("exclude is only supported when state is 'present'")
        if refresh:
            raise TaskFailed("refresh is only supported when state is 'present'")
        if allowerasing:
            raise TaskFailed("allowerasing is only supported when state is 'present'")
        if enabled_repos or disabled_repos:
            raise TaskFailed("enablerepo and disablerepo are only supported when state is 'present'")
        result = _ensure_absent(
            ctx,
            group_names=group_names,
            package_names=package_names,
            explicit_group=group,
        )
    return ctx.changed(result)


def swap(old: str, new: str, *, allowerasing: bool = False) -> SwapResult:
    """Replace ``old`` with ``new`` unless ``new`` is already installed."""
    ctx = current_context()
    require_text(old, "package to remove")
    require_text(new, "package to install")
    require_bool(allowerasing, "allowerasing")
    require_no_leading_dash(old, "package to remove")
    require_no_leading_dash(new, "package to install")
    if _rpm_installed(ctx, new):
        return ctx.changed(
            SwapResult(changed=False, summary=f"ensure {new} replaces {old}", removed=old, installed=new)
        )

    result = SwapResult(changed=True, summary=f"swap {old} -> {new}", removed=old, installed=new)
    if ctx.dry_run:
        return ctx.changed(result)
    command = [_dnf_command(ctx), "swap", "-y", old, new]
    if allowerasing:
        command.append("--allowerasing")
    ctx.run(*command, sudo=True)

    if not _rpm_installed(ctx, new):
        raise TaskFailed(f"package still missing after swap: {new}")
    return ctx.changed(result)


def _ensure_absent(
    ctx: TaskContext, *, group_names: list[str], package_names: list[str], explicit_group: bool
) -> PackagesResult:
    installed_groups = _installed_groups(ctx, group_names)
    installed_packages = _installed_packages(ctx, package_names)
    if not installed_groups and not installed_packages:
        return PackagesResult(
            changed=False,
            summary="ensure packages are absent: " + " ".join(_display_names(group_names, package_names)),
        )

    removed = _affected_names(installed_groups, installed_packages)
    result = PackagesResult(
        changed=True,
        summary=format_items(removed, sign="-"),
        removed=removed,
        groups=installed_groups,
        packages=installed_packages,
    )
    if ctx.dry_run:
        return result

    specs = _display_names(installed_groups, installed_packages)
    command: list[str]
    if explicit_group:
        command = [_dnf_command(ctx), "group", "remove", "-y", *installed_groups]
    else:
        command = [_dnf_command(ctx), "remove", "-y", *specs]
    ctx.run(*command, sudo=True)

    remaining_groups = _installed_groups(ctx, installed_groups)
    remaining_packages = _installed_packages(ctx, installed_packages)
    remaining = _display_names(remaining_groups, remaining_packages)
    if remaining:
        raise TaskFailed(f"packages still installed after removal: {', '.join(remaining)}")
    return result


def autoremove() -> AutoremoveResult:
    """Remove unused package dependencies."""
    ctx = current_context()
    unneeded = _unneeded_packages(ctx)
    if not unneeded:
        return ctx.changed(AutoremoveResult(changed=False, summary="ensure no unneeded packages"))

    if ctx.dry_run:
        summary = format_items(unneeded, sign="-")
        return ctx.changed(AutoremoveResult(changed=True, summary=summary, removed=unneeded))
    ctx.run(_dnf_command(ctx), "autoremove", "-y", sudo=True)
    remaining = _unneeded_packages(ctx)
    # Diff the pre/post queries: protected packages (e.g. the running kernel) can stay unneeded.
    remaining_set = set(remaining)
    removed = [name for name in unneeded if name not in remaining_set]
    if remaining:
        ctx.note(f"packages still unneeded after autoremove: {', '.join(remaining)}")
    if not removed:
        return ctx.changed(AutoremoveResult(changed=False, summary="ensure no unneeded packages are removable"))
    summary = format_items(removed, sign="-")
    return ctx.changed(AutoremoveResult(changed=True, summary=summary, removed=removed))


def copr(project: str, *, state: State = "present") -> CoprResult:
    """Ensure a COPR project is enabled or removed."""
    ctx = current_context()
    require_state(state, "COPR")
    require_text(project, "COPR project")
    require_no_leading_dash(project, "COPR project")

    configured = _copr_configured(_dnf_probe(ctx, ["copr", "list"], "could not list COPR repositories"), project)

    if configured == (state == "present"):
        desired = "enabled" if state == "present" else "removed"
        return ctx.changed(CoprResult(changed=False, summary=f"ensure COPR {project} is {desired}", repository=project))

    if state == "present":
        summary = f"enable COPR {project}"
        command = ["copr", "enable", "-y", project]
    else:
        summary = f"remove COPR {project}"
        command = ["copr", "remove", project]
    call = CoprResult(changed=True, summary=summary, repository=project)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(_dnf_command(ctx), *command, sudo=True)
    return ctx.changed(call)


def _copr_configured(output: str, project: str) -> bool:
    for line in output.splitlines():
        parts = line.split()
        if not parts:
            continue
        repo = parts[0]
        if repo == project or repo.endswith("/" + project):
            return True
    return False


def repository(
    source: str | Path | None = None, *, state: State = "present", name: str | None = None
) -> RepositoryResult:
    """Ensure a repository from a .repo file is present or absent.

    URLs are passed through. Relative local paths resolve against the
    bundle's merged ``files`` view, so project overlays apply; absolute
    paths are used as-is.
    """
    ctx = current_context()
    require_state(state, "repository")

    if state == "present":
        if source is None:
            raise TaskFailed("repository source is required when state is present")
        require_path(source, "repository source")
        if name is not None:
            require_text(name, "repository name")
        resolved_source = _resolve_dnf_source(ctx, source)
        filename = _repo_filename(resolved_source, name)
        path = _repository_path(ctx, filename)
        if path.exists():
            call = RepositoryResult(
                changed=False,
                summary=f"ensure repository {filename}",
                repository=resolved_source,
                path=str(path),
            )
            return ctx.changed(call)
        call = RepositoryResult(
            changed=True, summary=f"add repository {filename}", repository=resolved_source, path=str(path)
        )
        command = _add_repository_command(ctx, resolved_source, filename)
    else:
        if name is None:
            raise TaskFailed("repository name is required when state is absent")
        require_text(name, "repository name")
        filename = _repo_filename(None, name)
        path = _repository_path(ctx, filename)
        if not path.exists():
            call = RepositoryResult(
                changed=False,
                summary=f"ensure repository {filename} is absent",
                repository=filename,
                path=str(path),
            )
            return ctx.changed(call)
        call = RepositoryResult(
            changed=True, summary=f"remove repository {filename}", repository=filename, path=str(path)
        )
        command = ["rm", "-f", str(path)]

    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(*command, sudo=True)
    return ctx.changed(call)


def rpm(sources: str | Path | Iterable[str | Path]) -> RpmResult:
    """Install release RPMs from URLs or local paths.

    URLs are passed through. Relative local paths resolve against the
    bundle's merged ``files`` view, so project overlays apply; absolute
    paths are used as-is.
    """
    ctx = current_context()
    if isinstance(sources, (str, Path)):
        sources = [sources]
    validated = unique_strings(sources)
    require_collection(validated, "RPM sources")
    for source in validated:
        require_path(source, "RPM source")

    wanted = unique_strings(_resolve_dnf_source(ctx, source) for source in validated)
    labels = [Path(urlparse(source).path).name or source for source in wanted]
    names = _rpm_source_names(ctx, wanted)
    missing = _missing_packages(ctx, names)
    if not missing:
        return ctx.changed(RpmResult(changed=False, summary=f"ensure {', '.join(labels)} installed"))
    call = RpmResult(changed=True, summary=f"install {', '.join(labels)}", installed=missing)
    if ctx.dry_run:
        return ctx.changed(call)
    ctx.run(_dnf_command(ctx), "install", "-y", *wanted, sudo=True)
    remaining = _missing_packages(ctx, missing)
    if remaining:
        raise TaskFailed(f"packages still missing after install: {', '.join(remaining)}")
    return ctx.changed(call)


def config(
    option: str,
    value: str | bool | int | Iterable[str] | None = None,  # noqa: FBT001 - positional value matches the module API
    *,
    section: str = "main",
    state: State = "present",
    path: str | Path | None = None,
    sudo: bool = True,
) -> ConfigResult:
    """Set or remove one option in a ``dnf.conf``-style INI file.

    Options are written canonically as ``option = value`` in ``[section]``.
    ``path`` defaults to ``/etc/dnf/dnf.conf``; pass an explicit path with
    ``sudo=False`` for user-scoped config files. A missing file is created.
    ``value`` may be a string, a boolean (written as ``True``/``False``), an
    integer, or an iterable of strings (written as a comma-separated list).
    """
    ctx = current_context()
    require_state(state, "config")
    require_bool(sudo, "config sudo")
    section = ini_ops.require_ini_section(section)
    option = ini_ops.require_ini_option(option)
    if path is not None:
        require_path(path, "config path")

    set_value: str | None = None
    if state == "present":
        if value is None:
            raise TaskFailed("config state 'present' requires a value")
        set_value = _normalize_config_value(value)
    elif value is not None:
        raise TaskFailed("config state 'absent' does not take a value")

    target = expand_path(path, error=TaskFailed) if path is not None else _DEFAULT_CONFIG_PATH
    outcome = file_actions.apply_ini(
        ctx, target, section=section, option=option, value=set_value, match=None, create=True, sudo=sudo
    )
    return ctx.changed(
        ConfigResult(
            changed=outcome.changed,
            summary=outcome.summary,
            path=outcome.path,
            section=outcome.section,
            option=outcome.option,
            value=outcome.value,
            ini_action=outcome.ini_action,
        )
    )


def _ensure_present(
    ctx: TaskContext,
    *,
    group_names: list[str],
    package_names: list[str],
    weak_deps: bool,
    exclude: list[str],
    explicit_group: bool,
    refresh: bool,
    allowerasing: bool,
    enablerepo: list[str],
    disablerepo: list[str],
) -> PackagesResult:
    missing_groups = _missing_group_names(ctx, group_names)
    missing_packages = _missing_packages(ctx, package_names)
    if not missing_groups and not missing_packages:
        return PackagesResult(
            changed=False,
            summary="ensure packages are present: " + " ".join(_display_names(group_names, package_names)),
        )

    added = _affected_names(missing_groups, missing_packages)
    options: list[str] = []
    if refresh:
        options.append("--refresh")
    if allowerasing:
        options.append("--allowerasing")
    if not weak_deps:
        options.append("--setopt=install_weak_deps=False")
    options.extend(f"--exclude={item}" for item in exclude)
    options.extend(f"--disablerepo={repo}" for repo in disablerepo)
    options.extend(f"--enablerepo={repo}" for repo in enablerepo)

    specs = _display_names(missing_groups, missing_packages)
    command: list[str]
    if explicit_group:
        command = [
            _dnf_command(ctx),
            "group",
            "install",
            "-y",
            *options,
            *missing_groups,
        ]
    else:
        command = [_dnf_command(ctx), "install", "-y", *options, *specs]

    result = PackagesResult(
        changed=True,
        summary=format_items(added, sign="+"),
        added=added,
        groups=missing_groups,
        packages=missing_packages,
    )
    if ctx.dry_run:
        return result
    ctx.run(*command, sudo=True)

    remaining_groups = _missing_group_names(ctx, missing_groups)
    remaining_packages = _missing_packages(ctx, missing_packages)
    remaining = _display_names(remaining_groups, remaining_packages)
    if remaining:
        raise TaskFailed(f"packages still missing after install: {', '.join(remaining)}")
    return result


def _resolve_dnf_source(ctx: TaskContext, source: str | Path) -> str:
    """Return a URL unchanged or resolve a local path like other module sources."""
    text = str(source)
    if urlparse(text).scheme:
        return text
    return str(ctx.resolve_source(source))


def _rpm_source_names(ctx: TaskContext, sources: list[str]) -> list[str]:
    names = _query_package_names(
        ctx,
        ["repoquery", "--queryformat", "%{name}\n", *sources],
        "could not query RPM sources",
    )
    if not names:
        raise TaskFailed("could not determine package names from RPM sources")
    return names


def _dnf_probe(ctx: TaskContext, args: list[str], message: str) -> str:
    """Run a read-only dnf query and return its stdout."""
    result = ctx.probe(_dnf_command(ctx), *args, sudo=False, env=parsable_env(ctx))
    require_success(result, message)
    return result.stdout


def _query_package_names(ctx: TaskContext, args: list[str], message: str) -> list[str]:
    output = _dnf_probe(ctx, args, message)
    return unique_strings(line.strip() for line in output.splitlines() if line.strip())


def _unneeded_packages(ctx: TaskContext) -> list[str]:
    return _query_package_names(
        ctx,
        ["repoquery", "--unneeded", "--quiet", "--queryformat", "%{name}\n"],
        "could not list unneeded packages",
    )


def _repo_filename(source: str | Path | None, name: str | None) -> str:
    filename = Path(name).name if name else Path(urlparse(str(source or "")).path).name
    if not filename:
        raise TaskFailed(f"cannot determine repository filename from {source!r}")
    return filename if filename.endswith(".repo") else f"{filename}.repo"


def _repository_path(ctx: TaskContext, filename: str) -> Path:
    return ctx.memo("dnf-reposdir", lambda: _reposdir(ctx)) / filename


def _reposdir(ctx: TaskContext) -> Path:
    result = ctx.probe(_dnf_command(ctx), "--dump-main-config", sudo=False, env=parsable_env(ctx))
    require_success(result, "could not dump the dnf main configuration")
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "reposdir":
            first = value.split(",", 1)[0].strip()
            if first:
                return Path(first)
    raise TaskFailed("dnf --dump-main-config did not report reposdir")


def _add_repository_command(ctx: TaskContext, source: str | Path, filename: str) -> list[str]:
    return [
        _dnf_command(ctx),
        "config-manager",
        "addrepo",
        f"--from-repofile={source}",
        f"--save-filename={filename}",
    ]


def _normalize_string_list(values: Iterable[str] | str | None, label: str) -> list[str]:
    if values is None:
        return []
    normalized = unique_strings(normalize_strings(values))
    require_texts(normalized, label)
    return normalized


def _normalize_config_value(value: object) -> str:
    """Normalize a typed config value to its canonical DNF text form."""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return ini_ops.require_ini_value(value)
    if isinstance(value, Iterable):
        items = ini_ops.require_ini_value_list(value)
        if not all(isinstance(item, str) for item in items):
            raise TaskFailed("config value list items must be strings")
        require_collection(items, "config value")
        require_texts(items, "config value item")
        return ", ".join(unique_strings(items))
    raise TaskFailed(f"unsupported config value type: {type(value).__name__}")


def _split_names(names: list[str], *, group: bool) -> tuple[list[str], list[str]]:
    group_names: list[str] = []
    package_names: list[str] = []
    for name in names:
        if group or name.startswith("@"):
            candidate = name.removeprefix("@")
            require_text(candidate, "group name")
            require_no_leading_dash(candidate, "group name")
            group_names.append(candidate)
        else:
            require_no_leading_dash(name, "package name")
            package_names.append(name)
    return unique_strings(group_names), unique_strings(package_names)


def _display_names(groups: list[str], packages: list[str]) -> list[str]:
    return [f"@{name}" for name in groups] + list(packages)


def _affected_names(groups: list[str], packages: list[str]) -> list[str]:
    if groups and packages:
        return _display_names(groups, packages)
    return groups or packages


def _missing_group_names(ctx: TaskContext, names: list[str]) -> list[str]:
    installed = set(_installed_groups(ctx, names))
    return [name for name in names if name not in installed]


def _installed_groups(ctx: TaskContext, names: list[str]) -> list[str]:
    if not names:
        return []
    output = _dnf_probe(ctx, ["group", "list", "--installed", "--hidden"], "could not list installed package groups")
    installed = _parse_installed_groups(output)
    return [name for name in names if name in installed]


def _parse_installed_groups(output: str) -> set[str]:
    groups: set[str] = set()
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("ID ", "Groups:")):
            continue
        match = re.match(r"^(\S+)\s+.*\s+(?:yes|no)$", stripped)
        if match:
            # Only the ID column identifies a group; the description is not
            # an installable identity.
            groups.add(match.group(1))
        else:
            groups.add(stripped)
    return groups


def _dnf_command(ctx: TaskContext) -> str:
    """Return the dnf5 executable or fail clearly when it is unavailable."""
    return require_command(ctx, "dnf5")


def _rpm_installed(ctx: TaskContext, name: str) -> bool:
    """Return whether an RPM package is installed."""
    return name in _query_installed_packages(ctx, [name])


def _installed_packages(ctx: TaskContext, names: list[str]) -> list[str]:
    installed = _query_installed_packages(ctx, names)
    return [name for name in names if name in installed]


def _missing_packages(ctx: TaskContext, names: list[str]) -> list[str]:
    installed = _query_installed_packages(ctx, names)
    return [name for name in names if name not in installed]


def _query_installed_packages(ctx: TaskContext, names: list[str]) -> set[str]:
    """Return the subset of ``names`` that is installed, using one ``rpm`` call.

    Installed packages print an ``OK:``-prefixed marker line, so on a nonzero
    exit any other unmatched output is an operational error and raises.
    """
    if not names:
        return set()
    result = ctx.probe("rpm", "-q", "--queryformat", "OK:%{NAME}\n", *names, sudo=False, env=parsable_env(ctx))
    if result.returncode == 0:
        return set(names)
    missing: set[str] = set()
    unexpected: list[str] = []
    for line in (*result.stdout.splitlines(), *result.stderr.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith(_INSTALLED_MARKER):
            continue
        match = _MISSING_PACKAGE.match(stripped)
        if match:
            missing.add(match.group(1))
        else:
            unexpected.append(stripped)
    if unexpected or not missing:
        detail = "; ".join(unexpected)
        message = f"could not query installed packages: {detail}" if detail else "could not query installed packages"
        raise TaskFailed(message)
    return set(names) - missing
