import pytest

from kitup.errors import TaskFailed
from kitup.modules import git

from .helpers import (
    DEFAULT_PARSABLE_ENV,
    FakeCommandRunner,
    argvs,
    call_data,
    make_context,
    response,
)

URL = "https://example.test/repo.git"
OLD_URL = "https://example.test/old.git"
OLD = "1" * 40
NEW = "2" * 40
SHA = "a" * 40
TAG = "b" * 40
NOT_A_REPO = "fatal: not a git repository (or any of the parent directories): .git\n"

IS_REPO = ["git", "-C", "{dest}", "rev-parse", "--show-toplevel"]


@pytest.fixture(autouse=True)
def git_available(monkeypatch):
    monkeypatch.setattr(
        "kitup.utils.executables.shutil.which",
        lambda name: "git" if name == "git" else None,
    )


def is_repo(dest):
    return [part.format(dest=dest) for part in IS_REPO]


def toplevel(dest):
    """Script a successful repository detection for ``dest``."""
    return response(0, f"{dest}\n")


def existing_checkout(dest, url=URL):
    """Script detection of an existing checkout whose origin URL is ``url``."""
    return [toplevel(str(dest)), response(0, f"{url}\n")]


def ls_remote_head(sha, branch="main"):
    """Script an ``ls-remote --symref HEAD`` answer resolving to ``sha``."""
    return response(0, f"ref: refs/heads/{branch}\tHEAD\n{sha}\tHEAD\n")


def default_branch(branch="main"):
    """Script a ``symbolic-ref`` answer naming the remote default branch."""
    return response(0, f"origin/{branch}\n")


def test_clone_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0)]
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"

    result = git.repo(URL, dest)

    assert argvs(command) == [
        ["git", "clone", URL, str(dest)],
    ]
    assert command.calls[0][1]["env"] == {"GIT_TERMINAL_PROMPT": "0"}
    assert command.calls[0][1]["sudo"] is False
    assert isinstance(result, git.RepoResult)
    assert call_data(ctx.changes[0]) == {
        "repo": URL,
        "dest": str(dest),
        "version": "HEAD",
        "previous_url": None,
        "before": None,
        "after": None,
    }
    assert ctx.changes[0].action == "git.repo"
    assert ctx.changes[0].summary == f"clone {URL} into {dest}"

    command = FakeCommandRunner()
    command.responses = [response(0)]
    make_context(tmp_path, command=command)
    dest = tmp_path / "repo-options"

    git.repo(URL, dest, version="main", single_branch=True, depth=5)

    assert command.calls[0][0] == [
        "git",
        "clone",
        "--depth=5",
        "--single-branch",
        "--branch=main",
        URL,
        str(dest),
    ]

    command = FakeCommandRunner()
    command.responses = [response(0), response(0)]
    make_context(tmp_path, command=command)
    dest = tmp_path / "repo-sha"

    git.repo(URL, dest, version=SHA)

    assert argvs(command) == [
        ["git", "clone", URL, str(dest)],
        ["git", "-C", str(dest), "checkout", "--force", SHA],
    ]

    command = FakeCommandRunner()
    command.responses = [response(128, stderr=NOT_A_REPO)]
    make_context(tmp_path, command=command)
    empty = tmp_path / "repo-empty"
    empty.mkdir()

    git.repo(URL, empty)

    assert command.calls[1][0] == ["git", "clone", URL, str(empty)]

    # Being inside a work tree does not make ``dest`` a checkout of its own;
    # detecting the parent would rewrite the parent's origin URL.
    parent = tmp_path / "parent"
    nested = parent / "sub"
    nested.mkdir(parents=True)
    command = FakeCommandRunner()
    command.responses = [toplevel(str(parent)), response(0)]
    ctx = make_context(tmp_path, command=command)

    git.repo(URL, nested)

    assert argvs(command) == [
        is_repo(str(nested)),
        ["git", "clone", URL, str(nested)],
    ]
    assert [change.summary for change in ctx.changes] == [f"clone {URL} into {nested}"]


def test_existing_repo_up_to_date_is_a_noop(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, dest)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "-C", str(dest), "fetch", "origin"],
        ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
    ]
    assert command.calls[2][1]["env"] == {"GIT_TERMINAL_PROMPT": "0"}
    assert ctx.changes == []


