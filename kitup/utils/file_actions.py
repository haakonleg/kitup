"""Context-aware filesystem actions shared by built-in modules.

These helpers build on :mod:`kitup.utils.file_primitives` and add
``TaskContext`` behavior: dry runs, privileged-worker routing, diffs, and
outcome records for modules to compose into results. They are not embedded in
the worker.
"""

import difflib
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, cast

from ..context import TaskContext
from ..errors import TaskFailed
from ..privileged.protocol import Request
from . import ini as ini_ops
from .file_primitives import (
    apply_metadata,
    compare_paths,
    copy_path,
    mkdir_path,
    read_regular_path,
    remove_path,
    resolve_group,
    resolve_owner,
    stat_path,
    write_path,
)

_UTF8_BOM: Final = b"\xef\xbb\xbf"


@dataclass(frozen=True, slots=True)
class FileInfo:
    """Filesystem metadata returned by :func:`stat`."""

    mode: int
    uid: int
    gid: int
    is_dir: bool
    is_symlink: bool
    is_file: bool
    size: int
    mtime_ns: int
    link: str | None = None


@dataclass(frozen=True, slots=True)
class ApplyOutcome:
    """Outcome of a filesystem mutation before module result composition."""

    changed: bool
    summary: str


@dataclass(frozen=True, slots=True)
class IniOutcome:
    """Outcome and payload of an INI edit before module result composition."""

    changed: bool
    summary: str
    path: str
    section: str | None
    option: str | None
    value: str | Sequence[str] | None
    ini_action: str


class PathPolicy(StrEnum):
    """Allowed kind for an existing path."""

    FILE = "file"
    DIRECTORY = "directory"
    REPLACEABLE = "replaceable"
    NOT_DIRECTORY = "not_directory"


def require_path_kind(
    path: Path, info: FileInfo | None, *, policy: PathPolicy, label: str = "path", missing_ok: bool = True
) -> None:
    """Raise ``TaskFailed`` when an existing path violates ``policy``.

    ``info`` is the result of :func:`stat`. Missing paths pass unless
    ``missing_ok`` is false. Symlinks are rejected unless the policy allows
    replacing them, so callers never follow a link by accident.
    """
    if info is None:
        if missing_ok:
            return
        raise TaskFailed(f"{label} does not exist: {path}")
    if policy is PathPolicy.FILE:
        if info.is_symlink:
            raise TaskFailed(f"{label} is a symlink: {path}")
        if info.is_dir:
            raise TaskFailed(f"{label} is a directory: {path}")
        if not info.is_file:
            raise TaskFailed(f"{label} is not a regular file: {path}")
    elif policy is PathPolicy.DIRECTORY:
        if info.is_symlink:
            raise TaskFailed(f"{label} is a symlink: {path}")
        if not info.is_dir:
            raise TaskFailed(f"{label} is not a directory: {path}")
    elif policy is PathPolicy.REPLACEABLE:
        if info.is_dir and not info.is_symlink:
            raise TaskFailed(f"{label} is a directory: {path}")
        if not info.is_symlink and not info.is_file:
            raise TaskFailed(f"{label} is not a regular file: {path}")
    elif policy is PathPolicy.NOT_DIRECTORY and info.is_dir and not info.is_symlink:
        raise TaskFailed(f"{label} is a directory: {path}")


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    """Metadata and content read once for a path.

    ``content`` is ``None`` when the path is missing, is not a regular file, or
    when a known size difference already proves the content differs, so callers
    can pass a snapshot to an apply helper without reading again.
    """

    info: FileInfo | None
    content: bytes | None = None

    def text(self, path: Path) -> str:
        """Return the content as UTF-8 text, validating that it is a regular file.

        A leading UTF-8 BOM is stripped; :func:`apply_text` re-attaches it on write.
        """
        require_path_kind(path, self.info, policy=PathPolicy.FILE)
        try:
            return (self.content or b"").decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise TaskFailed(f"not a UTF-8 text file: {path}") from exc


@dataclass(frozen=True, slots=True)
class CompareResult:
    """Metadata and content equality for a source and destination pair."""

    source: FileInfo
    target: FileInfo | None
    equal: bool


