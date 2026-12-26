"""Standard-library-only filesystem primitives shared by modules and the worker.

These functions operate on plain paths and return plain data; they know nothing
about ``TaskContext``, dry runs, or recorded results. The privileged worker
embeds this module's source, so keep the imports standard-library-only and
avoid package imports. For context-aware operations, use
:mod:`kitup._utils.file_actions`.
"""

import contextlib
import errno
import grp
import hashlib
import os
import pwd
import shutil
import stat
import tempfile
from collections.abc import Callable
from functools import cache
from typing import TYPE_CHECKING, Any, BinaryIO, Final

if TYPE_CHECKING:
    from _hashlib import HASH


@cache
def resolve_owner(owner: str | int | None) -> int | None:
    """Resolve an optional user name to a numeric UID."""
    if owner is None or isinstance(owner, int):
        return owner
    try:
        return pwd.getpwnam(owner).pw_uid
    except KeyError as exc:
        raise ValueError(f"unknown user: {owner}") from exc


@cache
def resolve_group(group: str | int | None) -> int | None:
    """Resolve an optional group name to a numeric GID."""
    if group is None or isinstance(group, int):
        return group
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise ValueError(f"unknown group: {group}") from exc


def stat_path(path: str | os.PathLike[str], *, follow: bool = False) -> dict[str, Any] | None:
    """Return file metadata, or ``None`` when the path does not exist."""
    try:
        info = os.stat(path) if follow else os.lstat(path)
    except FileNotFoundError:
        return None
    result: dict[str, Any] = {
        "exists": True,
        "is_dir": stat.S_ISDIR(info.st_mode),
        "is_symlink": stat.S_ISLNK(info.st_mode),
        "is_file": stat.S_ISREG(info.st_mode),
        "mode": stat.S_IMODE(info.st_mode),
        "uid": info.st_uid,
        "gid": info.st_gid,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
    }
    if result["is_symlink"]:
        result["link"] = os.readlink(path)
    return result


CHUNK_SIZE: Final = 1024 * 1024
_NOT_REGULAR_ERRNOS: Final = frozenset(
    {
        errno.EISDIR,
        errno.ENOTDIR,
        errno.ELOOP,
        errno.ENXIO,
        errno.ENODEV,
    }
)