def test_existing_repo_behind_remote_is_updated(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, ""),
        default_branch(),
        response(0),
    ]

    git.repo(URL, dest)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "-C", str(dest), "fetch", "origin"],
        ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        ["git", "-C", str(dest), "status", "--porcelain", "--untracked-files=no"],
        ["git", "-C", str(dest), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        ["git", "-C", str(dest), "checkout", "--force", "-B", "main", NEW],
    ]
    assert len(ctx.changes) == 1
    assert call_data(ctx.changes[0]) == {
        "repo": URL,
        "dest": str(dest),
        "previous_url": None,
        "before": OLD,
        "after": NEW,
        "version": "HEAD",
    }
    assert ctx.changes[0].summary == f"update {dest} {OLD[:12]}..{NEW[:12]}"


def test_head_update_falls_back_to_detached_checkout_without_a_default_branch(tmp_path):
    # No origin/HEAD symref: fall back to the detached checkout + reset sequence.
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, ""),
        response(1),
        response(0),
        response(0),
    ]

    git.repo(URL, dest)

    assert argvs(command)[-3:] == [
        ["git", "-C", str(dest), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        ["git", "-C", str(dest), "checkout", "--force", "HEAD"],
        ["git", "-C", str(dest), "reset", "--hard", NEW],
    ]
    assert len(ctx.changes) == 1


def test_branch_version_update_checks_out_the_branch(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, ""),
        response(0),
        response(0),
    ]

    git.repo(URL, dest, version="main")

    assert argvs(command)[-2:] == [
        ["git", "-C", str(dest), "checkout", "--force", "main"],
        ["git", "-C", str(dest), "reset", "--hard", NEW],
    ]
    assert len(ctx.changes) == 1


def test_version_resolution_prefers_branches_then_tags(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, dest, version="main")

    assert command.calls[3][0] == [
        "git",
        "-C",
        str(dest),
        "rev-parse",
        "--verify",
        "--quiet",
        "origin/main^{commit}",
    ]
    assert ctx.changes == []

    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "tagged"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(1),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, dest, version="v1.0")

    assert command.calls[3][0][-1] == "origin/v1.0^{commit}"
    assert command.calls[4][0][-1] == "v1.0^{commit}"
    assert ctx.changes == []


def test_unknown_version_fails(tmp_path):
    command = FakeCommandRunner()
    make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(1),
        response(1),
    ]

    with pytest.raises(TaskFailed, match="version 'nope' not found"):
        git.repo(URL, dest, version="nope")