def privileged(ctx: TaskContext, *, sudo: bool) -> bool:
    """Return whether an operation should use the privileged worker."""
    return sudo and not ctx.sudo.is_root


def _normalize_params(params: dict[str, Any]) -> dict[str, Any]:
    for key in ("path", "source"):
        if key not in params:
            continue
        value = str(params[key])
        if not os.path.isabs(value):
            value = os.path.join(os.getcwd(), value)
        params[key] = value
    return params


def worker_request(ctx: TaskContext, action: str, *, content: bytes | None = None, **params: Any) -> dict[str, Any]:
    """Send a worker request, normalizing path parameters to absolute paths."""
    response = ctx.privileged_worker.request(Request(action, _normalize_params(params)), content=content)
    return cast(dict[str, Any], response.result)


def worker_read(ctx: TaskContext, action: str, **params: Any) -> tuple[dict[str, Any], bytes | None]:
    """Send a worker request that may return a raw content payload."""
    response = ctx.privileged_worker.request(Request(action, _normalize_params(params)))
    return cast(dict[str, Any], response.result), response.content


def stat(ctx: TaskContext, path: Path, *, sudo: bool, follow: bool = False) -> FileInfo | None:
    """Return path metadata, using the privileged worker when needed.

    ``follow=True`` stats the target of a symlink instead of the link itself.
    """
    if not privileged(ctx, sudo=sudo):
        return stat_local(path, follow=follow)
    result = worker_request(ctx, "stat", path=str(path), follow=follow)
    if not result or not result.get("exists"):
        return None
    return _file_info(result)


def stat_local(path: Path, *, follow: bool = False) -> FileInfo | None:
    """Return path metadata for the current process."""
    try:
        result = stat_path(path, follow=follow)
    except OSError as exc:
        raise TaskFailed(f"could not stat {path}: {exc}") from exc
    if not result:
        return None
    return _file_info(result)


def _file_info(result: dict[str, Any]) -> FileInfo:
    return FileInfo(
        mode=result["mode"],
        uid=result["uid"],
        gid=result["gid"],
        is_dir=result["is_dir"],
        is_symlink=result["is_symlink"],
        is_file=result["is_file"],
        size=result["size"],
        mtime_ns=result["mtime_ns"],
        link=result.get("link"),
    )


def require_parent(ctx: TaskContext, path: Path, *, sudo: bool) -> None:
    """Raise when the parent directory of ``path`` does not exist."""
    if not privileged(ctx, sudo=sudo):
        require_parent_local(path)
        return
    result = worker_request(ctx, "stat", path=str(path.parent), follow=True)
    if not result.get("exists") or not result.get("is_dir"):
        raise TaskFailed(f"parent directory does not exist: {path.parent}")


def require_parent_local(path: Path) -> None:
    """Raise when the parent directory of ``path`` does not exist locally."""
    if not path.parent.is_dir():
        raise TaskFailed(f"parent directory does not exist: {path.parent}")


def make_directory(
    ctx: TaskContext,
    path: Path,
    *,
    mode: int,
    owner: str | int | None = None,
    group: str | int | None = None,
    sudo: bool = False,
) -> None:
    """Create one directory with the given metadata, using the worker when privileged."""
    if privileged(ctx, sudo=sudo):
        worker_request(ctx, "mkdir", path=str(path), mode=mode, owner=owner, group=group)
        return
    try:
        mkdir_path(path, mode=mode, owner=owner, group=group)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    except OSError as exc:
        raise TaskFailed(f"could not create directory {path}: {exc}") from exc


def ensure_parent(
    ctx: TaskContext,
    path: Path,
    *,
    sudo: bool,
    mode: int = 0o755,
    owner: str | int | None = None,
    group: str | int | None = None,
) -> list[Path]:
    """Create missing parent directories of ``path``, outermost first.

    Existing parents are validated as directories and left untouched, so their
    mode and ownership never change. Returns the created directories, outermost
    first; a dry run reports them without creating anything.
    """
    chain: list[Path] = []
    current = path.parent
    while True:
        info = stat(ctx, current, sudo=sudo, follow=True)
        if info is not None:
            require_path_kind(current, info, policy=PathPolicy.DIRECTORY, label="parent directory")
            break
        chain.append(current)
        if current.parent == current:
            break
        current = current.parent
    created = list(reversed(chain))
    if ctx.dry_run:
        return created
    for directory in created:
        make_directory(ctx, directory, mode=mode, owner=owner, group=group, sudo=sudo)
    return created