def _open_regular(path: str | os.PathLike[str]) -> BinaryIO:
    """Open a regular file without following symlinks or blocking on FIFOs."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in _NOT_REGULAR_ERRNOS:
            raise ValueError(f"not a regular file: {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise ValueError(f"not a regular file: {path}")
        return os.fdopen(handle, "rb")
    except BaseException:
        os.close(handle)
        raise


def read_regular_path(path: str | os.PathLike[str]) -> bytes:
    """Read a regular file as bytes, rejecting symlinks and special files."""
    with _open_regular(path) as stream:
        return stream.read()


def _streams_equal(left: BinaryIO, right: BinaryIO) -> bool:
    while True:
        left_chunk = left.read(CHUNK_SIZE)
        right_chunk = right.read(CHUNK_SIZE)
        if left_chunk != right_chunk:
            return False
        if not left_chunk:
            return True


def compare_paths(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> bool:
    """Return whether two regular files have identical content."""
    with _open_regular(source) as left, _open_regular(destination) as right:
        return _streams_equal(left, right)


def apply_metadata(
    path: str | os.PathLike[str],
    mode: int | None,
    owner: str | int | None,
    group: str | int | None,
    info: dict[str, Any] | None = None,
    *,
    preserve: bool = False,
) -> None:
    """Apply ownership and mode to a path, optionally preserving owner/group.

    Symlinks are rejected rather than followed; a fresh ``lstat`` narrows the
    stat-to-act race window.
    """
    current = stat_path(path)
    if current is not None and current["is_symlink"]:
        raise ValueError(f"metadata target is a symlink: {path}")
    if info is None:
        info = current
    uid = resolve_owner(owner)
    gid = resolve_group(group)
    if preserve and info is not None:
        if uid is None:
            uid = info["uid"]
        if gid is None:
            gid = info["gid"]
    if uid is not None or gid is not None:
        os.chown(path, -1 if uid is None else uid, -1 if gid is None else gid)
    if mode is not None:
        os.chmod(path, mode)
    elif info is not None:
        os.chmod(path, info["mode"])


def _resolve_file_mode(info: dict[str, Any] | None, mode: int | None, *, default: int = 0o644) -> int:
    """Resolve an explicit mode, an existing file mode, or a default."""
    if mode is not None:
        return mode
    if info is not None and not info["is_symlink"]:
        return int(info["mode"])
    return default


class TempFileError(OSError):
    """Raised when a staging temporary file cannot be created."""


def stage_path(
    directory: str | os.PathLike[str],
    writer: Callable[[BinaryIO], None],
    *,
    prefix: str = ".kitup-",
    suffix: str = ".tmp",
) -> str:
    """Write a temporary file in ``directory`` and return its path.

    The caller owns the returned path and must install or remove it. The file is
    removed when ``writer`` raises. ``TempFileError`` reports a directory that
    cannot hold the temporary file; write errors propagate unchanged.
    """
    try:
        handle, temp_name = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    except OSError as exc:
        raise TempFileError(f"could not create a temporary file in {directory}: {exc}") from exc
    try:
        with os.fdopen(handle, "wb") as stream:
            writer(stream)
            stream.flush()
        return temp_name
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def atomic_write_path(
    path: str | os.PathLike[str],
    writer: Callable[[BinaryIO], None],
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
    default_mode: int = 0o644,
    info: dict[str, Any] | None = None,
) -> None:
    """Atomically replace a path using a callback that writes a binary stream.

    Existing mode, ownership, and extended attributes are preserved unless
    overridden; timestamps are not, so replaced content gets a fresh mtime.
    Preservation failures raise rather than being ignored. The temporary file
    is created beside the destination and replaced into place after ``writer``
    returns and the stream is flushed. ``info`` is an existing stat result for
    ``path`` when the caller already has one.
    """
    if info is None:
        info = stat_path(path)
    if info is not None and info["is_dir"]:
        raise IsADirectoryError(path)

    resolved_mode = _resolve_file_mode(info, mode, default=default_mode)
    parent = os.path.dirname(path) or "."
    temp = stage_path(parent, writer, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        _apply_replacement_metadata(path, temp, info, resolved_mode, owner, group)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def write_path(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
) -> None:
    """Atomically write bytes, preserving mode, ownership, and extended attributes."""

    def write(stream: BinaryIO) -> None:
        stream.write(data)

    atomic_write_path(path, write, mode=mode, owner=owner, group=group)


def write_stream_path(
    path: str | os.PathLike[str],
    source: BinaryIO,
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
    info: dict[str, Any] | None = None,
) -> None:
    """Atomically replace a path with the contents of a binary stream."""

    def write(stream: BinaryIO) -> None:
        shutil.copyfileobj(source, stream, CHUNK_SIZE)

    atomic_write_path(path, write, mode=mode, owner=owner, group=group, info=info)


def copy_path(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
) -> None:
    """Atomically copy a regular file, defaulting to the source mode."""
    source_info = stat_path(source)
    if source_info is None or source_info["is_symlink"] or not source_info["is_file"]:
        raise ValueError(f"copy source is not a regular file: {source}")
    info = stat_path(destination)
    if info is not None:
        if info["is_dir"]:
            raise IsADirectoryError(destination)
        if not info["is_symlink"] and not info["is_file"]:
            raise ValueError(f"copy destination is not a regular file: {destination}")
    with _open_regular(source) as stream:
        resolved_mode = stat.S_IMODE(os.fstat(stream.fileno()).st_mode) if mode is None else mode
        write_stream_path(destination, stream, mode=resolved_mode, owner=owner, group=group, info=info)


def move_path(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Move a regular file, copying across filesystems when necessary.

    Symlink sources, directories, and symlink destinations are rejected.
    """
    source_info = stat_path(source)
    if source_info is None or source_info["is_symlink"] or not source_info["is_file"]:
        raise ValueError(f"move source is not a regular file: {source}")
    info = stat_path(destination)
    if info is not None:
        if info["is_dir"]:
            raise IsADirectoryError(destination)
        if info["is_symlink"]:
            raise ValueError(f"move destination is a symlink: {destination}")
    shutil.move(source, destination)