def test_dirty_worktree_handling_and_force(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, " M file.txt\n"),
    ]

    with pytest.raises(TaskFailed, match="local changes"):
        git.repo(URL, dest)

    assert len(command.calls) == 6
    assert ctx.changes == []

    # ``reset --hard`` keeps untracked files, so they must not fail the update.
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "untracked"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, ""),
        default_branch(),
        response(0),
    ]

    git.repo(URL, dest)

    assert command.calls[5][0] == [
        "git",
        "-C",
        str(dest),
        "status",
        "--porcelain",
        "--untracked-files=no",
    ]
    assert len(ctx.changes) == 1

    # force=True skips the status probe entirely (short-circuit).
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    forced = tmp_path / "forced"
    forced.mkdir()
    command.responses = [
        *existing_checkout(forced),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        default_branch(),
        response(0),
    ]

    git.repo(URL, forced, force=True)

    assert argvs(command) == [
        is_repo(str(forced)),
        ["git", "-C", str(forced), "remote", "get-url", "origin"],
        ["git", "-C", str(forced), "fetch", "origin"],
        ["git", "-C", str(forced), "rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"],
        ["git", "-C", str(forced), "rev-parse", "HEAD"],
        ["git", "-C", str(forced), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        ["git", "-C", str(forced), "checkout", "--force", "-B", "main", NEW],
    ]
    assert len(ctx.changes) == 1


def test_remote_url_changes_update_fetch_and_reconcile_urls(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = existing_checkout(dest)

    git.repo(URL, dest, update=False)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
    ]
    assert ctx.changes == []

    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    changed = tmp_path / "changed"
    changed.mkdir()
    command.responses = [
        *existing_checkout(changed, OLD_URL),
        response(0),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{OLD}\n"),
        response(0, ""),
        default_branch(),
        response(0),
    ]

    git.repo(URL, changed, update=False)

    assert argvs(command) == [
        is_repo(str(changed)),
        ["git", "-C", str(changed), "remote", "get-url", "origin"],
        ["git", "-C", str(changed), "remote", "set-url", "origin", URL],
        ["git", "-C", str(changed), "fetch", "origin"],
        ["git", "-C", str(changed), "rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"],
        ["git", "-C", str(changed), "rev-parse", "HEAD"],
        ["git", "-C", str(changed), "status", "--porcelain", "--untracked-files=no"],
        ["git", "-C", str(changed), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        ["git", "-C", str(changed), "checkout", "--force", "-B", "main", NEW],
    ]
    assert [change.summary for change in ctx.changes] == [
        f"set remote URL of {changed} to {URL}; update {changed} {OLD[:12]}..{NEW[:12]}",
    ]
    assert call_data(ctx.changes[0]) == {
        "repo": URL,
        "dest": str(changed),
        "version": "HEAD",
        "previous_url": OLD_URL,
        "before": OLD,
        "after": NEW,
    }

    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    stable = tmp_path / "stable"
    stable.mkdir()
    command.responses = [
        *existing_checkout(stable, OLD_URL),
        response(0),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, stable, update=False)

    assert command.calls[2][0] == ["git", "-C", str(stable), "remote", "set-url", "origin", URL]
    assert len(command.calls) == 6
    assert [change.summary for change in ctx.changes] == [f"set remote URL of {stable} to {URL}"]

    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    missing = tmp_path / "missing-origin"
    missing.mkdir()
    command.responses = [
        toplevel(str(missing)),
        response(2),
        response(0),
        response(0),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, missing, update=False)

    assert command.calls[2][0] == ["git", "-C", str(missing), "remote", "add", "origin", URL]
    assert call_data(ctx.changes[0]) == {
        "repo": URL,
        "dest": str(missing),
        "version": "HEAD",
        "previous_url": None,
        "before": NEW,
        "after": NEW,
    }


def test_dry_run_url_change_does_not_fetch_the_old_remote(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [*existing_checkout(dest, OLD_URL)]

    git.repo(URL, dest)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
    ]
    assert [change.summary for change in ctx.changes] == [f"set remote URL of {dest} to {URL}"]
    assert call_data(ctx.changes[0]) == {
        "repo": URL,
        "dest": str(dest),
        "version": "HEAD",
        "previous_url": OLD_URL,
        "before": None,
        "after": None,
    }


def test_dry_run_clone_records_without_running(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"

    git.repo(URL, dest)

    assert argvs(command) == []
    assert [change.summary for change in ctx.changes] == [f"clone {URL} into {dest}"]


def test_dry_run_update_records_without_mutating(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        ls_remote_head(NEW),
        response(0, f"{OLD}\n"),
        response(0, ""),
    ]

    git.repo(URL, dest)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "ls-remote", "--symref", URL, "HEAD"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        ["git", "-C", str(dest), "status", "--porcelain", "--untracked-files=no"],
    ]
    assert all("fetch" not in argv for argv in argvs(command))
    assert command.calls[2][1]["env"] == {"GIT_TERMINAL_PROMPT": "0"}
    assert [change.summary for change in ctx.changes] == [f"update {dest} {OLD[:12]}..{NEW[:12]}"]


def test_dry_run_up_to_date_reports_no_change(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        ls_remote_head(NEW),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, dest)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "ls-remote", "--symref", URL, "HEAD"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
    ]
    assert ctx.changes == []
    assert ctx.calls[0].changed is False
    assert ctx.calls[0].summary == f"ensure {dest} at HEAD"


def test_dry_run_resolves_branch_and_tag_versions(tmp_path):
    # A branch wins over a tag of the same name, mirroring the post-fetch
    # resolution order (origin/<version> before <version>).
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0, f"{NEW}\trefs/heads/v1.0\n{OLD}\trefs/tags/v1.0^{{}}\n"),
        response(0, f"{SHA}\n"),
        response(0, ""),
    ]

    git.repo(URL, dest, version="v1.0")

    assert command.calls[2][0] == [
        "git",
        "ls-remote",
        "--symref",
        URL,
        "refs/heads/v1.0",
        "refs/tags/v1.0",
        "refs/tags/v1.0^{}",
    ]
    assert call_data(ctx.changes[0])["after"] == NEW

    # An annotated tag resolves to its peeled commit, not the tag object.
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "tagged"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0, f"{TAG}\trefs/tags/v1.0\n{NEW}\trefs/tags/v1.0^{{}}\n"),
        response(0, f"{SHA}\n"),
        response(0, ""),
    ]

    git.repo(URL, dest, version="v1.0")

    assert call_data(ctx.changes[0])["after"] == NEW


