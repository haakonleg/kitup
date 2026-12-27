import stat

import pytest

from kitup.errors import TaskFailed
from kitup.modules import dnf
from kitup.registry import Bundle

from .helpers import (
    DEFAULT_PARSABLE_ENV,
    FakeCommandRunner,
    FakeSudo,
    argvs,
    call_data,
    local_sudo_context,
    make_context,
    privileged_context,
    response,
)


@pytest.fixture(autouse=True)
def dnf5(monkeypatch):
    monkeypatch.setattr(
        "kitup.utils.executables.shutil.which",
        lambda name: "dnf5" if name == "dnf5" else None,
    )


def test_present_install_scenarios(tmp_path):
    # read-only probes never request sudo, even when a change follows
    command = FakeCommandRunner()
    sudo = FakeSudo()
    command.responses = [response(0, "OK:git\nOK:vim\n")]
    ctx = make_context(tmp_path, command=command, sudo=sudo)

    dnf.packages(["git", "vim"])

    assert command.calls[0][1]["sudo"] is False
    assert sudo.refresh_count == 0
    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git", "vim"]]
    assert ctx.changes == []

    # only the missing packages are installed
    command = FakeCommandRunner()
    command.responses = [
        response(1, "OK:git\npackage vim is not installed\n"),
        response(0),
        response(0, "OK:vim\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["git", "vim"])

    assert command.calls[1][0] == [
        "dnf5",
        "install",
        "-y",
        "--setopt=install_weak_deps=False",
        "vim",
    ]
    assert call_data(ctx.changes[0]) == {"added": ["vim"], "removed": [], "groups": [], "packages": ["vim"]}
    assert isinstance(ctx.changes[0], dnf.PackagesResult)
    assert ctx.changes[0].action == "dnf.packages"
    assert ctx.changes[0].summary == "+vim"

    # dry run reports the pending install without running dnf
    command = FakeCommandRunner()
    command.responses = [response(1, "package git is not installed\n")]
    ctx = make_context(tmp_path, dry_run=True, command=command)

    dnf.packages(["git"])

    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git"]]
    assert ctx.changes[0].summary == "+git"

    # excludes are forwarded to dnf
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package git is not installed\n"),
        response(0),
        response(0, "OK:git\n"),
    ]
    make_context(tmp_path, command=command)

    dnf.packages(["git"], exclude=["foo", "bar"])

    assert command.calls[1][0] == [
        "dnf5",
        "install",
        "-y",
        "--setopt=install_weak_deps=False",
        "--exclude=foo",
        "--exclude=bar",
        "git",
    ]


def test_refresh_scenarios(tmp_path):
    # refresh is forwarded to dnf
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package vim is not installed\n"),
        response(0),
        response(0, "OK:vim\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["vim"], refresh=True)

    assert command.calls[1][0] == [
        "dnf5",
        "install",
        "-y",
        "--refresh",
        "--setopt=install_weak_deps=False",
        "vim",
    ]
    assert command.calls[1][1]["sudo"] is True
    assert ctx.changes[0].summary == "+vim"

    # refresh also applies to group installs
    command = FakeCommandRunner()
    command.responses = [
        response(0, "Installed groups:\n base\n"),
        response(0),
        response(0, "Installed groups:\n base\n desktop\n"),
    ]
    make_context(tmp_path, command=command)

    dnf.packages(["desktop"], group=True, refresh=True)

    assert command.calls[1][0] == [
        "dnf5",
        "group",
        "install",
        "-y",
        "--refresh",
        "--setopt=install_weak_deps=False",
        "desktop",
    ]

    # nothing missing means no change
    command = FakeCommandRunner()
    command.responses = [response(0, "OK:git\n")]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["git"], refresh=True)

    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git"]]
    assert ctx.changes == []

    # dry run reports the pending install without running dnf
    command = FakeCommandRunner()
    command.responses = [response(1, "package git is not installed\n")]
    ctx = make_context(tmp_path, dry_run=True, command=command)

    dnf.packages(["git"], refresh=True)

    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git"]]
    assert ctx.changes[0].summary == "+git"


def test_allowerasing_and_repo_selection_scenarios(tmp_path):
    # options compose in order; disablerepo precedes enablerepo
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package vim is not installed\n"),
        response(0),
        response(0, "OK:vim\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(
        ["vim"],
        refresh=True,
        allowerasing=True,
        exclude=["foo"],
        enablerepo=["myrepo", "other"],
        disablerepo="*",
    )

    assert command.calls[1][0] == [
        "dnf5",
        "install",
        "-y",
        "--refresh",
        "--allowerasing",
        "--setopt=install_weak_deps=False",
        "--exclude=foo",
        "--disablerepo=*",
        "--enablerepo=myrepo",
        "--enablerepo=other",
        "vim",
    ]
    assert command.calls[1][1]["sudo"] is True
    assert ctx.changes[0].summary == "+vim"

    # repo selection also applies to group installs
    command = FakeCommandRunner()
    command.responses = [
        response(0, "Installed groups:\n base\n"),
        response(0),
        response(0, "Installed groups:\n base\n desktop\n"),
    ]
    make_context(tmp_path, command=command)

    dnf.packages(["desktop"], group=True, enablerepo="myrepo")

    assert command.calls[1][0] == [
        "dnf5",
        "group",
        "install",
        "-y",
        "--setopt=install_weak_deps=False",
        "--enablerepo=myrepo",
        "desktop",
    ]

    # options are inert when nothing is missing
    command = FakeCommandRunner()
    command.responses = [response(0, "OK:git\n")]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["git"], allowerasing=True, enablerepo=["myrepo"], disablerepo=["other"])

    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git"]]
    assert ctx.changes == []

    # dry run reports the pending install without running dnf
    command = FakeCommandRunner()
    command.responses = [response(1, "package git is not installed\n")]
    ctx = make_context(tmp_path, dry_run=True, command=command)

    dnf.packages(["git"], allowerasing=True, disablerepo="*")

    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "git"]]
    assert ctx.changes[0].summary == "+git"