def resolve_metadata(owner: str | int | None, group: str | int | None) -> None:
    """Validate metadata identities without applying them."""
    try:
        resolve_owner(owner)
        resolve_group(group)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc


def metadata_differs(info: FileInfo, mode: int, owner: str | int | None, group: str | int | None) -> bool:
    """Return whether requested metadata differs from ``info``."""
    if info.mode != mode:
        return True
    try:
        uid = resolve_owner(owner)
        gid = resolve_group(group)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    if uid is not None and info.uid != uid:
        return True
    return gid is not None and info.gid != gid


def read_bytes(ctx: TaskContext, path: Path, info: FileInfo | None, *, sudo: bool) -> bytes:
    """Read a path as bytes, using the privileged worker when needed."""
    if info is None:
        return b""
    if privileged(ctx, sudo=sudo):
        result, content = worker_read(ctx, "read", path=str(path))
        if not result.get("exists"):
            return b""
        return content or b""
    try:
        return read_regular_path(path)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    except OSError as exc:
        raise TaskFailed(f"could not read {path}: {exc}") from exc


def read_snapshot(ctx: TaskContext, path: Path, *, sudo: bool, content_size: int | None = None) -> FileSnapshot:
    """Stat and read a path once for a later apply call.

    ``content_size`` is the size of the content the caller intends to write.
    When it differs from the existing size the content is known to differ, so
    the read is skipped unless a diff was requested.
    """
    if privileged(ctx, sudo=sudo):
        result, content = worker_read(
            ctx,
            "snapshot",
            path=str(path),
            content_size=content_size,
            diff=ctx.diff,
        )
        if not result.get("exists"):
            return FileSnapshot(None)
        existing_info = _file_info(result)
        if not existing_info.is_file:
            return FileSnapshot(existing_info)
        return FileSnapshot(existing_info, content)
    info = stat(ctx, path, sudo=sudo)
    if info is None or not info.is_file:
        return FileSnapshot(info)
    if content_size is not None and info.size != content_size and not ctx.diff:
        return FileSnapshot(info)
    return FileSnapshot(info, read_bytes(ctx, path, info, sudo=sudo))


def compare(ctx: TaskContext, source: Path, target: Path, *, sudo: bool) -> CompareResult:
    """Compare a source and destination, using the worker when needed."""
    if privileged(ctx, sudo=sudo):
        result = worker_request(ctx, "compare", source=str(source), path=str(target))
        target_data = result.get("target")
        return CompareResult(
            source=_file_info(result["source"]),
            target=_file_info(target_data) if target_data else None,
            equal=bool(result.get("equal")),
        )

    source_info = stat_local(source)
    if source_info is None:
        raise TaskFailed(f"copy source does not exist: {source}")
    require_path_kind(source, source_info, policy=PathPolicy.FILE, label="copy source")
    target_info = stat_local(target)
    equal = False
    if target_info is not None and target_info.is_file and source_info.size == target_info.size:
        try:
            equal = compare_paths(source, target)
        except ValueError as exc:
            raise TaskFailed(str(exc)) from exc
        except OSError as exc:
            raise TaskFailed(f"could not compare {source} and {target}: {exc}") from exc
    return CompareResult(source_info, target_info, equal)


def copy_file(
    ctx: TaskContext,
    source: Path,
    target: Path,
    *,
    mode: int | None,
    owner: str | int | None,
    group: str | int | None,
    sudo: bool,
) -> None:
    """Copy a regular file, using the worker when needed."""
    if privileged(ctx, sudo=sudo):
        worker_request(
            ctx,
            "copy",
            source=str(source),
            path=str(target),
            mode=mode,
            owner=owner,
            group=group,
        )
        return
    try:
        copy_path(source, target, mode=mode, owner=owner, group=group)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    except OSError as exc:
        raise TaskFailed(f"could not copy {source} to {target}: {exc}") from exc