def test_dry_run_version_falls_back_to_local_ref(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0, ""),
        response(0, f"{NEW}\n"),
        response(0, f"{NEW}\n"),
    ]

    git.repo(URL, dest, version="v1.0")

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "ls-remote", "--symref", URL, "refs/heads/v1.0", "refs/tags/v1.0", "refs/tags/v1.0^{}"],
        ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", "v1.0^{commit}"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
    ]
    assert ctx.changes == []
    assert call_data(ctx.calls[0])["after"] == NEW


def test_dry_run_unknown_version_fails(tmp_path):
    command = FakeCommandRunner()
    make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0, ""),
        response(1),
    ]

    with pytest.raises(TaskFailed, match="version 'nope' not found on"):
        git.repo(URL, dest, version="nope")


def test_dry_run_sha_version_verification(tmp_path):
    # A commit SHA unknown locally cannot be verified without fetching; the
    # dry run reports the update and notes that a real run verifies it.
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(1),
        response(0, f"{OLD}\n"),
        response(0, ""),
    ]

    git.repo(URL, dest, version=SHA)

    assert argvs(command) == [
        is_repo(str(dest)),
        ["git", "-C", str(dest), "remote", "get-url", "origin"],
        ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", f"{SHA}^{{commit}}"],
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        ["git", "-C", str(dest), "status", "--porcelain", "--untracked-files=no"],
    ]
    assert [change.summary for change in ctx.changes] == [f"update {dest} {OLD[:12]}..{SHA[:12]}"]
    assert ctx.notes == [f"could not verify {SHA} locally; a real run fetches and verifies it"]

    # A commit SHA present locally needs no note.
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "known"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(0, f"{SHA}\n"),
        response(0, f"{SHA}\n"),
    ]

    git.repo(URL, dest, version=SHA)

    assert ctx.notes == []
    assert ctx.changes == []


def test_dry_run_remote_query_failure_fails(tmp_path):
    command = FakeCommandRunner()
    make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        response(128, stderr="fatal: unable to connect\n"),
    ]

    with pytest.raises(TaskFailed, match="could not query"):
        git.repo(URL, dest)


def test_dry_run_dirty_worktree_blocks_update(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command, dry_run=True)
    dest = tmp_path / "repo"
    dest.mkdir()
    command.responses = [
        *existing_checkout(dest),
        ls_remote_head(NEW),
        response(0, f"{OLD}\n"),
        response(0, " M file.txt\n"),
    ]

    with pytest.raises(TaskFailed, match="local changes"):
        git.repo(URL, dest)

    assert ctx.changes == []


def test_non_empty_non_repo_destination_fails(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(128, stderr=NOT_A_REPO)]
    make_context(tmp_path, command=command)
    dest = tmp_path / "repo"
    dest.mkdir()
    (dest / "file.txt").write_text("data", encoding="utf-8")

    with pytest.raises(TaskFailed, match="not empty and not a git repository"):
        git.repo(URL, dest)

    assert len(command.calls) == 1


def test_file_destination_fails(tmp_path):
    make_context(tmp_path)
    dest = tmp_path / "file"
    dest.write_text("data", encoding="utf-8")

    with pytest.raises(TaskFailed, match="not a directory"):
        git.repo(URL, dest)