def test_group_install_scenarios(tmp_path):
    # a missing group is installed with the group subcommand
    command = FakeCommandRunner()
    command.responses = [
        response(0, "Installed groups:\n base\n"),
        response(0),
        response(0, "Installed groups:\n base\n desktop\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["desktop"], group=True)

    assert command.calls[1][0] == [
        "dnf5",
        "group",
        "install",
        "-y",
        "--setopt=install_weak_deps=False",
        "desktop",
    ]
    assert call_data(ctx.changes[0]) == {"added": ["desktop"], "removed": [], "groups": ["desktop"], "packages": []}

    # an @-prefixed group and a plain package install together in one transaction
    command = FakeCommandRunner()
    command.responses = [
        response(0, "Installed groups:\n base\n"),
        response(1, "package ripgrep is not installed\n"),
        response(0),
        response(0, "Installed groups:\n base\n multimedia\n"),
        response(0, "OK:ripgrep\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["@multimedia", "ripgrep"])

    assert command.calls[1][0] == ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "ripgrep"]
    assert command.calls[2][0] == [
        "dnf5",
        "install",
        "-y",
        "--setopt=install_weak_deps=False",
        "@multimedia",
        "ripgrep",
    ]
    assert command.calls[2][1]["sudo"] is True
    assert call_data(ctx.changes[0]) == {
        "added": ["@multimedia", "ripgrep"],
        "removed": [],
        "groups": ["multimedia"],
        "packages": ["ripgrep"],
    }
    assert ctx.changes[0].summary == "+@multimedia +ripgrep"

    # hidden groups still count as installed
    command = FakeCommandRunner()
    command.responses = [response(0, "ID Name Installed\nmultimedia Multimedia yes\n")]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["@multimedia"])

    assert argvs(command) == [["dnf5", "group", "list", "--installed", "--hidden"]]
    assert ctx.changes == []


def test_failure_scenarios(tmp_path):
    # a failed package query is reported
    command = FakeCommandRunner()
    command.responses = [response(1, stderr="rpmdb: cannot open database\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not query installed packages"):
        dnf.packages(["git"])

    # an install that leaves the package missing fails
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package git is not installed\n"),
        response(0),
        response(1, "package git is not installed\n"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="still missing"):
        dnf.packages(["git"])

    # a swap that leaves the package missing fails
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package ffmpeg is not installed\n"),
        response(0),
        response(1, "package ffmpeg is not installed\n"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="still missing after swap"):
        dnf.swap("ffmpeg-free", "ffmpeg")


def test_remove_scenarios(tmp_path):
    # @-prefixed groups are removed with a plain dnf remove
    command = FakeCommandRunner()
    command.responses = [
        response(0, "Installed groups:\n multimedia\n"),
        response(0),
        response(0, "Installed groups:\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["@multimedia"], state="absent")
    assert command.calls[1][0] == ["dnf5", "remove", "-y", "@multimedia"]
    assert call_data(ctx.changes[0]) == {
        "added": [],
        "removed": ["multimedia"],
        "groups": ["multimedia"],
        "packages": [],
    }

    # group=True uses the group subcommand instead
    command.responses = [
        response(0, "Installed groups:\n multimedia\n"),
        response(0),
        response(0, "Installed groups:\n"),
    ]
    ctx = make_context(tmp_path, command=command)
    dnf.packages(["multimedia"], group=True, state="absent")
    assert command.calls[4][0] == ["dnf5", "group", "remove", "-y", "multimedia"]
    assert call_data(ctx.changes[0]) == {
        "added": [],
        "removed": ["multimedia"],
        "groups": ["multimedia"],
        "packages": [],
    }

    # installed packages are removed
    command = FakeCommandRunner()
    command.responses = [
        response(0, "OK:git\n"),
        response(0),
        response(1, "package git is not installed\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["git"], state="absent")

    assert command.calls[1][0] == ["dnf5", "remove", "-y", "git"]
    assert ctx.changes[0].summary == "-git"


def test_swap_replaces_package_and_is_idempotent(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "OK:ffmpeg\n")]
    ctx = make_context(tmp_path, command=command)

    result = dnf.swap("ffmpeg-free", "ffmpeg")
    assert argvs(command) == [["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "ffmpeg"]]
    assert ctx.changes == []
    assert isinstance(result, dnf.SwapResult)
    assert result.action == "dnf.swap"
    assert result.changed is False
    assert call_data(result) == {"removed": "ffmpeg-free", "installed": "ffmpeg"}

    command.responses = [
        response(1, "package ffmpeg is not installed\n"),
        response(0),
        response(0, "OK:ffmpeg\n"),
    ]
    ctx = make_context(tmp_path, command=command)
    dnf.swap("ffmpeg-free", "ffmpeg", allowerasing=True)
    assert command.calls[2][0] == [
        "dnf5",
        "swap",
        "-y",
        "ffmpeg-free",
        "ffmpeg",
        "--allowerasing",
    ]
    assert command.calls[2][1]["sudo"] is True
    assert command.calls[3][0] == ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "ffmpeg"]
    assert isinstance(ctx.changes[0], dnf.SwapResult)
    assert call_data(ctx.changes[0]) == {"removed": "ffmpeg-free", "installed": "ffmpeg"}
    assert ctx.changes[0].summary == "swap ffmpeg-free -> ffmpeg"


def test_invalid_arguments_are_errors(tmp_path):
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="only supported"):
        dnf.packages(["git"], state="absent", exclude=["foo"])
    with pytest.raises(TaskFailed, match="only supported"):
        dnf.packages(["git"], state="absent", refresh=True)
    with pytest.raises(TaskFailed, match="only supported"):
        dnf.packages(["git"], state="absent", allowerasing=True)
    with pytest.raises(TaskFailed, match="only supported"):
        dnf.packages(["git"], state="absent", enablerepo=["foo"])
    with pytest.raises(TaskFailed, match="only supported"):
        dnf.packages(["git"], state="absent", disablerepo=["foo"])
    with pytest.raises(TaskFailed, match="must be a boolean"):
        dnf.packages(["git"], refresh="yes")
    with pytest.raises(TaskFailed, match="must be a boolean"):
        dnf.packages(["git"], allowerasing="yes")
    with pytest.raises(TaskFailed, match="must not be empty"):
        dnf.packages(["git"], enablerepo=[""])
    with pytest.raises(TaskFailed, match="invalid package state"):
        dnf.packages(["git"], state="unknown")
    with pytest.raises(TaskFailed, match="invalid package state"):
        dnf.packages([""], state="unknown")
    with pytest.raises(TaskFailed, match="invalid COPR state"):
        dnf.copr("owner/project", state="invalid")
    with pytest.raises(TaskFailed, match="invalid repository state"):
        dnf.repository("https://example.test/tool.repo", state="invalid")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        dnf.packages(["--installroot=/evil"])
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        dnf.packages(["@--evil-group"])
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        dnf.swap("--allowerasing", "foo")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        dnf.swap("foo", "--allowerasing")
    with pytest.raises(TaskFailed, match="must not start with '-'"):
        dnf.copr("--help")


def test_autoremove_scenarios(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "")]
    ctx = make_context(tmp_path, command=command)

    dnf.autoremove()
    assert argvs(command) == [
        [
            "dnf5",
            "repoquery",
            "--unneeded",
            "--quiet",
            "--queryformat",
            "%{name}\n",
        ]
    ]
    assert ctx.changes == []
    assert isinstance(ctx.calls[0], dnf.AutoremoveResult)
    assert ctx.calls[0].action == "dnf.autoremove"
    assert ctx.calls[0].summary == "ensure no unneeded packages"
    assert call_data(ctx.calls[0]) == {"removed": []}

    command.responses = [response(0, "libfoo\n libbar \n"), response(0), response(0, "")]
    ctx = make_context(tmp_path, command=command)
    dnf.autoremove()
    assert command.calls[2][0] == ["dnf5", "autoremove", "-y"]
    assert command.calls[2][1]["sudo"] is True
    assert command.calls[3][0] == [
        "dnf5",
        "repoquery",
        "--unneeded",
        "--quiet",
        "--queryformat",
        "%{name}\n",
    ]
    assert isinstance(ctx.changes[0], dnf.AutoremoveResult)
    assert call_data(ctx.changes[0]) == {"removed": ["libfoo", "libbar"]}
    assert ctx.changes[0].summary == "-libfoo -libbar"
    assert ctx.notes == []

    # Protected packages (e.g. the running kernel) can stay unneeded; only
    # actual removals are reported, and the remainder is noted, not failed.
    command = FakeCommandRunner()
    command.responses = [response(0, "libfoo\nkernel\n"), response(0), response(0, "kernel\n")]
    ctx = make_context(tmp_path, command=command)
    dnf.autoremove()
    assert ctx.notes == ["packages still unneeded after autoremove: kernel"]
    assert call_data(ctx.changes[0]) == {"removed": ["libfoo"]}
    assert ctx.changes[0].summary == "-libfoo"

    # when every unneeded package is protected, nothing was removed
    command = FakeCommandRunner()
    command.responses = [response(0, "kernel\n"), response(0), response(0, "kernel\n")]
    ctx = make_context(tmp_path, command=command)
    dnf.autoremove()
    assert ctx.notes == ["packages still unneeded after autoremove: kernel"]
    assert ctx.changes == []
    assert isinstance(ctx.calls[0], dnf.AutoremoveResult)
    assert ctx.calls[0].changed is False
    assert ctx.calls[0].summary == "ensure no unneeded packages are removable"
    assert call_data(ctx.calls[0]) == {"removed": []}


def test_copr_scenarios(tmp_path):
    # an already enabled COPR is a no-op
    command = FakeCommandRunner()
    command.responses = [response(0, "owner/project\n")]
    ctx = make_context(tmp_path, command=command)

    dnf.copr("owner/project")
    assert argvs(command) == [["dnf5", "copr", "list"]]
    assert ctx.changes == []

    # a missing COPR is enabled
    command = FakeCommandRunner()
    command.responses = [response(0, ""), response(0)]
    ctx = make_context(tmp_path, command=command)

    dnf.copr("owner/project")
    assert command.calls[1][0] == [
        "dnf5",
        "copr",
        "enable",
        "-y",
        "owner/project",
    ]
    assert isinstance(ctx.changes[0], dnf.CoprResult)
    assert ctx.changes[0].action == "dnf.copr"
    assert call_data(ctx.changes[0]) == {"repository": "owner/project"}

    # an enabled COPR is removed
    command = FakeCommandRunner()
    command.responses = [response(0, "owner/project\n"), response(0)]
    ctx = make_context(tmp_path, command=command)

    dnf.copr("owner/project", state="absent")
    assert command.calls[1][0] == ["dnf5", "copr", "remove", "owner/project"]
    assert command.calls[1][1]["sudo"] is True
    assert ctx.changes[0].summary == "remove COPR owner/project"

    # removing an absent COPR is a no-op
    command = FakeCommandRunner()
    command.responses = [response(0, "")]
    ctx = make_context(tmp_path, command=command)

    dnf.copr("owner/project", state="absent")
    assert argvs(command) == [["dnf5", "copr", "list"]]
    assert ctx.changes == []


def test_rpm_scenarios(tmp_path):
    source = "https://example.test/tool-release-2-1.noarch.rpm"

    # a missing release package is installed
    command = FakeCommandRunner()
    command.responses = [
        response(0, "tool-release\n"),
        response(1, "package tool-release is not installed\n"),
        response(0),
        response(0, "OK:tool-release\n"),
    ]
    make_context(tmp_path, command=command)

    result = dnf.rpm(source)
    assert command.calls[0][0] == [
        "dnf5",
        "repoquery",
        "--queryformat",
        "%{name}\n",
        source,
    ]
    assert command.calls[1][0] == ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "tool-release"]
    assert command.calls[2][0] == ["dnf5", "install", "-y", source]
    assert command.calls[2][1]["sudo"] is True
    assert command.calls[3][0] == ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "tool-release"]
    assert isinstance(result, dnf.RpmResult)
    assert result.action == "dnf.rpm"
    assert call_data(result) == {"installed": ["tool-release"]}

    # an already installed release package is a no-op
    command = FakeCommandRunner()
    command.responses = [response(0, "tool-release\n"), response(0, "OK:tool-release\n")]
    ctx = make_context(tmp_path, command=command)

    result = dnf.rpm(source)
    assert argvs(command) == [
        [
            "dnf5",
            "repoquery",
            "--queryformat",
            "%{name}\n",
            source,
        ],
        ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "tool-release"],
    ]
    assert result.changed is False
    assert isinstance(result, dnf.RpmResult)
    assert call_data(result) == {"installed": []}
    assert ctx.changes == []

    # dry run reports the install without running dnf
    command = FakeCommandRunner()
    command.responses = [
        response(0, "tool-release\n"),
        response(1, "package tool-release is not installed\n"),
    ]
    make_context(tmp_path, dry_run=True, command=command)

    result = dnf.rpm(source)
    assert argvs(command) == [
        [
            "dnf5",
            "repoquery",
            "--queryformat",
            "%{name}\n",
            source,
        ],
        ["rpm", "-q", "--queryformat", "OK:%{NAME}\n", "tool-release"],
    ]
    assert result.changed is True
    assert call_data(result) == {"installed": ["tool-release"]}

    # a local RPM path is passed through verbatim
    local = tmp_path / "tool-release-2-1.noarch.rpm"
    command = FakeCommandRunner()
    command.responses = [
        response(0, "tool-release\n"),
        response(1, "package tool-release is not installed\n"),
        response(0),
        response(0, "OK:tool-release\n"),
    ]
    make_context(tmp_path, command=command)

    result = dnf.rpm(local)

    assert command.calls[2][0] == ["dnf5", "install", "-y", str(local)]
    assert call_data(result) == {"installed": ["tool-release"]}

    # multiple URL and local sources install in one transaction
    url = "https://example.test/tool-release-2-1.noarch.rpm"
    extra = tmp_path / "extra-release-1-1.noarch.rpm"
    command = FakeCommandRunner()
    command.responses = [
        response(0, "tool-release\nextra-release\n"),
        response(1, "package tool-release is not installed\npackage extra-release is not installed\n"),
        response(0),
        response(0, "OK:tool-release\nOK:extra-release\n"),
    ]
    make_context(tmp_path, command=command)

    result = dnf.rpm([url, extra])

    assert command.calls[2][0] == ["dnf5", "install", "-y", url, str(extra)]
    assert call_data(result) == {"installed": ["tool-release", "extra-release"]}
    assert result.summary == "install tool-release-2-1.noarch.rpm, extra-release-1-1.noarch.rpm"


def test_rpm_install_that_leaves_packages_missing_fails(tmp_path):
    source = "https://example.test/tool-release-2-1.noarch.rpm"
    command = FakeCommandRunner()
    command.responses = [
        response(0, "tool-release\n"),
        response(1, "package tool-release is not installed\n"),
        response(0),
        response(1, "package tool-release is not installed\n"),
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="packages still missing after install: tool-release"):
        dnf.rpm(source)


def test_repository_scenarios(tmp_path):
    # required arguments are validated
    make_context(tmp_path)
    with pytest.raises(TaskFailed, match="source is required"):
        dnf.repository()
    with pytest.raises(TaskFailed, match="name is required"):
        dnf.repository("https://example.test/tool.repo", state="absent")

    reposdir = tmp_path / "repos.d"
    reposdir.mkdir()

    # a missing repository file is added, then an existing one is a no-op
    command = FakeCommandRunner()
    command.responses = [response(0, f"reposdir = {reposdir}\n"), response(0)]
    ctx = make_context(tmp_path, command=command)

    dnf.repository("https://example.test/tool.repo")
    assert command.calls[0][0] == ["dnf5", "--dump-main-config"]
    assert command.calls[1][0] == [
        "dnf5",
        "config-manager",
        "addrepo",
        "--from-repofile=https://example.test/tool.repo",
        "--save-filename=tool.repo",
    ]
    assert command.calls[1][1]["sudo"] is True
    assert isinstance(ctx.changes[0], dnf.RepositoryResult)
    assert ctx.changes[0].action == "dnf.repository"
    assert call_data(ctx.changes[0]) == {
        "repository": "https://example.test/tool.repo",
        "path": str(reposdir / "tool.repo"),
    }

    (reposdir / "tool.repo").write_text("[tool]\n", encoding="utf-8")
    command = FakeCommandRunner()
    command.responses = [response(0, f"reposdir = {reposdir}\n")]
    ctx = make_context(tmp_path, command=command)
    dnf.repository("https://example.test/tool.repo")
    assert argvs(command) == [["dnf5", "--dump-main-config"]]
    assert ctx.changes == []

    # an existing repository file is removed, then a missing one is a no-op
    repo_file = reposdir / "tool.repo"
    command = FakeCommandRunner()
    command.responses = [response(0, f"reposdir = {reposdir}\n"), response(0)]
    ctx = make_context(tmp_path, command=command)

    dnf.repository(state="absent", name="tool.repo")
    assert command.calls[1][0] == ["rm", "-f", str(repo_file)]
    assert command.calls[1][1]["sudo"] is True
    assert ctx.changes[0].summary == "remove repository tool.repo"

    repo_file.unlink()
    command = FakeCommandRunner()
    command.responses = [response(0, f"reposdir = {reposdir}\n")]
    ctx = make_context(tmp_path, command=command)
    dnf.repository(state="absent", name="tool.repo")
    assert argvs(command) == [["dnf5", "--dump-main-config"]]
    assert ctx.changes == []


def test_sources_resolve_relative_to_the_bundle(tmp_path):
    bundle_dir = tmp_path / "bundles" / "base"
    files_dir = bundle_dir / "files"
    files_dir.mkdir(parents=True)
    (files_dir / "tool.repo").write_text("[tool]\n")
    (files_dir / "tool-release-1-1.noarch.rpm").write_bytes(b"rpm")
    nested_dir = bundle_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "extra.repo").write_text("[extra]\n")

    bundle = Bundle("base", path=bundle_dir)
    bundle.task("Task")(lambda: None)

    reposdir = tmp_path / "repos.d"
    reposdir.mkdir()

    def context(command, responses):
        command.responses = responses
        ctx = make_context(tmp_path, command=command)
        ctx.begin_task(bundle.tasks[0])
        return ctx

    # a bare name resolves inside the bundle's merged files view
    command = FakeCommandRunner()
    ctx = context(command, [response(0, f"reposdir = {reposdir}\n"), response(0)])
    dnf.repository("tool.repo")
    assert command.calls[1][0] == [
        "dnf5",
        "config-manager",
        "addrepo",
        f"--from-repofile={files_dir / 'tool.repo'}",
        "--save-filename=tool.repo",
    ]
    assert call_data(ctx.changes[0])["repository"] == str(files_dir / "tool.repo")

    # any other relative path resolves against the bundle directory
    command = FakeCommandRunner()
    context(command, [response(0, f"reposdir = {reposdir}\n"), response(0)])
    dnf.repository("nested/extra.repo")
    assert command.calls[1][0] == [
        "dnf5",
        "config-manager",
        "addrepo",
        f"--from-repofile={nested_dir / 'extra.repo'}",
        "--save-filename=extra.repo",
    ]

    # rpm sources resolve the same way
    command = FakeCommandRunner()
    context(
        command,
        [
            response(0, "tool-release\n"),
            response(1, "package tool-release is not installed\n"),
            response(0),
            response(0, "OK:tool-release\n"),
        ],
    )
    dnf.rpm("tool-release-1-1.noarch.rpm")
    assert command.calls[0][0] == [
        "dnf5",
        "repoquery",
        "--queryformat",
        "%{name}\n",
        str(files_dir / "tool-release-1-1.noarch.rpm"),
    ]
    assert command.calls[2][0] == [
        "dnf5",
        "install",
        "-y",
        str(files_dir / "tool-release-1-1.noarch.rpm"),
    ]


def test_config_set_absent_and_dry_run(tmp_path):
    # set an option and confirm idempotency
    path = tmp_path / "dnf.conf"
    path.write_text("[main]\ninstallonly_limit = 3\n")
    ctx = local_sudo_context(tmp_path)

    result = dnf.config("best", value=True, path=path)

    assert path.read_text() == "[main]\ninstallonly_limit = 3\nbest = True\n"
    assert isinstance(result, dnf.ConfigResult)
    assert result.action == "dnf.config"
    assert result.changed is True
    assert result.summary == f"set best in [main] of {path}"
    assert call_data(result) == {
        "path": str(path),
        "section": "main",
        "option": "best",
        "value": "True",
        "ini_action": "added",
    }

    result = dnf.config("best", value=True, path=path)
    assert result.changed is False
    assert result.summary == f"ensure best is True in [main] of {path}"
    assert call_data(result)["ini_action"] == "unchanged"
    assert len(ctx.changes) == 1

    # remove an option and confirm idempotency
    absent_path = tmp_path / "absent.conf"
    absent_path.write_text("[main]\nbest = True\nkeep = 1\n")
    absent_ctx = local_sudo_context(tmp_path)

    result = dnf.config("best", state="absent", path=absent_path)

    assert absent_path.read_text() == "[main]\nkeep = 1\n"
    assert result.changed is True
    assert result.summary == f"remove best from [main] of {absent_path}"
    assert call_data(result) == {
        "path": str(absent_path),
        "section": "main",
        "option": "best",
        "value": None,
        "ini_action": "removed",
    }

    result = dnf.config("best", state="absent", path=absent_path)
    assert result.changed is False
    assert result.summary == f"ensure best is absent from [main] of {absent_path}"
    assert call_data(result)["ini_action"] == "unchanged"
    assert len(absent_ctx.changes) == 1

    # dry run reports the change without writing
    dry_path = tmp_path / "dry.conf"
    dry_path.write_text("[main]\nbest = False\n")
    dry_ctx = local_sudo_context(tmp_path, dry_run=True)

    result = dnf.config("best", value=True, path=dry_path)

    assert result.changed is True
    assert result.summary == f"set best in [main] of {dry_path}"
    assert dry_path.read_text() == "[main]\nbest = False\n"
    assert len(dry_ctx.changes) == 1


def test_config_creates_missing_file_and_normalizes_values(tmp_path):
    # a missing file is created with the default mode
    path = tmp_path / "new.conf"
    local_sudo_context(tmp_path)

    result = dnf.config("gpgcheck", value=True, path=path)

    assert path.read_text() == "[main]\ngpgcheck = True\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert call_data(result)["ini_action"] == "added"

    # typed values are normalized before writing
    typed = tmp_path / "typed.conf"
    typed.write_text("[main]\n")
    local_sudo_context(tmp_path)

    dnf.config("installonly_limit", 5, path=typed)
    dnf.config("excludepkgs", ["foo", "bar", "foo"], path=typed)
    dnf.config("best", value=False, path=typed)
    dnf.config("releasever", "42", path=typed)

    assert typed.read_text() == (
        "[main]\ninstallonly_limit = 5\nexcludepkgs = foo, bar\nbest = False\nreleasever = 42\n"
    )


def test_config_validates_arguments_before_touching_the_file(tmp_path):
    ctx = local_sudo_context(tmp_path)
    missing = tmp_path / "missing.conf"

    with pytest.raises(TaskFailed, match="requires a value"):
        dnf.config("best", path=missing)
    with pytest.raises(TaskFailed, match="state 'absent' does not take a value"):
        dnf.config("best", "1", path=missing, state="absent")
    with pytest.raises(TaskFailed, match="invalid config state"):
        dnf.config("best", "1", path=missing, state="maybe")
    with pytest.raises(TaskFailed, match="must be a boolean"):
        dnf.config("best", "1", path=missing, sudo="yes")
    with pytest.raises(TaskFailed, match="ini option must not be empty"):
        dnf.config("  ", "1", path=missing)
    with pytest.raises(TaskFailed, match="config path must not be empty"):
        dnf.config("best", "1", path="")
    with pytest.raises(TaskFailed, match="control characters"):
        dnf.config("best", "a\nb", path=missing)
    with pytest.raises(TaskFailed, match="unsupported config value type"):
        dnf.config("best", 1.5, path=missing)
    with pytest.raises(TaskFailed, match="must be strings"):
        dnf.config("best", ["a", 1], path=missing)
    with pytest.raises(TaskFailed, match="config value must not be empty"):
        dnf.config("best", [], path=missing)
    with pytest.raises(TaskFailed, match="must be a sequence"):
        dnf.config("best", {"a", "b"}, path=missing)

    assert not missing.exists()
    assert ctx.changes == []


def test_config_defaults_to_etc_dnf_conf(tmp_path, monkeypatch):
    target = tmp_path / "dnf.conf"
    monkeypatch.setattr(dnf, "_DEFAULT_CONFIG_PATH", target)
    local_sudo_context(tmp_path)

    result = dnf.config("best", value=True)

    assert target.read_text() == "[main]\nbest = True\n"
    assert result.path == str(target)
    assert result.section == "main"


def test_config_uses_privileged_worker_when_sudo(tmp_path):
    path = tmp_path / "dnf.conf"
    path.write_text("[main]\nbest = False\n")
    ctx = privileged_context(tmp_path)

    try:
        result = dnf.config("best", value=True, path=path)
        assert result.changed is True
        assert path.read_text() == "[main]\nbest = True\n"

        result = dnf.config("best", value=True, path=path)
        assert result.changed is False
        assert ctx.sudo.refresh_count > 0
    finally:
        ctx.close()


def test_config_rejects_directories_symlinks_and_non_utf8_files(tmp_path):
    local_sudo_context(tmp_path)

    with pytest.raises(TaskFailed, match="directory"):
        dnf.config("best", "1", path=tmp_path)

    target = tmp_path / "target.conf"
    target.write_text("[main]\nbest = False\n")
    link = tmp_path / "link.conf"
    link.symlink_to(target)
    with pytest.raises(TaskFailed, match="symlink"):
        dnf.config("best", "1", path=link)

    binary = tmp_path / "binary.conf"
    binary.write_bytes(b"[main]\n\xff\xfe\n")
    with pytest.raises(TaskFailed, match="UTF-8"):
        dnf.config("best", "1", path=binary)

    assert target.read_text() == "[main]\nbest = False\n"


def test_installed_query_pins_parsable_locale(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "OK:git\n")]
    make_context(tmp_path, command=command)

    dnf.packages(["git"])

    assert command.calls[0][1]["env"] == DEFAULT_PARSABLE_ENV