def replace_path(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
    default_mode: int = 0o644,
) -> None:
    """Atomically replace ``destination`` with ``source``.

    ``source`` must be on the same filesystem as ``destination``. Existing
    destination mode, ownership, and extended attributes are preserved unless
    overridden; timestamps are not. New destinations use ``default_mode`` when
    no mode is given.
    """
    source_info = stat_path(source)
    if source_info is None or source_info["is_symlink"] or not source_info["is_file"]:
        raise ValueError(f"replace source is not a regular file: {source}")
    info = stat_path(destination)
    if info is not None and info["is_dir"]:
        raise IsADirectoryError(destination)
    resolved_mode = _resolve_file_mode(info, mode, default=default_mode)
    _apply_replacement_metadata(destination, source, info, resolved_mode, owner, group)
    os.replace(source, destination)


def _copy_xattrs(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Copy extended attributes from ``source`` to ``destination``.

    Attributes the destination filesystem cannot store are skipped, and
    filesystems without extended attribute support are tolerated entirely:
    there is nothing to preserve. Any other failure raises, so a replacement
    never silently drops security metadata such as SELinux contexts or ACLs
    when the filesystem could have stored them.
    """
    try:
        names = os.listxattr(source, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.ENODATA, errno.EINVAL):
            return
        raise
    for name in names:
        try:
            value = os.getxattr(source, name, follow_symlinks=False)
            os.setxattr(destination, name, value, follow_symlinks=False)
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                # The destination filesystem cannot store this attribute,
                # so no preservable metadata was lost.
                continue
            exc.add_note(f"while preserving extended attribute {name!r}")
            raise


def _apply_replacement_metadata(
    path: str | os.PathLike[str],
    temp: str | os.PathLike[str],
    info: dict[str, Any] | None,
    mode: int,
    owner: str | int | None,
    group: str | int | None,
) -> None:
    if info is not None and not info["is_symlink"]:
        # Copy extended attributes before chmod: setxattr fails on read-only files.
        _copy_xattrs(path, temp)
        apply_metadata(temp, mode, owner, group, info, preserve=True)
        return
    apply_metadata(temp, mode, owner, group)


def hasher_for(algorithm: str) -> HASH:
    """Return a hasher for ``algorithm``, rejecting unsupported algorithms."""
    try:
        hasher = hashlib.new(algorithm)
    except ValueError as exc:
        raise ValueError(f"unsupported checksum algorithm: {algorithm}") from exc
    if hasher.digest_size <= 0:
        raise ValueError(f"unsupported checksum algorithm: {algorithm}")
    return hasher


def digest_path(path: str | os.PathLike[str], algorithm: str) -> str:
    """Return a hex digest for a regular file, streaming its contents; symlinks are rejected."""
    digest = hasher_for(algorithm)
    with _open_regular(path) as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mkdir_path(
    path: str | os.PathLike[str],
    *,
    mode: int | None = None,
    owner: str | int | None = None,
    group: str | int | None = None,
) -> None:
    """Create one directory and apply metadata."""
    os.mkdir(path)
    if mode is not None or owner is not None or group is not None:
        apply_metadata(path, mode, owner, group, preserve=False)


def symlink_path(target: str, path: str | os.PathLike[str]) -> None:
    """Atomically create or replace a symlink."""
    info = stat_path(path)
    if info is not None and info["is_dir"] and not info["is_symlink"]:
        raise IsADirectoryError(path)

    parent = os.path.dirname(path) or "."
    handle, temp = tempfile.mkstemp(
        dir=parent,
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
    )
    os.close(handle)
    try:
        os.unlink(temp)
        os.symlink(target, temp)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def remove_path(path: str | os.PathLike[str], *, force: bool = False) -> None:
    """Remove a file, symlink, or directory."""
    info = stat_path(path)
    if info is None:
        return
    if info["is_dir"] and not info["is_symlink"]:
        if force:
            shutil.rmtree(path)
        else:
            os.rmdir(path)
    else:
        os.unlink(path)
