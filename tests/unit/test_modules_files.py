import os
import re
import stat

import pytest

from kitup.errors import TaskFailed
from kitup.modules import files
from kitup.modules.files.block import BlockResult
from kitup.modules.files.files import CopyResult, DirectoryResult, FileResult, MoveResult, SymlinkResult
from kitup.modules.files.ini import IniResult
from kitup.modules.files.line import LineResult
from kitup.modules.files.toml import TomlResult
from kitup.privileged.protocol import Response
from kitup.registry import Bundle
from kitup.utils import file_actions
from kitup.utils.file_primitives import stat_path

from .helpers import FakeSudo, call_data, make_context, plain_output, privileged_context


def context(tmp_path, *, dry_run=False, diff=False):
    return make_context(
        tmp_path,
        dry_run=dry_run,
        diff=diff,
        output=plain_output(),
    )


def record_reads(monkeypatch):
    """Record the paths whose content is read through ``file_actions``."""
    reads = []
    read_bytes = file_actions.read_bytes

    def record(ctx, path, info, *, sudo):
        reads.append(path)
        return read_bytes(ctx, path, info, sudo=sudo)

    monkeypatch.setattr(file_actions, "read_bytes", record)
    return reads


def test_file_creates_file_and_is_idempotent(tmp_path):
    path = tmp_path / "example.conf"
    ctx = context(tmp_path)

    files.file(path, content="value = 1\n", mode=0o600)

    assert path.read_text() == "value = 1\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], FileResult)
    assert ctx.changes[0].action == "files.file"
    assert ctx.changes[0].path == str(path)

    files.file(path, content="value = 1\n", mode=0o600)
    assert len(ctx.changes) == 1
    assert len(ctx.calls) == 2
    assert isinstance(ctx.calls[1], FileResult)
    assert ctx.calls[1].changed is False


def test_file_accepts_octal_string_mode_and_is_idempotent(tmp_path):
    for mode in ("0600", "600", "0o600"):
        path = tmp_path / f"example-{mode}.conf"
        ctx = context(tmp_path)

        files.file(path, content="value = 1\n", mode=mode)

        assert stat.S_IMODE(path.stat().st_mode) == 0o600, f"mode {mode}"
        assert len(ctx.changes) == 1, f"mode {mode}"

        files.file(path, content="value = 1\n", mode=mode)
        assert len(ctx.changes) == 1, f"mode {mode}"
        assert ctx.calls[-1].changed is False, f"mode {mode}"


def test_directory_accepts_octal_string_mode(tmp_path):
    path = tmp_path / "private"
    ctx = context(tmp_path)

    files.directory(path, mode="0700")

    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert len(ctx.changes) == 1


def test_file_preserves_ownership_and_extended_attributes(tmp_path):
    path = tmp_path / "metadata"
    path.write_text("old\n")
    try:
        os.setxattr(path, "user.kitup-test", b"value")
    except OSError:
        pytest.skip("user xattrs are not supported")
    uid = path.stat().st_uid
    context(tmp_path)

    files.file(path, content="new\n")

    assert path.stat().st_uid == uid
    assert os.getxattr(path, "user.kitup-test") == b"value"


def test_file_dry_run_reports_without_writing(tmp_path):
    path = tmp_path / "example.conf"
    ctx = context(tmp_path, dry_run=True)

    result = files.file(path, content="value = 1\n")

    assert not path.exists()
    assert len(ctx.changes) == 1
    assert isinstance(result, FileResult)
    assert result.action == "files.file"
    assert result.changed is True


def test_dry_run_validates_metadata_identities(tmp_path):
    source = tmp_path / "source"
    source.write_text("data\n")
    existing_file = tmp_path / "existing"
    existing_file.write_text("data\n")
    existing_file.chmod(0o644)
    existing_dir = tmp_path / "existing-dir"
    existing_dir.mkdir()

    for owner, group, message in [
        ("kitup-missing-user", None, "unknown user"),
        (None, "kitup-missing-group", "unknown group"),
    ]:
        ctx = context(tmp_path, dry_run=True)
        calls = [
            lambda owner=owner, group=group: files.file(
                tmp_path / "new-file",
                content="data\n",
                owner=owner,
                group=group,
            ),
            lambda owner=owner, group=group: files.file(
                existing_file,
                content="data\n",
                mode=0o600,
                owner=owner,
                group=group,
            ),
            lambda owner=owner, group=group: files.copy(source, tmp_path / "new-copy", owner=owner, group=group),
            lambda owner=owner, group=group: files.directory(tmp_path / "new-dir", owner=owner, group=group),
            lambda owner=owner, group=group: files.directory(
                existing_dir,
                mode=0o700,
                owner=owner,
                group=group,
            ),
        ]

        for call in calls:
            with pytest.raises(TaskFailed, match=message):
                call()

        assert ctx.changes == [], (owner, group)
        assert not (tmp_path / "new-file").exists(), (owner, group)
        assert not (tmp_path / "new-copy").exists(), (owner, group)
        assert not (tmp_path / "new-dir").exists(), (owner, group)