def apply_change(
    ctx: TaskContext,
    path: Path,
    *,
    summary: str,
    sudo: bool,
    old: bytes | None,
    new: bytes | None,
    write: Callable[[], None],
    owner: str | int | None = None,
    group: str | int | None = None,
    check_parent: bool = True,
) -> ApplyOutcome:
    """Emit a diff, honor a dry run, then perform a write and return its outcome.

    ``write`` performs the actual mutation. ``check_parent`` verifies that the
    destination's parent exists before writing. A dry run returns before the
    parent check, because an earlier task may create the parent in a real run.
    """
    if new is not None:
        emit_diff(ctx, path, old, new)
    if ctx.dry_run:
        resolve_metadata(owner, group)
        return ApplyOutcome(changed=True, summary=summary)
    if check_parent:
        require_parent(ctx, path, sudo=sudo)
    write()
    return ApplyOutcome(changed=True, summary=summary)


def apply_bytes(
    ctx: TaskContext,
    path: Path,
    content: bytes,
    *,
    mode: int | None,
    owner: str | int | None,
    group: str | int | None,
    summary: str,
    sudo: bool,
    unchanged_summary: str | None = None,
    snapshot: FileSnapshot | None = None,
    check_parent: bool = True,
) -> ApplyOutcome:
    """Write bytes idempotently, returning the resulting outcome.

    Existing symlinks are replaced rather than followed. ``mode=None``
    preserves an existing mode and uses ``0o644`` for new files.
    ``unchanged_summary`` describes the desired state when nothing changes.
    ``snapshot`` is the stat and content the caller already read for ``path``;
    when omitted, the path is stat'ed and read only when its size does not
    already prove the content differs. ``check_parent=False`` skips the parent
    existence check when the caller already performed it.
    """
    if snapshot is None:
        snapshot = read_snapshot(ctx, path, sudo=sudo, content_size=len(content))
    info = snapshot.info
    is_link = info is not None and info.is_symlink
    require_path_kind(path, info, policy=PathPolicy.REPLACEABLE)

    old = snapshot.content
    content_differs = is_link or old != content
    if not content_differs:
        return reconcile_metadata(
            ctx,
            path,
            info,
            mode=mode,
            owner=owner,
            group=group,
            summary=summary,
            unchanged_summary=unchanged_summary,
            sudo=sudo,
        )

    resolved = mode
    if resolved is None:
        resolved = info.mode if info is not None and not is_link else 0o644

    def write() -> None:
        _write_bytes(ctx, path, content, resolved, owner, group, sudo=sudo)

    return apply_change(
        ctx,
        path,
        summary=summary,
        sudo=sudo,
        old=old,
        new=content,
        write=write,
        owner=owner,
        group=group,
        check_parent=check_parent,
    )


def apply_text(
    ctx: TaskContext,
    path: Path,
    new_text: str,
    *,
    snapshot: FileSnapshot,
    summary: str,
    sudo: bool,
    unchanged_summary: str | None = None,
) -> ApplyOutcome:
    """Write text idempotently, preserving the metadata of an existing file.

    ``snapshot`` is the stat and content the caller already read for ``path``.
    Identical text in an existing file returns ``changed=False``; a missing
    path is always written, even when empty, and an existing UTF-8 BOM is
    preserved. Writes go through :func:`apply_bytes` (``--dry-run``, diffs,
    privileged writes); new files get mode ``0o644``. The text read also
    validates the path kind (``PathPolicy.FILE``), rejecting symlinks and
    directories that :func:`apply_bytes` would replace.
    """
    old_text = snapshot.text(path)
    if snapshot.info is not None and new_text == old_text:
        return ApplyOutcome(changed=False, summary=unchanged_summary or summary)
    try:
        payload = new_text.encode()
    except UnicodeEncodeError as exc:
        raise TaskFailed(f"not UTF-8 encodable: {path}") from exc
    had_bom = snapshot.content is not None and snapshot.content.startswith(_UTF8_BOM)
    if had_bom and not payload.startswith(_UTF8_BOM):
        # Re-attach the BOM unless the new text already starts with one.
        payload = _UTF8_BOM + payload
    return apply_bytes(
        ctx,
        path,
        payload,
        mode=None,
        owner=None,
        group=None,
        summary=summary,
        sudo=sudo,
        unchanged_summary=unchanged_summary,
        snapshot=snapshot,
    )


