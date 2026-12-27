"""Git repository checkout management.

Mutations trust git's exit status: a successful ``reset --hard`` implies the
HEAD ref transaction committed, and checkout failures exit nonzero.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ..context import TaskContext, current_context
from ..errors import TaskFailed
from ..registry import module
from ..results import CallResult
from ..utils.executables import require_command
from ..utils.locale import parsable_env
from ..utils.paths import expand_path
from ..utils.validation import require_bool, require_path, require_success, require_text

module("git", "Repository clones and checkouts.")


@dataclass(slots=True, kw_only=True)
class RepoResult(CallResult):
    """Result of ``git.repo``."""

    repo: str = ""
    dest: str = ""
    version: str = ""
    previous_url: str | None = None
    before: str | None = None
    after: str | None = None


_SHA: Final = re.compile(r"[0-9a-f]{40}")
_GIT_ENV: Final = {"GIT_TERMINAL_PROMPT": "0"}


def repo(
    url: str,
    dest: str | Path,
    *,
    version: str = "HEAD",
    single_branch: bool = False,
    depth: int | None = None,
    update: bool = True,
    force: bool = False,
) -> RepoResult:
    """Ensure a git repository is checked out at ``dest``.

    A missing or empty ``dest`` is cloned. An existing repository is
    reconciled: the origin URL is set when it differs, and when ``update``
    is enabled (or the URL changed) the remote is fetched and the checkout
    is moved to ``version`` when it differs. A dry run resolves ``version``
    with ``git ls-remote`` instead of fetching, so the checkout is left
    untouched.
    """
    ctx = current_context()
    require_text(url, "git repository URL")
    require_path(dest, "git destination path")
    require_text(version, "git version")
    require_bool(single_branch, "git single_branch")
    require_bool(update, "git update")
    require_bool(force, "git force")
    if url.startswith("-"):
        raise TaskFailed("git repository URL must not start with '-'")
    if version.startswith("-"):
        raise TaskFailed("git version must not start with '-'")
    _require_depth(depth)

    git = require_command(ctx, "git")
    path = expand_path(dest, error=TaskFailed)
    if path.exists() and not path.is_dir():
        raise TaskFailed(f"git destination exists and is not a directory: {dest}")
    if not _is_repo(ctx, git, path):
        if path.is_dir() and any(path.iterdir()):
            raise TaskFailed(f"git destination is not empty and not a git repository: {dest}")
        return ctx.changed(_clone(ctx, git, url, path, version=version, single_branch=single_branch, depth=depth))
    return ctx.changed(_reconcile(ctx, git, url, path, version=version, update=update, force=force))


def _clone(
    ctx: TaskContext, git: str, url: str, path: Path, *, version: str, single_branch: bool, depth: int | None
) -> RepoResult:
    command = [git, "clone"]
    if depth is not None:
        command.append(f"--depth={depth}")
    if single_branch:
        command.append("--single-branch")
    sha = _SHA.fullmatch(version)
    if version != "HEAD" and sha is None:
        command.append(f"--branch={version}")
    command.extend([url, str(path)])
    result = RepoResult(
        changed=True,
        summary=f"clone {url} into {path}",
        repo=url,
        dest=str(path),
        version=version,
    )
    if ctx.dry_run:
        return result
    ctx.run(*command, env=_GIT_ENV)
    if sha is not None:
        ctx.run(git, "-C", str(path), "checkout", "--force", version)
    return result


def _reconcile(
    ctx: TaskContext, git: str, url: str, path: Path, *, version: str, update: bool, force: bool
) -> RepoResult:
    dest = str(path)
    current_url = _remote_url(ctx, git, dest)
    url_changed = current_url != url
    previous_url = current_url if url_changed else None
    summaries: list[str] = []
    if url_changed:
        summaries.append(f"set remote URL of {dest} to {url}")
        if not ctx.dry_run:
            verb = "set-url" if current_url is not None else "add"
            ctx.run(git, "-C", dest, "remote", verb, "origin", url)

    if not update and not url_changed:
        return RepoResult(changed=False, summary=f"ensure {dest} at {version}", repo=url, dest=dest, version=version)

    if url_changed and ctx.dry_run:
        # The new URL is not applied in dry-run, so fetching would contact the
        # old remote and resolve the version against the wrong refs.
        return RepoResult(
            changed=True,
            summary="; ".join(summaries),
            repo=url,
            dest=dest,
            version=version,
            previous_url=previous_url,
        )

    if ctx.dry_run:
        # Fetching would update remote-tracking refs and FETCH_HEAD, so a dry
        # run resolves the version against the remote without touching the
        # checkout.
        desired = _resolve_version_remote(ctx, git, url, dest, version)
    else:
        _fetch(ctx, git, dest)
        desired = _resolve_version(ctx, git, dest, version)
    current = _head(ctx, git, dest)
    if current == desired:
        return RepoResult(
            changed=bool(summaries),
            summary="; ".join(summaries) if summaries else f"ensure {dest} at {version}",
            repo=url,
            dest=dest,
            version=version,
            previous_url=previous_url,
            before=current,
            after=desired,
        )
    if not force and _is_dirty(ctx, git, dest):
        raise TaskFailed(f"local changes in {dest}; use force=True to discard them")
    summaries.append(f"update {dest} {current[:12]}..{desired[:12]}")
    if ctx.dry_run:
        return RepoResult(
            changed=True,
            summary="; ".join(summaries),
            repo=url,
            dest=dest,
            version=version,
            previous_url=previous_url,
            before=current,
            after=desired,
        )
    branch = _default_branch(ctx, git, dest) if version == "HEAD" else None
    if branch is not None:
        # A bare `checkout HEAD` detaches; attach to the default branch when known.
        ctx.run(git, "-C", dest, "checkout", "--force", "-B", branch, desired)
    else:
        ctx.run(git, "-C", dest, "checkout", "--force", version)
        ctx.run(git, "-C", dest, "reset", "--hard", desired)
    return RepoResult(
        changed=True,
        summary="; ".join(summaries),
        repo=url,
        dest=dest,
        version=version,
        previous_url=previous_url,
        before=current,
        after=desired,
    )


def _is_repo(ctx: TaskContext, git: str, path: Path) -> bool:
    """Return whether ``path`` is itself the top level of a checkout."""
    if not path.exists():
        return False
    result = ctx.probe(git, "-C", str(path), "rev-parse", "--show-toplevel", env=parsable_env(ctx, env=_GIT_ENV))
    if result.returncode == 0:
        return Path(result.stdout.strip()).resolve() == path.resolve()
    if not result.stderr.strip().startswith("fatal: not a git repository"):
        require_success(result, f"could not inspect {path}")
    return False


def _remote_url(ctx: TaskContext, git: str, dest: str) -> str | None:
    result = ctx.probe(git, "-C", dest, "remote", "get-url", "origin")
    if result.returncode == 2:
        return None
    require_success(result, f"could not read remote origin of {dest}")
    return result.stdout.strip() or None


def _fetch(ctx: TaskContext, git: str, dest: str) -> None:
    result = ctx.probe(git, "-C", dest, "fetch", "origin", env=_GIT_ENV)
    require_success(result, f"could not fetch from origin in {dest}")


def _resolve_local(ctx: TaskContext, git: str, dest: str, ref: str) -> str | None:
    """Resolve ``ref`` to a commit in the checkout, or return None."""
    result = ctx.probe(git, "-C", dest, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if result.returncode == 1:
        return None
    require_success(result, f"could not resolve {ref} in {dest}")
    sha = result.stdout.strip()
    if not sha:
        raise TaskFailed(f"could not resolve {ref} in {dest}: empty output")
    return sha


def _ls_remote(ctx: TaskContext, git: str, url: str, *patterns: str) -> dict[str, str]:
    """Return the remote's advertised refs matching ``patterns`` as ``{ref: sha}``."""
    result = ctx.probe(git, "ls-remote", "--symref", url, *patterns, env=_GIT_ENV)
    require_success(result, f"could not query {url}")
    # Git glob-matches the patterns, so keep only exact ref names.
    advertised: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line.startswith("ref: "):
            continue
        sha, _, ref = line.partition("\t")
        advertised[ref] = sha
    return advertised