def test_file_replaces_symlink_without_following_it(tmp_path):
    target = tmp_path / "target"
    target.write_text("target content\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    context(tmp_path)

    files.file(link, content="managed content\n")

    assert not link.is_symlink()
    assert link.read_text() == "managed content\n"
    assert target.read_text() == "target content\n"


def test_file_requires_parent_directory(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="parent directory"):
        files.file(tmp_path / "missing" / "file", content="content")


def test_dry_run_allows_a_parent_created_by_an_earlier_task(tmp_path):
    # Mirrors a bundle that creates a directory and then writes into it: the
    # dry run must not fail just because the directory does not exist yet.
    directory = tmp_path / "plugins"
    source = tmp_path / "source"
    source.write_text("data\n")
    ctx = context(tmp_path, dry_run=True)

    files.directory(directory)
    files.file(directory / "init.zsh", content="setopt\n")
    files.copy(source, directory / "plugin.zsh")
    files.symlink("init.zsh", directory / "link")

    assert not directory.exists()
    assert len(ctx.changes) == 4
    assert all(change.changed for change in ctx.changes)


def test_file_refuses_directory_in_both_states(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="directory"):
        files.file(tmp_path, content="content")
    with pytest.raises(TaskFailed, match="directory"):
        files.file(tmp_path, state="absent")


def test_file_without_content_preserves_existing_content_and_mode(tmp_path):
    path = tmp_path / "existing"
    path.write_text("keep me\n")
    path.chmod(0o600)
    ctx = context(tmp_path)

    files.file(path)

    assert path.read_text() == "keep me\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ctx.changes == []
    assert len(ctx.calls) == 1
    assert isinstance(ctx.calls[0], FileResult)
    assert ctx.calls[0].changed is False
    assert ctx.calls[0].summary == f"ensure file {path}"


def test_file_new_file_uses_default_mode(tmp_path):
    path = tmp_path / "new"
    context(tmp_path)

    files.file(path, content="x\n")

    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_file_without_content_refuses_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("data\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    context(tmp_path)

    with pytest.raises(TaskFailed, match="symlink"):
        files.file(link)

    assert link.is_symlink()
    assert target.read_text() == "data\n"


def test_privileged_file_operations_use_worker(tmp_path):
    path = tmp_path / "root-owned.conf"
    directory = tmp_path / "root-owned-dir"
    ctx = privileged_context(tmp_path)

    try:
        files.file(path, content="one\n", mode=0o600, sudo=True)
        files.line(path, "two", sudo=True)
        files.directory(directory, mode=0o700, sudo=True)
        files.directory(directory, state="absent", sudo=True)
        files.file(path, state="absent", sudo=True)

        assert ctx.sudo.refresh_count > 0
        assert not path.exists()
        assert not directory.exists()
    finally:
        ctx.close()


def test_privileged_symlink_copy_and_metadata_use_worker(tmp_path):
    ctx = privileged_context(tmp_path)
    source = tmp_path / "source"
    source.write_text("data\n")
    dest = tmp_path / "dest"
    link = tmp_path / "link"

    try:
        files.copy(source, dest, sudo=True)
        files.symlink(dest, link, sudo=True)
        files.file(dest, mode=0o600, sudo=True)

        assert dest.read_text() == "data\n"
        assert link.is_symlink()
        assert link.resolve() == dest
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    finally:
        ctx.close()


def test_file_without_content_creates_an_empty_file(tmp_path):
    path = tmp_path / "new"
    ctx = privileged_context(tmp_path)

    try:
        files.file(path, sudo=True)
    finally:
        ctx.close()

    assert path.read_text() == ""
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


class ReadFailureWorker:
    """Simulate a privileged worker whose snapshot action fails."""

    def request(self, request, *, content=None):
        if request.action == "snapshot":
            raise TaskFailed("privileged worker read failed: simulated")
        if request.action == "stat":
            return Response(result=stat_path(request.params["path"]) or {"exists": False})
        return Response(result={})


def test_privileged_read_failure_does_not_rewrite_file(tmp_path):
    path = tmp_path / "example"
    path.write_text("keep me\n")
    ctx = make_context(tmp_path, sudo=FakeSudo())
    ctx.privileged_worker = ReadFailureWorker()  # type: ignore[assignment]

    with pytest.raises(TaskFailed, match="read failed"):
        files.line(path, "new line", sudo=True)

    assert path.read_text() == "keep me\n"


class RemoveFailureWorker:
    """Simulate a privileged worker whose remove action fails."""

    def request(self, request, *, content=None):
        if request.action == "stat":
            return Response(result=stat_path(request.params["path"]) or {"exists": False})
        if request.action == "remove":
            raise TaskFailed("privileged worker remove failed: directory not empty")
        return Response(result={})


def test_privileged_remove_reports_a_friendly_error(tmp_path):
    path = tmp_path / "dir"
    path.mkdir()
    (path / "file").write_text("keep\n")
    ctx = make_context(tmp_path, sudo=FakeSudo())
    ctx.privileged_worker = RemoveFailureWorker()  # type: ignore[assignment]

    with pytest.raises(TaskFailed, match="directory is not empty"):
        files.directory(path, state="absent", sudo=True)

    assert (path / "file").read_text() == "keep\n"


def test_unprivileged_file_operations_do_not_request_credentials(tmp_path):
    path = tmp_path / "user-owned.conf"
    sudo = FakeSudo()
    make_context(tmp_path, sudo=sudo)

    files.file(path, content="value\n")

    assert path.read_text() == "value\n"
    assert sudo.refresh_count == 0


def test_file_absent_removes_file(tmp_path):
    path = tmp_path / "obsolete"
    path.write_text("old\n")
    target = tmp_path / "target"
    target.write_text("keep\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    broken = tmp_path / "broken"
    broken.symlink_to(tmp_path / "missing")
    ctx = context(tmp_path)

    result = files.file(path, state="absent")
    files.file(link, state="absent")
    files.file(broken, state="absent")

    assert not path.exists()
    assert not link.is_symlink()
    assert not broken.is_symlink()
    assert target.read_text() == "keep\n"
    assert len(ctx.changes) == 3
    assert isinstance(result, FileResult)
    assert result.action == "files.file"
    assert result.path == str(path)


def test_file_invalid_state_is_an_error(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="invalid file state"):
        files.file(tmp_path / "file", state="unknown")


def test_invalid_arguments_are_rejected(tmp_path):
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="file path must not be empty"):
        files.file("")
    with pytest.raises(TaskFailed, match="owner must not be empty"):
        files.file(tmp_path / "file", content="x", owner="")
    with pytest.raises(TaskFailed, match="group must not be empty"):
        files.directory(tmp_path / "dir", group="  ")
    with pytest.raises(TaskFailed, match="copy source must not be empty"):
        files.copy("", tmp_path / "dest")
    with pytest.raises(TaskFailed, match="copy destination must not be empty"):
        files.copy(tmp_path / "source", "")
    with pytest.raises(TaskFailed, match="directory path must not be empty"):
        files.directory("")
    with pytest.raises(TaskFailed, match="symlink target must not be empty"):
        files.symlink("", tmp_path / "link")
    with pytest.raises(TaskFailed, match="line must not contain line breaks"):
        files.line(tmp_path / "file", "one\ntwo")
    with pytest.raises(TaskFailed, match="block marker must not contain line breaks"):
        files.block(tmp_path / "file", "bad\nmarker", "content")

    for keyword, value in (
        ("sudo", 1),
        ("force", "yes"),
    ):
        with pytest.raises(TaskFailed, match="must be a boolean"):
            files.directory(tmp_path / "dir", **{keyword: value})

    for mode in (True, -1, 0o10000, "0899", "rw-r--r--"):
        with pytest.raises(TaskFailed, match="mode"):
            files.file(tmp_path / "file", content="x", mode=mode)
    for owner in (True, -1):
        with pytest.raises(TaskFailed, match="owner"):
            files.file(tmp_path / "file", content="x", owner=owner)
    for group in (True, -1):
        with pytest.raises(TaskFailed, match="group"):
            files.file(tmp_path / "file", content="x", group=group)

    assert ctx.changes == []
    assert not (tmp_path / "file").exists()


def test_line_add_replace_and_remove(tmp_path):
    path = tmp_path / "lines"
    path.write_text("one\ntwo\nthree\n")
    ctx = context(tmp_path)

    files.line(path, "four")
    assert path.read_text().endswith("four\n")

    files.line(path, "TWO", match=r"^two$")
    assert "TWO\n" in path.read_text()

    files.line(path, "four", state="absent")
    assert "four" not in path.read_text()

    count = len(ctx.changes)
    files.line(path, "TWO", match=r"^TWO$")
    assert len(ctx.changes) == count
    assert isinstance(ctx.calls[-1], LineResult)
    assert ctx.calls[-1].summary == f"ensure line in {path}"


def test_line_absent_on_a_missing_file_is_a_noop_and_creates_nothing(tmp_path):
    missing = tmp_path / "missing.conf"
    ctx = context(tmp_path)

    result = files.line(missing, "x", state="absent")

    assert isinstance(result, LineResult)
    assert result.action == "files.line"
    assert result.path == str(missing)
    assert result.changed is False
    assert not missing.exists()
    assert ctx.changes == []
    assert ctx.calls[0].summary == f"ensure line is absent from {missing}"


def test_line_rejects_invalid_match_regex(tmp_path):
    path = tmp_path / "lines"
    path.write_text("one\n")
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="invalid line match"):
        files.line(path, "one", match="[")

    assert path.read_text() == "one\n"
    assert ctx.changes == []


def test_line_appends_after_missing_final_newline(tmp_path):
    path = tmp_path / "lines"
    path.write_text("one\ntwo\nthree")
    ctx = context(tmp_path)

    files.line(path, "four")

    assert path.read_text() == "one\ntwo\nthree\nfour\n"

    count = len(ctx.changes)
    files.line(path, "four")
    assert len(ctx.changes) == count
    assert ctx.calls[-1].summary == f"ensure line in {path}"


def test_line_match_replace_converges_when_replacement_does_not_match(tmp_path):
    path = tmp_path / "lines"
    path.write_text("# old setting\nother=bar\n")
    ctx = context(tmp_path)

    files.line(path, "new=value", match=r"^#")
    assert path.read_text() == "new=value\nother=bar\n"

    count = len(ctx.changes)
    files.line(path, "new=value", match=r"^#")
    assert path.read_text() == "new=value\nother=bar\n"
    assert len(ctx.changes) == count
    assert ctx.calls[-1].summary == f"ensure line in {path}"


def test_line_match_appends_once_when_nothing_matches(tmp_path):
    path = tmp_path / "lines"
    path.write_text("one\ntwo\n")
    ctx = context(tmp_path)

    files.line(path, "three", match=r"^#")
    assert path.read_text() == "one\ntwo\nthree\n"

    count = len(ctx.changes)
    files.line(path, "three", match=r"^#")
    assert path.read_text() == "one\ntwo\nthree\n"
    assert len(ctx.changes) == count
    assert ctx.calls[-1].summary == f"ensure line in {path}"


def test_line_match_dry_run_recognizes_present_line(tmp_path):
    path = tmp_path / "lines"
    path.write_text("new=value\nother=bar\n")
    ctx = context(tmp_path, dry_run=True)

    files.line(path, "new=value", match=r"^#")

    assert path.read_text() == "new=value\nother=bar\n"
    assert ctx.changes == []
    assert ctx.calls[-1].summary == f"ensure line in {path}"


def test_file_refuses_fifo(tmp_path):
    path = tmp_path / "fifo"
    os.mkfifo(path)

    with pytest.raises(TaskFailed, match="not a regular file"):
        context(tmp_path)
        files.file(path)


def test_block_add_update_and_remove(tmp_path):
    path = tmp_path / "block"
    path.write_text("before\n")
    ctx = context(tmp_path)

    files.block(path, "managed", "one\n")
    assert "# BEGIN managed\none\n# END managed\n" in path.read_text()

    files.block(path, "managed", "two\n")
    assert "one" not in path.read_text()
    assert "two\n" in path.read_text()

    files.block(path, "managed", "two\n")
    assert isinstance(ctx.calls[-1], BlockResult)
    assert ctx.calls[-1].action == "files.block"
    assert ctx.calls[-1].path == str(path)
    assert ctx.calls[-1].summary == f"ensure managed block in {path}"

    files.block(path, "managed", "", state="absent")
    assert "managed" not in path.read_text()

    files.block(path, "managed", "", state="absent")
    assert isinstance(ctx.calls[-1], BlockResult)
    assert ctx.calls[-1].summary == f"ensure managed block is absent from {path}"


def test_block_missing_end_marker_is_an_error(tmp_path):
    path = tmp_path / "block"
    path.write_text("# BEGIN managed\n")

    with pytest.raises(TaskFailed, match="malformed"):
        context(tmp_path)
        files.block(path, "managed", "content")


def test_line_crlf_endings_match_and_remove_cleanly(tmp_path):
    path = tmp_path / "lines"
    path.write_bytes(b"one\r\ntwo\r\n")
    context(tmp_path)

    result = files.line(path, "two")
    assert isinstance(result, LineResult)
    assert result.changed is False
    assert result.summary == f"ensure line in {path}"
    assert path.read_bytes() == b"one\r\ntwo\r\n"

    files.line(path, "two", state="absent")
    assert path.read_bytes() == b"one\r\n"


def test_block_crlf_endings_find_markers_and_remove_cleanly(tmp_path):
    path = tmp_path / "block"
    path.write_bytes(b"before\r\n# BEGIN managed\r\nold\r\n# END managed\r\n")
    ctx = context(tmp_path)

    files.block(path, "managed", "new\n")
    text = path.read_bytes()
    assert text.count(b"# BEGIN managed") == 1
    assert b"old" not in text
    assert b"new\n" in text

    count = len(ctx.changes)
    files.block(path, "managed", "new\n")
    assert len(ctx.changes) == count

    files.block(path, "managed", "", state="absent")
    assert path.read_bytes() == b"before\r\n"


def test_directory_creates_and_is_idempotent(tmp_path):
    path = tmp_path / "newdir"
    ctx = context(tmp_path)

    files.directory(path, mode=0o700)
    assert path.is_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], DirectoryResult)
    assert ctx.changes[0].action == "files.directory"
    assert ctx.changes[0].path == str(path)

    files.directory(path, mode=0o700)
    assert len(ctx.changes) == 1
    assert isinstance(ctx.calls[-1], DirectoryResult)
    assert ctx.calls[-1].summary == f"ensure directory {path}"