def test_invalid_arguments_are_rejected(tmp_path):
    make_context(tmp_path)
    dest = tmp_path / "repo"

    with pytest.raises(TaskFailed, match="git repository URL must not be empty"):
        git.repo("  ", dest)
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        git.repo("-x", dest)
    with pytest.raises(TaskFailed, match="git destination path must not be empty"):
        git.repo(URL, "")
    with pytest.raises(TaskFailed, match="git version must not be empty"):
        git.repo(URL, dest, version="")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        git.repo(URL, dest, version="-main")
    with pytest.raises(TaskFailed, match="depth must be an integer"):
        git.repo(URL, dest, depth=True)
    with pytest.raises(TaskFailed, match="depth must be an integer"):
        git.repo(URL, dest, depth="3")
    with pytest.raises(TaskFailed, match="depth must be at least 1"):
        git.repo(URL, dest, depth=0)
    for keyword in ("single_branch", "update", "force"):
        with pytest.raises(TaskFailed, match=f"git {keyword} must be a boolean"):
            git.repo(URL, dest, **{keyword: "yes"})


def test_missing_git_binary_fails(tmp_path, monkeypatch):
    monkeypatch.setattr("kitup.utils.executables.shutil.which", lambda name: None)
    command = FakeCommandRunner()
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="git is required but was not found"):
        git.repo(URL, tmp_path / "repo")

    assert command.calls == []


def test_is_repo_probe_pins_locale_and_classifies_failures(tmp_path):
    dest = tmp_path / "repo"
    dest.mkdir()

    # the not-a-repository diagnostic is a legitimate negative under the pinned locale
    command = FakeCommandRunner()
    command.responses = [response(128, stderr=NOT_A_REPO), response(0)]
    ctx = make_context(tmp_path, command=command)

    git.repo(URL, dest)

    assert command.calls[0][1]["env"] == {"GIT_TERMINAL_PROMPT": "0", **DEFAULT_PARSABLE_ENV}
    assert ctx.changes[0].summary == f"clone {URL} into {dest}"

    # an operational failure raises instead of reading as "not a repo"
    command = FakeCommandRunner()
    command.responses = [response(128, stderr="fatal: bad config line 12 in file .git/config\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not inspect"):
        git.repo(URL, dest)

    # a translated diagnostic does not match the pinned-locale text and raises
    command = FakeCommandRunner()
    command.responses = [response(128, stderr="Schwerwiegend: Kein Git-Repository\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not inspect"):
        git.repo(URL, dest)


def test_remote_url_operational_error_raises(tmp_path):
    dest = tmp_path / "repo"
    dest.mkdir()
    command = FakeCommandRunner()
    command.responses = [
        toplevel(str(dest)),
        response(128, stderr="fatal: bad config line 12 in file .git/config\n"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not read remote origin"):
        git.repo(URL, dest)


def test_resolve_local_operational_error_raises(tmp_path):
    dest = tmp_path / "repo"
    dest.mkdir()
    command = FakeCommandRunner()
    command.responses = [
        *existing_checkout(dest),
        response(0),
        response(128, stderr="fatal: bad object HEAD\n"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not resolve origin/HEAD"):
        git.repo(URL, dest)


def test_repo_results_have_a_typed_schema_across_branches(tmp_path):
    dest = tmp_path / "repo"
    command = FakeCommandRunner()
    command.responses = [response(0)]
    make_context(tmp_path, command=command)
    cloned = git.repo(URL, dest)

    existing = tmp_path / "existing"
    existing.mkdir()
    command = FakeCommandRunner()
    command.responses = [*existing_checkout(existing)]
    make_context(tmp_path, command=command)
    converged = git.repo(URL, existing, update=False)

    command = FakeCommandRunner()
    command.responses = [*existing_checkout(existing, OLD_URL)]
    make_context(tmp_path, command=command, dry_run=True)
    url_change = git.repo(URL, existing)

    assert cloned.previous_url is None
    assert cloned.before is None
    assert converged.previous_url is None
    assert url_change.previous_url == OLD_URL
    assert url_change.before is None
    for result in (cloned, converged, url_change):
        assert isinstance(result, git.RepoResult)
        assert result.action == "git.repo"