def apply_ini(
    ctx: TaskContext,
    target: Path,
    *,
    section: str | None,
    option: str | None,
    value: str | Sequence[str] | None,
    match: Mapping[str, str] | None,
    create: bool,
    sudo: bool,
    option_pattern: re.Pattern[str] | None = None,
    snapshot: FileSnapshot | None = None,
) -> IniOutcome:
    """Apply one INI edit to ``target`` and return the resulting outcome.

    Shared by modules that edit INI-style files (``files.ini``,
    ``dnf.config``, ``pip.config``). Callers validate the arguments first:
    ``value`` is the canonical value to write — a single line or, for
    appendable options, a sequence of lines rendered as continuation lines —
    and when it is ``None`` the ``option`` line — or the whole ``section``
    when ``option`` is also ``None`` — is removed instead. ``snapshot`` is the
    stat and content the caller already read for ``target``; when omitted, the
    target is read here. The returned outcome is not recorded; the caller
    composes and records its module result with ``ctx.changed``.
    """
    if value is not None and option is None:
        raise TaskFailed("ini value requires an option")
    if snapshot is None:
        snapshot = read_snapshot(ctx, target, sudo=sudo)
    if not create and snapshot.info is None:
        raise TaskFailed(f"file does not exist and create=False: {target}")
    text = snapshot.text(target)
    lines = text.splitlines(keepends=True)

    where = f"[{section}] of {target}" if section is not None else str(target)
    display = value if value is None or isinstance(value, str) else ", ".join(value)

    new_lines: list[str]
    summary: str
    unchanged_summary: str
    ini_action: str
    if value is not None and option is not None:
        new_lines, ini_action = ini_ops.set_option(lines, section, option, value, match, option_pattern)
        summary = f"set {option} in {where}"
        unchanged_summary = f"ensure {option} is {display} in {where}"
    elif option is not None:
        new_lines = ini_ops.remove_option(lines, section, option, match, option_pattern)
        ini_action = "removed"
        summary = f"remove {option} from {where}"
        unchanged_summary = f"ensure {option} is absent from {where}"
    elif section is not None:
        new_lines = ini_ops.remove_section(lines, section, match)
        ini_action = "removed"
        summary = f"remove section [{section}] from {target}"
        unchanged_summary = f"ensure section [{section}] is absent from {target}"
    else:
        raise TaskFailed("ini edit requires a section or an option")

    new_text = "".join(new_lines)
    if new_text != text and new_text and not new_text.endswith("\n"):
        new_text += "\n"

    changed = new_text != text
    if changed:
        outcome = apply_text(
            ctx,
            target,
            new_text,
            snapshot=snapshot,
            summary=summary,
            sudo=sudo,
        )
        changed = outcome.changed
        summary = outcome.summary
    else:
        summary = unchanged_summary
        ini_action = "unchanged"
    return IniOutcome(
        changed=changed,
        summary=summary,
        path=str(target),
        section=section,
        option=option,
        value=value,
        ini_action=ini_action,
    )


def apply_metadata_ctx(
    ctx: TaskContext, path: Path, mode: int, owner: str | int | None, group: str | int | None, *, sudo: bool
) -> None:
    """Apply file metadata, using the privileged worker when needed."""
    if privileged(ctx, sudo=sudo):
        worker_request(
            ctx,
            "metadata",
            path=str(path),
            mode=mode,
            owner=owner,
            group=group,
        )
        return
    try:
        apply_metadata(path, mode, owner, group, preserve=False)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    except OSError as exc:
        raise TaskFailed(f"could not update metadata for {path}: {exc}") from exc


def reconcile_metadata_changed(
    ctx: TaskContext,
    path: Path,
    info: FileInfo | None,
    *,
    mode: int | None,
    owner: str | int | None = None,
    group: str | int | None = None,
    sudo: bool,
) -> bool:
    """Apply metadata when it differs and return whether anything changed.

    ``info`` is the result of :func:`stat`; ``None`` means the path is missing,
    which is reported as no change. A dry run reports the change without
    applying it.
    """
    if info is None:
        return False
    resolved = info.mode if mode is None else mode
    if not metadata_differs(info, resolved, owner, group):
        return False
    if ctx.dry_run:
        resolve_metadata(owner, group)
    else:
        apply_metadata_ctx(ctx, path, resolved, owner, group, sudo=sudo)
    return True