def test_group_list_probe_pins_parsable_locale(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "")]
    make_context(tmp_path, command=command)

    dnf.packages(["@nonexistent-group"], state="absent")

    assert command.calls[0][0] == ["dnf5", "group", "list", "--installed", "--hidden"]
    assert command.calls[0][1]["env"] == DEFAULT_PARSABLE_ENV


def test_mixed_missing_and_operational_error_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package foo is not installed\n", "rpm: error while reading package bar: rpmdb damaged\n")
    ]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not query installed packages: rpm: error"):
        dnf.packages(["foo", "bar"])


def test_unmatched_diagnostic_raises_instead_of_masking(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1, "Das Paket foo ist nicht installiert\n", "")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not query installed packages"):
        dnf.packages(["foo"])


def test_operational_error_on_stdout_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1, "OK:foo\npackage bar is not installed\nerror: rpmdb open failed\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not query installed packages: error: rpmdb open failed"):
        dnf.packages(["foo", "bar"])


def test_nevra_request_counts_as_installed(tmp_path):
    # The marker line carries the package NAME, which differs from a NEVRA request.
    command = FakeCommandRunner()
    command.responses = [
        response(1, "OK:bash\npackage vim is not installed\n"),
        response(0),
        response(0, "OK:vim\n"),
    ]
    ctx = make_context(tmp_path, command=command)

    dnf.packages(["bash-5.3.9-3.fc44.x86_64", "vim"])

    assert command.calls[1][0] == ["dnf5", "install", "-y", "--setopt=install_weak_deps=False", "vim"]
    assert call_data(ctx.changes[0]) == {
        "added": ["vim"],
        "removed": [],
        "groups": [],
        "packages": ["vim"],
    }