def _resolve_version(ctx: TaskContext, git: str, dest: str, version: str) -> str:
    refs = ["origin/HEAD"] if version == "HEAD" else [f"origin/{version}", version]
    for ref in refs:
        resolved = _resolve_local(ctx, git, dest, ref)
        if resolved is not None:
            return resolved
    raise TaskFailed(f"version {version!r} not found in {dest} after fetch")


def _resolve_version_remote(ctx: TaskContext, git: str, url: str, dest: str, version: str) -> str:
    """Resolve ``version`` against the remote without mutating the checkout.

    Dry-run uses this instead of fetching, which would update remote-tracking
    refs and ``FETCH_HEAD``. Branches and tags are read from the remote's ref
    advertisement; a full commit SHA cannot be listed there, so it is verified
    locally when possible and left to the real run's fetch otherwise.
    """
    if _SHA.fullmatch(version):
        if _resolve_local(ctx, git, dest, version) is None:
            ctx.note(f"could not verify {version} locally; a real run fetches and verifies it")
        return version
    if version == "HEAD":
        advertised = _ls_remote(ctx, git, url, "HEAD")
        if "HEAD" in advertised:
            return advertised["HEAD"]
        raise TaskFailed(f"could not resolve HEAD on {url}")
    advertised = _ls_remote(ctx, git, url, f"refs/heads/{version}", f"refs/tags/{version}", f"refs/tags/{version}^{{}}")
    for ref in (f"refs/heads/{version}", f"refs/tags/{version}^{{}}", f"refs/tags/{version}"):
        if ref in advertised:
            return advertised[ref]
    resolved = _resolve_local(ctx, git, dest, version)
    if resolved is not None:
        return resolved
    raise TaskFailed(f"version {version!r} not found on {url} or in {dest}")


def _head(ctx: TaskContext, git: str, dest: str) -> str:
    result = ctx.probe(git, "-C", dest, "rev-parse", "HEAD")
    require_success(result, f"could not read HEAD of {dest}")
    return result.stdout.strip()


def _default_branch(ctx: TaskContext, git: str, dest: str) -> str | None:
    result = ctx.probe(git, "-C", dest, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if result.returncode == 1:
        return None
    require_success(result, f"could not resolve the default branch of {dest}")
    ref = result.stdout.strip()
    if not ref.startswith("origin/"):
        return None
    return ref.removeprefix("origin/")


def _is_dirty(ctx: TaskContext, git: str, dest: str) -> bool:
    """Return whether tracked files have uncommitted modifications.

    Untracked files are ignored: they survive ``checkout --force`` and
    ``reset --hard``, so they do not make an update destructive.
    """
    result = ctx.probe(git, "-C", dest, "status", "--porcelain", "--untracked-files=no")
    require_success(result, f"could not read status of {dest}")
    return bool(result.stdout.strip())


def _require_depth(depth: int | None) -> None:
    if depth is None:
        return
    if isinstance(depth, bool) or not isinstance(depth, int):
        raise TaskFailed("depth must be an integer")
    if depth < 1:
        raise TaskFailed("depth must be at least 1")