def reconcile_metadata(
    ctx: TaskContext,
    path: Path,
    info: FileInfo | None,
    *,
    mode: int | None,
    owner: str | int | None,
    group: str | int | None,
    summary: str,
    sudo: bool,
    unchanged_summary: str | None = None,
) -> ApplyOutcome:
    """Reconcile metadata of an existing path without reading its content.

    ``info`` is the result of :func:`stat`; ``None`` means the path is missing,
    which is reported as no change. ``summary`` describes the changed state and
    ``unchanged_summary`` the desired state when nothing changes.
    """
    if reconcile_metadata_changed(ctx, path, info, mode=mode, owner=owner, group=group, sudo=sudo):
        return ApplyOutcome(changed=True, summary=summary)
    return ApplyOutcome(changed=False, summary=unchanged_summary or summary)


def remove(
    ctx: TaskContext,
    path: Path,
    info: FileInfo | None,
    *,
    force: bool,
    sudo: bool,
    summary: str | None = None,
    allow_directory: bool = True,
    unchanged_summary: str | None = None,
) -> ApplyOutcome:
    """Remove a file, symlink, or directory idempotently.

    ``info`` is the result of :func:`stat`; pass ``None`` when the path is
    missing. When ``summary`` is omitted, use a generic ``rmdir``/``remove``
    summary. ``unchanged_summary`` describes the desired state when the path is
    already absent.
    """
    is_dir = info is not None and info.is_dir and not info.is_symlink
    if not allow_directory:
        require_path_kind(path, info, policy=PathPolicy.NOT_DIRECTORY)
    operation = "rmdir" if is_dir and not force else "remove"
    if summary is None:
        summary = f"{operation} {path}"
    if info is None:
        return ApplyOutcome(changed=False, summary=unchanged_summary or f"ensure {path} is absent")
    if ctx.dry_run:
        return ApplyOutcome(changed=True, summary=summary)
    if privileged(ctx, sudo=sudo):
        try:
            worker_request(ctx, "remove", path=str(path), force=force)
        except TaskFailed as exc:
            if is_dir and not force:
                raise TaskFailed(f"directory is not empty: {path}") from exc
            raise TaskFailed(f"could not remove {path}: {exc}") from exc
        return ApplyOutcome(changed=True, summary=summary)
    try:
        remove_path(path, force=force)
    except OSError as exc:
        if is_dir and not force:
            raise TaskFailed(f"directory is not empty: {path}") from exc
        raise TaskFailed(f"could not remove {path}: {exc}") from exc
    return ApplyOutcome(changed=True, summary=summary)


def _write_bytes(
    ctx: TaskContext,
    path: Path,
    content: bytes,
    mode: int,
    owner: str | int | None,
    group: str | int | None,
    *,
    sudo: bool,
) -> None:
    if privileged(ctx, sudo=sudo):
        worker_request(
            ctx,
            "write",
            path=str(path),
            content=content,
            mode=mode,
            owner=owner,
            group=group,
        )
        return

    try:
        write_path(path, content, mode=mode, owner=owner, group=group)
    except ValueError as exc:
        raise TaskFailed(str(exc)) from exc
    except OSError as exc:
        raise TaskFailed(f"could not write {path}: {exc}") from exc


def emit_diff(ctx: TaskContext, path: Path, old: bytes | None, new: bytes) -> None:
    """Buffer a unified diff for the current task when ``--diff`` is active."""
    if not ctx.diff or ctx.output is None:
        return
    try:
        old_text = (old or b"").decode()
        new_text = new.decode()
    except UnicodeDecodeError:
        return
    diff = difflib.unified_diff(
        old_text.splitlines(),
        new_text.splitlines(),
        fromfile=f"{path} (current)",
        tofile=f"{path} (new)",
        lineterm="",
    )
    for item in diff:
        ctx.add_diff(item)