def test_reposdir_probe_failure_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(1, stderr="error: failed to read config\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="could not dump the dnf main configuration"):
        dnf.repository("https://example.test/tool.repo")


def test_reposdir_missing_key_raises(tmp_path):
    command = FakeCommandRunner()
    command.responses = [response(0, "cachedir = /var/cache/dnf\n")]
    make_context(tmp_path, command=command)

    with pytest.raises(TaskFailed, match="did not report reposdir"):
        dnf.repository("https://example.test/tool.repo")


def test_package_booleans_are_validated(tmp_path):
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="group must be a boolean"):
        dnf.packages(["git"], group=1)
    with pytest.raises(TaskFailed, match="weak_deps must be a boolean"):
        dnf.packages(["git"], weak_deps="yes")
    with pytest.raises(TaskFailed, match="allowerasing must be a boolean"):
        dnf.swap("old", "new", allowerasing=1)


def test_group_description_is_not_an_installed_identity(tmp_path):
    # a group named like another group's description is not yet installed
    command = FakeCommandRunner()
    command.responses = [
        response(0, "ID Name Installed\nmultimedia Multimedia yes\n"),
        response(0),
        response(0, "ID Name Installed\nmultimedia Multimedia yes\nMultimedia Audio yes\n"),
    ]
    make_context(tmp_path, command=command)

    result = dnf.packages(["@Multimedia"])

    assert result.changed is True
    assert argvs(command)[1] == ["dnf5", "install", "-y", "--setopt=install_weak_deps=False", "@Multimedia"]
    assert call_data(result)["added"] == ["Multimedia"]


def test_packages_results_have_a_typed_schema_across_branches(tmp_path):
    command = FakeCommandRunner()
    command.responses = [
        response(1, "package vim is not installed\n"),
        response(0),
        response(0, "OK:vim\n"),
    ]
    make_context(tmp_path, command=command)
    installed = dnf.packages(["vim"])

    command = FakeCommandRunner()
    command.responses = [response(0, "OK:vim\n")]
    make_context(tmp_path, command=command)
    kept = dnf.packages(["vim"])

    command = FakeCommandRunner()
    command.responses = [
        response(0, "OK:vim\n"),
        response(0),
        response(1, "package vim is not installed\n"),
    ]
    make_context(tmp_path, command=command)
    removed = dnf.packages(["vim"], state="absent")

    command = FakeCommandRunner()
    command.responses = [response(1, "package vim is not installed\n")]
    make_context(tmp_path, command=command)
    already_absent = dnf.packages(["vim"], state="absent")

    assert installed.removed == []
    assert removed.added == []
    for result in (installed, kept, removed, already_absent):
        assert isinstance(result, dnf.PackagesResult)
        assert result.action == "dnf.packages"