def test_directory_refuses_file_in_both_states(tmp_path):
    path = tmp_path / "file"
    path.write_text("x")
    context(tmp_path)

    with pytest.raises(TaskFailed, match="not a directory"):
        files.directory(path)
    with pytest.raises(TaskFailed, match="not a directory"):
        files.directory(path, state="absent")


def test_directory_preserves_existing_mode_by_default(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    path.chmod(0o700)
    ctx = context(tmp_path)

    files.directory(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert ctx.changes == []


def test_directory_parents_creates_missing_ancestors(tmp_path):
    path = tmp_path / "one" / "two" / "three"
    ctx = context(tmp_path)

    result = files.directory(path, mode=0o700, parents=True)

    assert path.is_dir()
    for directory in (tmp_path / "one", tmp_path / "one" / "two", path):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert len(ctx.changes) == 1
    assert isinstance(result, DirectoryResult)
    assert result.summary == f"mkdir -p {path}"

    files.directory(path, mode=0o700, parents=True)
    assert len(ctx.changes) == 1
    assert isinstance(ctx.calls[-1], DirectoryResult)
    assert ctx.calls[-1].summary == f"ensure directory {path}"


def test_directory_parents_never_changes_existing_parent_modes(tmp_path):
    parent = tmp_path / "one" / "two"
    parent.mkdir(parents=True)
    (tmp_path / "one").chmod(0o750)
    parent.chmod(0o711)
    path = parent / "three"
    ctx = context(tmp_path)

    result = files.directory(path, mode=0o700, parents=True)

    assert stat.S_IMODE((tmp_path / "one").stat().st_mode) == 0o750
    assert stat.S_IMODE(parent.stat().st_mode) == 0o711
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert result.summary == f"mkdir {path}"

    files.directory(path, mode=0o700, parents=True)

    assert stat.S_IMODE((tmp_path / "one").stat().st_mode) == 0o750
    assert stat.S_IMODE(parent.stat().st_mode) == 0o711
    assert len(ctx.changes) == 1


def test_directory_parents_dry_run_creates_nothing(tmp_path):
    path = tmp_path / "one" / "two"
    context(tmp_path, dry_run=True)

    result = files.directory(path, parents=True)

    assert not (tmp_path / "one").exists()
    assert isinstance(result, DirectoryResult)
    assert result.changed
    assert result.summary == f"mkdir -p {path}"


def test_directory_parents_requires_present_state(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="parents"):
        files.directory(tmp_path / "dir", state="absent", parents=True)


def test_privileged_directory_parents_use_worker(tmp_path):
    path = tmp_path / "one" / "two"
    ctx = privileged_context(tmp_path)

    try:
        files.directory(path, mode=0o700, parents=True, sudo=True)

        assert stat.S_IMODE((tmp_path / "one").stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    finally:
        ctx.close()


def test_directory_absent_removes_empty_directory(tmp_path):
    path = tmp_path / "olddir"
    path.mkdir()
    ctx = context(tmp_path)

    result = files.directory(path, state="absent")

    assert not path.exists()
    assert len(ctx.changes) == 1
    assert isinstance(result, DirectoryResult)
    assert result.action == "files.directory"


def test_directory_absent_refuses_non_empty_directory(tmp_path):
    path = tmp_path / "full"
    path.mkdir()
    (path / "file").write_text("keep\n")

    with pytest.raises(TaskFailed, match="not empty"):
        context(tmp_path)
        files.directory(path, state="absent")

    assert (path / "file").exists()


def test_directory_absent_force_removes_non_empty_directory(tmp_path):
    path = tmp_path / "full"
    (path / "nested").mkdir(parents=True)
    (path / "nested" / "file").write_text("remove\n")
    ctx = context(tmp_path)

    files.directory(path, state="absent", force=True)

    assert not path.exists()
    assert len(ctx.changes) == 1


def test_directory_invalid_state_is_an_error(tmp_path):
    with pytest.raises(TaskFailed, match="invalid directory state"):
        context(tmp_path)
        files.directory(tmp_path / "dir", state="unknown")


def test_symlink_replaces_wrong_target_file_and_is_idempotent(tmp_path):
    wrong = tmp_path / "wrong"
    wrong.symlink_to("old")
    file_link = tmp_path / "file-link"
    file_link.write_text("old\n")
    ctx = context(tmp_path)

    result = files.symlink("new", wrong)
    files.symlink("new", file_link)
    assert wrong.readlink().as_posix() == "new"
    assert file_link.is_symlink()
    assert file_link.readlink().as_posix() == "new"
    assert isinstance(result, SymlinkResult)
    assert result.action == "files.symlink"
    assert result.path == str(wrong)
    assert result.target == "new"

    count = len(ctx.changes)
    unchanged = files.symlink("new", wrong)
    assert len(ctx.changes) == count
    assert isinstance(unchanged, SymlinkResult)
    assert unchanged.changed is False


def test_symlink_refuses_directory(tmp_path):
    link = tmp_path / "directory"
    link.mkdir()

    with pytest.raises(TaskFailed, match="directory"):
        context(tmp_path)
        files.symlink("new", link)


def test_copy_preserves_mode_and_is_idempotent(tmp_path):
    source = tmp_path / "source.sh"
    source.write_text("#!/bin/sh\n")
    source.chmod(0o755)
    dest = tmp_path / "dest.sh"
    ctx = context(tmp_path)

    files.copy(source, dest)

    assert dest.read_text() == source.read_text()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    assert isinstance(ctx.calls[-1], CopyResult)
    assert ctx.calls[-1].action == "files.copy"
    assert call_data(ctx.calls[-1]) == {"path": str(dest), "src": str(source)}

    count = len(ctx.changes)
    files.copy(source, dest)
    assert len(ctx.changes) == count
    assert isinstance(ctx.calls[-1], CopyResult)
    assert ctx.calls[-1].summary == f"ensure {dest} from {source}"


def test_copy_reconciles_metadata_when_content_is_equal(tmp_path):
    source = tmp_path / "source"
    source.write_text("data\n")
    source.chmod(0o644)
    dest = tmp_path / "dest"
    dest.write_text("data\n")
    dest.chmod(0o600)
    context(tmp_path)

    result = files.copy(source, dest)

    assert isinstance(result, CopyResult)
    assert result.changed is True
    assert result.summary == f"copy {source} -> {dest}"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o644

    result = files.copy(source, dest)
    assert isinstance(result, CopyResult)
    assert result.changed is False
    assert result.summary == f"ensure {dest} from {source}"


def test_copy_replaces_destination_symlink(tmp_path):
    source = tmp_path / "source"
    source.write_text("new\n")
    target = tmp_path / "target"
    target.write_text("old\n")
    dest = tmp_path / "dest"
    dest.symlink_to(target)
    context(tmp_path)

    files.copy(source, dest)

    assert not dest.is_symlink()
    assert dest.read_text() == "new\n"
    assert target.read_text() == "old\n"


def test_copy_reports_source_permission_errors(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_text("data\n")
    dest = tmp_path / "dest"
    context(tmp_path)
    real_open = os.open

    def deny(path, flags, *args, **kwargs):
        if os.fspath(path) == str(source):
            raise PermissionError(13, "Permission denied", str(source))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)

    with pytest.raises(TaskFailed, match="could not copy"):
        files.copy(source, dest)


def test_copy_rejects_non_regular_destinations(tmp_path):
    source = tmp_path / "source"
    source.write_text("data\n")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    for dry_run in (False, True):
        context(tmp_path, dry_run=dry_run)
        with pytest.raises(TaskFailed, match="destination is not a regular file"):
            files.copy(source, fifo)


def test_copy_into_directory_with_trailing_slash(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    context(tmp_path)

    files.copy(source, f"{dest_dir}/")

    assert (dest_dir / source.name).read_text() == "value\n"


def test_copy_resolves_sources_relative_to_the_bundle(tmp_path):
    bundle_dir = tmp_path / "bundles" / "base"
    (bundle_dir / "files").mkdir(parents=True)
    (bundle_dir / "files" / "bare.conf").write_text("bare\n")
    (bundle_dir / "nested").mkdir()
    (bundle_dir / "nested" / "relative.conf").write_text("relative\n")

    bundle = Bundle("base", path=bundle_dir)
    bundle.task("Task")(lambda: None)
    ctx = context(tmp_path)
    ctx.begin_task(bundle.tasks[0])

    files.copy("bare.conf", tmp_path / "bare.out")
    files.copy("nested/relative.conf", tmp_path / "relative.out")
    files.copy(bundle_dir / "nested" / "relative.conf", tmp_path / "absolute.out")

    assert (tmp_path / "bare.out").read_text() == "bare\n"
    assert (tmp_path / "relative.out").read_text() == "relative\n"
    assert (tmp_path / "absolute.out").read_text() == "relative\n"


def test_move_moves_file_and_is_idempotent(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    source.chmod(0o600)
    dest = tmp_path / "dest.conf"
    ctx = context(tmp_path)

    files.move(source, dest)

    assert not source.exists()
    assert dest.read_text() == "value\n"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], MoveResult)
    assert ctx.changes[0].action == "files.move"
    assert call_data(ctx.changes[0]) == {"dest": str(dest), "src": str(source)}

    files.move(source, dest)

    assert len(ctx.changes) == 1
    assert isinstance(ctx.calls[-1], MoveResult)
    assert ctx.calls[-1].summary == f"ensure {dest} is moved from {source}"


def test_move_replaces_destination_file(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("new\n")
    dest = tmp_path / "dest.conf"
    dest.write_text("old\n")
    ctx = context(tmp_path)

    files.move(source, dest)

    assert not source.exists()
    assert dest.read_text() == "new\n"
    assert len(ctx.changes) == 1


def test_move_sets_requested_mode(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    source.chmod(0o600)
    dest = tmp_path / "dest.conf"
    context(tmp_path)

    files.move(source, dest, mode=0o640)

    assert not source.exists()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o640


def test_move_reconciles_metadata_when_source_is_gone(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    dest = tmp_path / "dest.conf"
    context(tmp_path)
    files.move(source, dest)
    dest.chmod(0o600)

    ctx = context(tmp_path)
    files.move(source, dest, mode=0o640)

    assert stat.S_IMODE(dest.stat().st_mode) == 0o640
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], MoveResult)
    assert ctx.changes[0].action == "files.move"
    assert call_data(ctx.changes[0]) == {"dest": str(dest), "src": str(source)}

    unchanged = context(tmp_path)
    files.move(source, dest, mode=0o640)
    assert unchanged.changes == []


def test_move_dry_run_reports_without_moving(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    dest = tmp_path / "dest.conf"
    ctx = context(tmp_path, dry_run=True)

    result = files.move(source, dest)

    assert source.read_text() == "value\n"
    assert not dest.exists()
    assert len(ctx.changes) == 1
    assert isinstance(result, MoveResult)
    assert result.action == "files.move"


def test_move_dry_run_compares_metadata_against_the_source(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    source.chmod(0o600)
    dest = tmp_path / "dest.conf"

    # metadata already matching the source reports only the move
    context(tmp_path, dry_run=True)
    result = files.move(source, dest, mode=0o600)

    assert result.summary == f"move {source} -> {dest}"
    assert source.exists()
    assert not dest.exists()

    # differing metadata reports the metadata update as well
    context(tmp_path, dry_run=True)
    result = files.move(source, dest, mode=0o640)

    assert result.summary == f"move {source} -> {dest}; update metadata for {dest}"


def test_move_missing_source_without_destination_fails(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="does not exist"):
        files.move(tmp_path / "missing.conf", tmp_path / "dest.conf")


def test_move_rejects_directories_and_symlinks(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    source_dir = tmp_path / "source-dir"
    source_dir.mkdir()
    source_link = tmp_path / "source-link"
    source_link.symlink_to(source)
    dest_dir = tmp_path / "dest-dir"
    dest_dir.mkdir()
    dest_link = tmp_path / "dest-link"
    dest_link.symlink_to(tmp_path / "target")
    context(tmp_path)

    with pytest.raises(TaskFailed, match="directory"):
        files.move(source_dir, tmp_path / "dest.conf")
    with pytest.raises(TaskFailed, match="symlink"):
        files.move(source_link, tmp_path / "dest.conf")
    with pytest.raises(TaskFailed, match="destination is a directory"):
        files.move(source, dest_dir)
    with pytest.raises(TaskFailed, match="symlink"):
        files.move(source, dest_link)
    assert source.read_text() == "value\n"


def test_move_uses_privileged_worker(tmp_path):
    source = tmp_path / "source.conf"
    source.write_text("value\n")
    dest = tmp_path / "dest.conf"
    ctx = privileged_context(tmp_path)

    try:
        files.move(source, dest, sudo=True)
    finally:
        ctx.close()

    assert not source.exists()
    assert dest.read_text() == "value\n"


def test_ini_edit_scenarios_and_result_fields(tmp_path):
    # Replacing reports the action, summary, and call data; a second run is a no-op.
    path = tmp_path / "app.conf"
    path.write_text("[drinks]\nfav = tea\n")
    ctx = context(tmp_path)

    result = files.ini(path, section="drinks", option="fav", value="lemonade")

    assert path.read_text() == "[drinks]\nfav = lemonade\n"
    assert isinstance(result, IniResult)
    assert result.action == "files.ini"
    assert result.changed is True
    assert result.summary == f"set fav in [drinks] of {path}"
    assert result.path == str(path)
    assert result.section == "drinks"
    assert result.option == "fav"
    assert result.value == "lemonade"
    assert result.ini_action == "replaced"
    assert call_data(result) == {
        "path": str(path),
        "section": "drinks",
        "option": "fav",
        "value": "lemonade",
        "ini_action": "replaced",
    }

    result = files.ini(path, section="drinks", option="fav", value="lemonade")
    assert isinstance(result, IniResult)
    assert result.changed is False
    assert result.summary == f"ensure fav is lemonade in [drinks] of {path}"
    assert result.ini_action == "unchanged"
    assert call_data(result)["ini_action"] == "unchanged"
    assert len(ctx.changes) == 1

    # Every mutation reports the ini action and its arguments.
    path = tmp_path / "actions.conf"
    path.write_text("[s]\na = 1\n")
    context(tmp_path)

    result = files.ini(path, section="s", option="b", value="2")
    assert call_data(result) == {
        "path": str(path),
        "section": "s",
        "option": "b",
        "value": "2",
        "ini_action": "added",
    }

    result = files.ini(path, section="s", option="a", value="9")
    assert call_data(result)["ini_action"] == "replaced"

    result = files.ini(path, section="s", option="a", state="absent")
    assert call_data(result) == {
        "path": str(path),
        "section": "s",
        "option": "a",
        "value": None,
        "ini_action": "removed",
    }

    result = files.ini(path, section="s", state="absent")
    assert call_data(result)["ini_action"] == "removed"

    result = files.ini(path, section="s", state="absent")
    assert call_data(result) == {
        "path": str(path),
        "section": "s",
        "option": None,
        "value": None,
        "ini_action": "unchanged",
    }

    result = files.ini(path, option="pre", value="1")
    assert call_data(result) == {
        "path": str(path),
        "section": None,
        "option": "pre",
        "value": "1",
        "ini_action": "added",
    }

    # Spacing variants that already match are no-ops.
    path = tmp_path / "spacing.conf"
    path.write_text("[drinks]\nfav=lemonade\n")
    context(tmp_path)
    result = files.ini(path, section="drinks", option="fav", value="lemonade")
    assert path.read_text() == "[drinks]\nfav=lemonade\n"
    assert result.changed is False

    # Insertion at the end of a section body preserves the rest of the file.
    path = tmp_path / "insert.conf"
    path.write_text("# top\n[s]\na = 1\n\n# trailing\n[t]\nb = 2\n")
    files.ini(path, section="s", option="c", value="3")
    assert path.read_text() == "# top\n[s]\na = 1\nc = 3\n\n# trailing\n[t]\nb = 2\n"

    # Missing sections are appended; missing files are created with the default mode.
    path = tmp_path / "append.conf"
    path.write_text("[s]\na = 1\n")
    files.ini(path, section="t", option="b", value="2")
    assert path.read_text() == "[s]\na = 1\n[t]\nb = 2\n"

    fresh = tmp_path / "new.conf"
    files.ini(fresh, section="s", option="a", value="1")
    assert fresh.read_text() == "[s]\na = 1\n"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o644

    # The preamble is edited when section is None.
    path = tmp_path / "preamble.conf"
    path.write_text("a = 1\n[s]\nb = 2\n")
    files.ini(path, option="c", value="3")
    assert path.read_text() == "a = 1\nc = 3\n[s]\nb = 2\n"
    result = files.ini(path, option="c", value="3")
    assert result.changed is False
    assert result.summary == f"ensure c is 3 in {path}"

    # Duplicate option lines are collapsed.
    path = tmp_path / "duplicates.conf"
    path.write_text("[s]\na = 1\nb = 2\na = 9\n")
    files.ini(path, section="s", option="a", value="3")
    assert path.read_text() == "[s]\na = 3\nb = 2\n"

    # Only the first of duplicate sections is edited.
    path = tmp_path / "sections.conf"
    path.write_text("[Peer]\nPublicKey = aaa\n[Peer]\nPublicKey = bbb\n")
    files.ini(path, section="Peer", option="Endpoint", value="1.2.3.4:51820")
    assert path.read_text() == "[Peer]\nPublicKey = aaa\nEndpoint = 1.2.3.4:51820\n[Peer]\nPublicKey = bbb\n"
    files.ini(path, section="Peer", state="absent")
    assert path.read_text() == "[Peer]\nPublicKey = bbb\n"

    # Values may contain equals signs.
    path = tmp_path / "equals.conf"
    files.ini(path, section="s", option="filter", value="a=b=c")
    assert path.read_text() == "[s]\nfilter = a=b=c\n"
    result = files.ini(path, section="s", option="filter", value="a=b=c")
    assert result.changed is False

    # A no-op does not repair a missing final newline.
    path = tmp_path / "newline.conf"
    path.write_text("[s]\na = 1")
    result = files.ini(path, section="s", option="a", value="1")
    assert path.read_text() == "[s]\na = 1"
    assert result.changed is False


def test_ini_create_false_rejects_a_missing_file(tmp_path):
    context(tmp_path)

    with pytest.raises(TaskFailed, match="does not exist"):
        files.ini(tmp_path / "missing.conf", section="s", option="a", value="1", create=False)

    assert not (tmp_path / "missing.conf").exists()


def test_ini_absent_scenarios(tmp_path):
    path = tmp_path / "absent.conf"
    path.write_text("a = 0\n[s]\na = 1\nb = 2\n[t]\na = 3\n")
    context(tmp_path)
    result = files.ini(path, section="s", option="a", state="absent")
    assert path.read_text() == "a = 0\n[s]\nb = 2\n[t]\na = 3\n"
    assert result.changed is True
    assert result.summary == f"remove a from [s] of {path}"

    result = files.ini(path, section="s", option="a", state="absent")
    assert result.changed is False
    assert result.summary == f"ensure a is absent from [s] of {path}"

    path = tmp_path / "section.conf"
    path.write_text("pre\n[s]\na = 1\n\n[t]\nb = 2\n")
    context(tmp_path)
    result = files.ini(path, section="s", state="absent")
    assert path.read_text() == "pre\n[t]\nb = 2\n"
    assert result.summary == f"remove section [s] from {path}"

    result = files.ini(path, section="s", state="absent")
    assert result.changed is False
    assert result.summary == f"ensure section [s] is absent from {path}"

    # No matching section is a no-op.
    path = tmp_path / "nomatch.conf"
    path.write_text("[Peer]\nPublicKey = aaa\n")
    context(tmp_path)
    result = files.ini(path, section="Peer", match={"PublicKey": "zzz"}, option="Endpoint", state="absent")
    assert result.changed is False
    assert path.read_text() == "[Peer]\nPublicKey = aaa\n"
    result = files.ini(path, section="Peer", match={"PublicKey": "zzz"}, state="absent")
    assert result.changed is False
    assert path.read_text() == "[Peer]\nPublicKey = aaa\n"


def test_ini_match_scenarios(tmp_path):
    path = tmp_path / "wg0.conf"
    path.write_text(
        "[Peer]\nPublicKey = aaa\nAllowedIPs = 10.128.0.11/32\n[Peer]\nPublicKey = bbb\nAllowedIPs = 10.128.0.12/32\n"
    )
    ctx = context(tmp_path)
    result = files.ini(
        path,
        section="Peer",
        match={"AllowedIPs": r"10\.128\.0\.12/32"},
        option="Endpoint",
        value="10.0.0.2:51820",
    )
    assert path.read_text() == (
        "[Peer]\nPublicKey = aaa\nAllowedIPs = 10.128.0.11/32\n"
        "[Peer]\nPublicKey = bbb\nAllowedIPs = 10.128.0.12/32\nEndpoint = 10.0.0.2:51820\n"
    )
    assert call_data(result)["ini_action"] == "added"

    # second run is a no-op
    result = files.ini(
        path,
        section="Peer",
        match={r"Allowed.*": r"10\.128\.0\.12/32"},
        option="Endpoint",
        value="10.0.0.2:51820",
    )
    assert result.changed is False
    assert len(ctx.changes) == 1

    # regex key selects the right peer
    path = tmp_path / "regex.conf"
    path.write_text("[Peer]\nPublicKey = aaa\n[Peer]\nPublicKey = bbb\n")
    files.ini(path, section="Peer", match={r"Public.*": "bbb"}, option="Endpoint", value="1.2.3.4:51820")
    assert path.read_text() == "[Peer]\nPublicKey = aaa\n[Peer]\nPublicKey = bbb\nEndpoint = 1.2.3.4:51820\n"

    # first matching section wins
    path = tmp_path / "first.conf"
    path.write_text("[Peer]\nPublicKey = aaa\n[Peer]\nPublicKey = aaa\n")
    files.ini(path, section="Peer", match={"PublicKey": "aaa"}, option="Endpoint", value="1.2.3.4:51820")
    assert path.read_text() == "[Peer]\nPublicKey = aaa\nEndpoint = 1.2.3.4:51820\n[Peer]\nPublicKey = aaa\n"

    # creating via the matched option is idempotent
    path = tmp_path / "create.conf"
    path.write_text("[Interface]\nPrivateKey = xxxx\n")
    for _ in range(2):
        files.ini(path, section="Peer", match={"PublicKey": "bbbb"}, option="PublicKey", value="bbbb")
    assert path.read_text() == "[Interface]\nPrivateKey = xxxx\n[Peer]\nPublicKey = bbbb\n"


def test_ini_match_failure_scenarios(tmp_path):
    path = tmp_path / "wg0.conf"
    path.write_text("[Peer]\nPublicKey = aaa\n")
    ctx = context(tmp_path)

    # the appended section would hold only PublicKey = bbbb, which cannot satisfy
    # a match on AllowedIPs, so the call fails instead of duplicating every run
    with pytest.raises(TaskFailed, match="would not satisfy the match"):
        files.ini(path, section="Peer", match={"AllowedIPs": "10\\."}, option="PublicKey", value="bbbb")
    assert path.read_text() == "[Peer]\nPublicKey = aaa\n"
    assert ctx.changes == []

    path = tmp_path / "escape.conf"
    ctx = context(tmp_path)
    with pytest.raises(TaskFailed, match="would not satisfy the match"):
        files.ini(path, section="Peer", match={"PublicKey": "abc+def"}, option="PublicKey", value="abc+def")
    assert not path.exists()

    for _ in range(2):
        files.ini(
            path,
            section="Peer",
            match={"PublicKey": re.escape("abc+def")},
            option="PublicKey",
            value="abc+def",
        )
    assert path.read_text() == "[Peer]\nPublicKey = abc+def\n"
    assert len(ctx.changes) == 1

    path = tmp_path / "rotate.conf"
    path.write_text("[Peer]\nPublicKey = old\n")
    ctx = context(tmp_path)
    files.ini(path, section="Peer", match={"PublicKey": "old"}, option="PublicKey", value="new")
    assert path.read_text() == "[Peer]\nPublicKey = new\n"
    with pytest.raises(TaskFailed, match="would not satisfy the match"):
        files.ini(path, section="Peer", match={"PublicKey": "old"}, option="PublicKey", value="new")
    assert path.read_text() == "[Peer]\nPublicKey = new\n"
    assert len(ctx.changes) == 1


def test_ini_and_toml_validation_errors(tmp_path):
    # ini: malformed arguments are rejected before the file is touched.
    path = tmp_path / "app.conf"
    path.write_text("[s]\na = 1\n")
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="invalid ini state"):
        files.ini(path, section="s", option="a", value="1", state="unknown")
    with pytest.raises(TaskFailed, match="ini path must not be empty"):
        files.ini("", section="s", option="a", value="1")
    with pytest.raises(TaskFailed, match="ini section must not contain"):
        files.ini(path, section="[s]", option="a", value="1")
    with pytest.raises(TaskFailed, match="ini option must not contain"):
        files.ini(path, section="s", option="a=b", value="1")
    with pytest.raises(TaskFailed, match="ini option must not contain"):
        files.ini(path, section="s", option="a:b", value="1")
    with pytest.raises(TaskFailed, match="ini value must not contain"):
        files.ini(path, section="s", option="a", value="1\n2")
    with pytest.raises(TaskFailed, match="requires an option"):
        files.ini(path, section="s", value="1")
    with pytest.raises(TaskFailed, match="requires a value"):
        files.ini(path, section="s", option="a")
    with pytest.raises(TaskFailed, match="requires a section or an option"):
        files.ini(path, state="absent")
    with pytest.raises(TaskFailed, match="state 'absent' does not take a value"):
        files.ini(path, section="s", option="a", value="2", state="absent")
    with pytest.raises(TaskFailed, match="state 'absent' does not take a value"):
        files.ini(path, section="s", value="2", state="absent")
    with pytest.raises(TaskFailed, match="ini match requires a section"):
        files.ini(path, option="a", value="1", match={"b": "2"})
    with pytest.raises(TaskFailed, match="ini match must not be empty"):
        files.ini(path, section="s", option="a", value="1", match={})
    with pytest.raises(TaskFailed, match="invalid ini match value"):
        files.ini(path, section="s", option="a", value="1", match={"a": "["})
    with pytest.raises(TaskFailed, match="invalid ini match key"):
        files.ini(path, section="s", option="a", value="1", match={"[": "1"})
    with pytest.raises(TaskFailed, match="must be a boolean"):
        files.ini(path, section="s", option="a", value="1", create="yes")

    assert ctx.changes == []
    assert path.read_text() == "[s]\na = 1\n"

    # ini: argument errors win over filesystem errors and create=False checks.
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="requires an option"):
        files.ini(tmp_path, state="present", value="1")
    with pytest.raises(TaskFailed, match="requires a section or an option"):
        files.ini(tmp_path, state="absent")
    with pytest.raises(TaskFailed, match="requires a value"):
        files.ini(tmp_path / "missing.conf", option="a", create=False)

    assert ctx.changes == []

    # ini: comment-prefixed option names are rejected.
    path = tmp_path / "comments.conf"
    path.write_text("[s]\n#foo = 1\n")
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="comment character"):
        files.ini(path, section="s", option="#foo", value="2")
    with pytest.raises(TaskFailed, match="comment character"):
        files.ini(path, section="s", option=";foo", state="absent")

    assert path.read_text() == "[s]\n#foo = 1\n"
    assert ctx.changes == []

    # toml: malformed arguments are rejected before the file is touched.
    path = tmp_path / "app.toml"
    path.write_text("[s]\na = 1\n")
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="invalid toml state"):
        files.toml(path, table="s", key="a", value=1, state="unknown")
    with pytest.raises(TaskFailed, match="toml path must not be empty"):
        files.toml("", table="s", key="a", value=1)
    with pytest.raises(TaskFailed, match="toml table is not valid TOML key text"):
        files.toml(path, table="a b", key="a", value=1)
    with pytest.raises(TaskFailed, match="toml key is not valid TOML key text"):
        files.toml(path, table="s", key='"unbalanced', value=1)
    with pytest.raises(TaskFailed, match="requires a key"):
        files.toml(path, table="s", value=1)
    with pytest.raises(TaskFailed, match="requires a value"):
        files.toml(path, table="s", key="a")
    with pytest.raises(TaskFailed, match="requires a key or a table"):
        files.toml(path, state="absent")
    with pytest.raises(TaskFailed, match="does not take a value"):
        files.toml(path, table="s", key="a", value=1, state="absent")
    with pytest.raises(TaskFailed, match="must be a boolean"):
        files.toml(path, table="s", key="a", value=1, create="yes")
    with pytest.raises(TaskFailed, match="unsupported toml value type"):
        files.toml(path, table="s", key="a", value={"a": 1})
    with pytest.raises(TaskFailed, match="toml array items must be strings"):
        files.toml(path, table="s", key="a", value=["a", 1])

    assert ctx.changes == []
    assert path.read_text() == "[s]\na = 1\n"

    # toml: argument errors win over filesystem errors and create=False checks.
    ctx = context(tmp_path)

    with pytest.raises(TaskFailed, match="requires a value"):
        files.toml(tmp_path, table="s", key="a")
    with pytest.raises(TaskFailed, match="requires a key or a table"):
        files.toml(tmp_path, state="absent")
    with pytest.raises(TaskFailed, match="requires a value"):
        files.toml(tmp_path / "missing.toml", key="a", create=False)

    assert ctx.changes == []


def test_toml_quoted_keys_target_literal_keys(tmp_path):
    path = tmp_path / "app.toml"
    path.write_text('[s]\n"a.b" = 1\n', encoding="utf-8")
    context(tmp_path)

    # a quoted key targets the literal key and updates it in place
    result = files.toml(path, table="s", key='"a.b"', value=2)
    assert result.changed is True
    assert path.read_text(encoding="utf-8") == '[s]\n"a.b" = 2\n'

    # re-running converges; the dotted spelling stays a different key
    assert files.toml(path, table="s", key='"a.b"', value=2).changed is False
    assert files.toml(path, table="s", key="a.b", value=3).changed is True
    assert path.read_text(encoding="utf-8") == '[s]\n"a.b" = 2\na.b = 3\n'

    # removing the quoted key leaves the dotted one
    assert files.toml(path, table="s", key='"a.b"', state="absent").changed is True
    assert path.read_text(encoding="utf-8") == "[s]\na.b = 3\n"


def test_ini_and_toml_reject_directories_symlinks_and_non_utf8_files(tmp_path):
    context(tmp_path)

    # ini
    with pytest.raises(TaskFailed, match="directory"):
        files.ini(tmp_path, section="s", option="a", value="1")

    target = tmp_path / "target.conf"
    target.write_text("[s]\na = 1\n")
    link = tmp_path / "link.conf"
    link.symlink_to(target)
    with pytest.raises(TaskFailed, match="symlink"):
        files.ini(link, section="s", option="a", value="2")

    binary = tmp_path / "binary.conf"
    binary.write_bytes(b"[s]\n\xff\xfe\n")
    with pytest.raises(TaskFailed, match="UTF-8"):
        files.ini(binary, section="s", option="a", value="2")

    assert target.read_text() == "[s]\na = 1\n"

    # toml
    with pytest.raises(TaskFailed, match="directory"):
        files.toml(tmp_path, table="s", key="a", value=1)

    target = tmp_path / "target.toml"
    target.write_text("[s]\na = 1\n")
    link = tmp_path / "link.toml"
    link.symlink_to(target)
    with pytest.raises(TaskFailed, match="symlink"):
        files.toml(link, table="s", key="a", value=2)

    binary = tmp_path / "binary.toml"
    binary.write_bytes(b"[s]\n\xff\xfe\n")
    with pytest.raises(TaskFailed, match="UTF-8"):
        files.toml(binary, table="s", key="a", value=2)

    assert target.read_text() == "[s]\na = 1\n"


def test_ini_and_toml_dry_run_report_without_writing(tmp_path):
    # ini: reports the change, leaves the file untouched, and repairs the final
    # newline on the real run.
    path = tmp_path / "app.conf"
    path.write_text("[s]\na = 1")
    ctx = context(tmp_path, dry_run=True)

    result = files.ini(path, section="s", option="b", value="2")

    assert path.read_text() == "[s]\na = 1"
    assert result.changed is True
    assert len(ctx.changes) == 1

    ctx = context(tmp_path)
    files.ini(path, section="s", option="b", value="2")
    assert path.read_text() == "[s]\na = 1\nb = 2\n"

    # toml: reports the change without creating a missing file or its parents.
    path = tmp_path / "app.toml"
    path.write_text("[s]\na = 1\n")
    ctx = context(tmp_path, dry_run=True)

    result = files.toml(path, table="s", key="b", value=2)

    assert path.read_text() == "[s]\na = 1\n"
    assert result.changed is True
    assert len(ctx.changes) == 1

    missing = tmp_path / "deep" / "new.toml"
    result = files.toml(missing, table="s", key="a", value=1)
    assert result.changed is True
    assert not missing.exists()
    assert not (tmp_path / "deep").exists()


def test_ini_and_toml_use_privileged_worker(tmp_path):
    ini_path = tmp_path / "root-owned.conf"
    toml_path = tmp_path / "root-owned.toml"
    ctx = privileged_context(tmp_path)

    try:
        result = files.ini(ini_path, section="s", option="a", value="1", sudo=True)
        assert result.changed is True
        assert ini_path.read_text() == "[s]\na = 1\n"

        result = files.ini(ini_path, section="s", option="a", value="1", sudo=True)
        assert result.changed is False

        result = files.toml(toml_path, table="s", key="a", value=1, sudo=True)
        assert result.changed is True
        assert toml_path.read_text() == "[s]\na = 1\n"

        result = files.toml(toml_path, table="s", key="a", value=1, sudo=True)
        assert result.changed is False
        assert ctx.sudo.refresh_count > 0
    finally:
        ctx.close()


def test_ini_rejects_line_breaks_and_null_bytes_in_arguments(tmp_path):
    path = tmp_path / "app.conf"
    path.write_text("[s]\na = 1\n")
    ctx = context(tmp_path)

    for char in ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\0"):
        with pytest.raises(TaskFailed, match="must not contain"):
            files.ini(path, section=f"s{char}t", option="a", value="1")
        with pytest.raises(TaskFailed, match="must not contain"):
            files.ini(path, section="s", option=f"a{char}b", value="1")
        with pytest.raises(TaskFailed, match="must not contain"):
            files.ini(path, section="s", option="a", value=f"1{char}2")

    assert path.read_text() == "[s]\na = 1\n"
    assert ctx.changes == []


def test_ini_absent_on_a_missing_file_is_a_noop_and_creates_nothing(tmp_path):
    missing = tmp_path / "missing.conf"
    ctx = context(tmp_path)

    result = files.ini(missing, section="s", option="a", state="absent")
    assert result.changed is False
    result = files.ini(missing, section="s", state="absent")
    assert result.changed is False

    assert not missing.exists()
    assert ctx.changes == []


def test_ini_handles_a_utf8_bom_on_noop_write_and_section_removal(tmp_path):
    path = tmp_path / "bom.conf"
    path.write_bytes(b"\xef\xbb\xbf[s]\na = 1\nb = 2\n")
    context(tmp_path)

    # a no-op run only reads, so the BOM is kept
    result = files.ini(path, section="s", option="a", value="1")
    assert result.changed is False
    assert path.read_bytes() == b"\xef\xbb\xbf[s]\na = 1\nb = 2\n"

    # a real write preserves the BOM
    result = files.ini(path, section="s", option="a", value="9")
    assert result.changed is True
    assert path.read_bytes() == b"\xef\xbb\xbf[s]\na = 9\nb = 2\n"

    # idempotent afterwards
    result = files.ini(path, section="s", option="a", value="9")
    assert result.changed is False
    assert path.read_bytes() == b"\xef\xbb\xbf[s]\na = 9\nb = 2\n"

    # a missing section is appended after the existing one
    files.ini(path, section="t", option="c", value="3")
    assert path.read_bytes() == b"\xef\xbb\xbf[s]\na = 9\nb = 2\n[t]\nc = 3\n"

    # section removal keeps the BOM
    path.write_bytes(b"\xef\xbb\xbf[s]\na = 1\n[t]\nb = 2\n")
    context(tmp_path)

    result = files.ini(path, section="s", state="absent")
    assert result.changed is True
    assert path.read_bytes() == b"\xef\xbb\xbf[t]\nb = 2\n"

    result = files.ini(path, section="s", state="absent")
    assert result.changed is False


def test_toml_edit_scenarios_and_result_fields(tmp_path):
    # Replacing reports the action, summary, and call data; a second run is a no-op.
    path = tmp_path / "app.toml"
    path.write_text('[server]\nhost = "old"\nport = 8080\n')
    ctx = context(tmp_path)

    result = files.toml(path, table="server", key="host", value="example.com")

    assert path.read_text() == '[server]\nhost = "example.com"\nport = 8080\n'
    assert isinstance(result, TomlResult)
    assert result.action == "files.toml"
    assert result.changed is True
    assert result.summary == f"set host in [server] of {path}"
    assert result.path == str(path)
    assert result.table == "server"
    assert result.key == "host"
    assert result.value == "example.com"
    assert result.toml_action == "replaced"
    assert call_data(result) == {
        "path": str(path),
        "table": "server",
        "key": "host",
        "value": "example.com",
        "toml_action": "replaced",
    }

    result = files.toml(path, table="server", key="host", value="example.com")
    assert isinstance(result, TomlResult)
    assert result.changed is False
    assert result.summary == f'ensure host is "example.com" in [server] of {path}'
    assert result.toml_action == "unchanged"
    assert call_data(result)["toml_action"] == "unchanged"
    assert len(ctx.changes) == 1

    # Every mutation reports the toml action and its arguments.
    path = tmp_path / "actions.toml"
    path.write_text("[s]\na = 1\n")
    context(tmp_path)

    result = files.toml(path, table="s", key="b", value=2)
    assert call_data(result) == {
        "path": str(path),
        "table": "s",
        "key": "b",
        "value": 2,
        "toml_action": "added",
    }

    result = files.toml(path, table="s", key="a", value=9)
    assert call_data(result)["toml_action"] == "replaced"

    result = files.toml(path, table="s", key="a", state="absent")
    assert call_data(result) == {
        "path": str(path),
        "table": "s",
        "key": "a",
        "value": None,
        "toml_action": "removed",
    }

    result = files.toml(path, table="s", state="absent")
    assert call_data(result)["toml_action"] == "removed"

    result = files.toml(path, table="s", state="absent")
    assert call_data(result) == {
        "path": str(path),
        "table": "s",
        "key": None,
        "value": None,
        "toml_action": "unchanged",
    }

    result = files.toml(path, key="pre", value=True)
    assert call_data(result) == {
        "path": str(path),
        "table": None,
        "key": "pre",
        "value": True,
        "toml_action": "added",
    }

    # Spacing and quote variants that already match are no-ops.
    path = tmp_path / "spacing.toml"
    path.write_text('[server]\nhost  =  "example.com"  # main\n')
    result = files.toml(path, table="server", key="host", value="example.com")
    assert path.read_text() == '[server]\nhost  =  "example.com"  # main\n'
    assert result.changed is False

    # Insertion goes to the end of the table body and preserves the rest.
    path = tmp_path / "insert.toml"
    path.write_text("# top\n[s]\na = 1\n\n# trailing\n[t]\nb = 2\n")
    files.toml(path, table="s", key="c", value=3)
    assert path.read_text() == "# top\n[s]\na = 1\nc = 3\n\n# trailing\n[t]\nb = 2\n"

    # Missing tables are appended; missing files are created with mode 0o644.
    path = tmp_path / "append.toml"
    path.write_text("[s]\na = 1\n")
    files.toml(path, table="t", key="b", value=2)
    assert path.read_text() == "[s]\na = 1\n[t]\nb = 2\n"

    fresh = tmp_path / "new.toml"
    files.toml(fresh, table="s", key="a", value=1)
    assert fresh.read_text() == "[s]\na = 1\n"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o644

    # The top-level preamble is edited when table is None.
    path = tmp_path / "preamble.toml"
    path.write_text("a = 1\n[s]\nb = 2\n")
    files.toml(path, key="c", value=3)
    assert path.read_text() == "a = 1\nc = 3\n[s]\nb = 2\n"
    result = files.toml(path, key="c", value=3)
    assert result.changed is False
    assert result.summary == f"ensure c is 3 in {path}"

    # A dotted key resolves into an existing sub-table header.
    path = tmp_path / "dotted.toml"
    path.write_text("[tool.uv]\nnative-tls = true\n\n[tool.uv.pip]\nno-cache = false\n")
    files.toml(path, table="tool.uv", key="pip.no-cache", value=True)
    assert path.read_text() == "[tool.uv]\nnative-tls = true\n\n[tool.uv.pip]\nno-cache = true\n"

    # A multi-line array keeps its layout when changed.
    path = tmp_path / "array.toml"
    path.write_text('[project]\ndependencies = [\n    "a",\n]\n')
    files.toml(path, table="project", key="dependencies", value=["b", "c"])
    assert path.read_text() == '[project]\ndependencies = [\n    "b",\n    "c",\n]\n'

    # A no-op does not repair a missing final newline.
    path = tmp_path / "newline.toml"
    path.write_text("[s]\na = 1")
    result = files.toml(path, table="s", key="a", value=1)
    assert path.read_text() == "[s]\na = 1"
    assert result.changed is False

    # Values are rendered and compared by parsed type.
    path = tmp_path / "typed.toml"
    context(tmp_path)

    files.toml(path, key="flag", value=True)
    files.toml(path, key="count", value=4)
    files.toml(path, key="ratio", value=1.5)
    files.toml(path, key="name", value="demo")
    files.toml(path, key="groups", value=["dev", "lint"])
    files.toml(path, key="empty", value=[])

    assert path.read_text() == (
        'flag = true\ncount = 4\nratio = 1.5\nname = "demo"\ngroups = ["dev", "lint"]\nempty = []\n'
    )

    # values compare by parsed type: true is not 1, and 1 is not 1.0
    assert files.toml(path, key="flag", value=True).changed is False
    assert files.toml(path, key="flag", value=1).changed is True
    assert path.read_text().splitlines()[0] == "flag = 1"
    assert files.toml(path, key="count", value=4.0).changed is True


def test_toml_absent_scenarios(tmp_path):
    path = tmp_path / "absent.toml"
    path.write_text("a = 0\n[s]\na = 1\nb = 2\n[t]\na = 3\n")
    context(tmp_path)

    result = files.toml(path, table="s", key="a", state="absent")
    assert path.read_text() == "a = 0\n[s]\nb = 2\n[t]\na = 3\n"
    assert result.changed is True
    assert result.summary == f"remove a from [s] of {path}"

    result = files.toml(path, table="s", key="a", state="absent")
    assert result.changed is False
    assert result.summary == f"ensure a is absent from [s] of {path}"

    # removing a table takes its span, comments included, and keeps the rest
    path = tmp_path / "table.toml"
    path.write_text("pre = 1\n[s]\na = 1\n# note\n\n[t]\nb = 2\n")
    result = files.toml(path, table="s", state="absent")
    assert path.read_text() == "pre = 1\n[t]\nb = 2\n"
    assert result.summary == f"remove table [s] from {path}"

    result = files.toml(path, table="s", state="absent")
    assert result.changed is False
    assert result.summary == f"ensure table [s] is absent from {path}"

    # removing the only table leaves an empty file
    path = tmp_path / "only.toml"
    path.write_text("[s]\na = 1\n")
    result = files.toml(path, table="s", state="absent")
    assert path.read_text() == ""
    assert result.changed is True


def test_toml_rejects_line_breaks_and_null_bytes_in_arguments(tmp_path):
    path = tmp_path / "app.toml"
    path.write_text("[s]\na = 1\n")
    ctx = context(tmp_path)

    for char in ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\0"):
        with pytest.raises(TaskFailed, match="must not contain"):
            files.toml(path, table=f"s{char}t", key="a", value=1)
        with pytest.raises(TaskFailed, match="must not contain"):
            files.toml(path, table="s", key=f"a{char}b", value=1)

    assert path.read_text() == "[s]\na = 1\n"
    assert ctx.changes == []


def test_files_results_are_typed_across_branches(tmp_path):
    path = tmp_path / "example.conf"
    source = tmp_path / "source"
    source.write_text("data\n")
    context(tmp_path)

    written = files.file(path, content="value = 1\n")
    unchanged = files.file(path, content="value = 1\n")
    copied = files.copy(source, tmp_path / "copy")
    copy_unchanged = files.copy(source, tmp_path / "copy")
    moved = files.move(tmp_path / "copy", tmp_path / "moved")
    move_unchanged = files.move(tmp_path / "copy", tmp_path / "moved")
    created = files.directory(tmp_path / "dir")
    dir_unchanged = files.directory(tmp_path / "dir")
    linked = files.symlink("moved", tmp_path / "link")
    link_unchanged = files.symlink("moved", tmp_path / "link")

    context(tmp_path, dry_run=True)
    dry_run = files.file(tmp_path / "dry.conf", content="x\n")

    for result, result_type, action in (
        (written, FileResult, "files.file"),
        (unchanged, FileResult, "files.file"),
        (copied, CopyResult, "files.copy"),
        (copy_unchanged, CopyResult, "files.copy"),
        (moved, MoveResult, "files.move"),
        (move_unchanged, MoveResult, "files.move"),
        (created, DirectoryResult, "files.directory"),
        (dir_unchanged, DirectoryResult, "files.directory"),
        (linked, SymlinkResult, "files.symlink"),
        (link_unchanged, SymlinkResult, "files.symlink"),
        (dry_run, FileResult, "files.file"),
    ):
        assert isinstance(result, result_type)
        assert result.action == action
    assert written.changed is True
    assert unchanged.changed is False
    assert copy_unchanged.changed is False
    assert move_unchanged.changed is False
    assert dir_unchanged.changed is False
    assert link_unchanged.changed is False
    assert dry_run.changed is True
