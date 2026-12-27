import grp
import pwd
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from kitup.errors import TaskFailed
from kitup.modules import users

from .helpers import FakeCommandRunner, argvs, call_data, completed, make_context

PASSWORD = "$6$kitup-test$LOewqL.rBYltdCYVJzzJvj2GJPwRIYtIRATKZWYBHuVQqgpiBQ4EmSwr926LJv.g5VmhlqkdCa6.DgSfJ8I420"


class FakeAccounts(FakeCommandRunner):
    """Stateful fake for the account commands used by the users module."""

    def __init__(self) -> None:
        super().__init__()
        self.users: dict[str, dict[str, object]] = {}
        self.groups: dict[str, dict[str, object]] = {}
        self.shadows: dict[str, str] = {}
        self.fail: dict[str, str] = {}

    def add_user(self, name: str, *, uid: int, gid: int, home: str, shell: str, password: str | None = None) -> None:
        self.users[name] = {"uid": uid, "gid": gid, "home": home, "shell": shell}
        if password is not None:
            self.shadows[name] = password

    def add_group(self, name: str, *, gid: int, members: tuple[str, ...] = ()) -> None:
        self.groups[name] = {"gid": gid, "members": list(members)}

    def run(self, *argv: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        self.calls.append((command, kwargs))
        if command[0] in self.fail:
            raise TaskFailed("command failed", command=command, stderr=self.fail[command[0]])
        if command[0] == "getent":
            return self._getent(command)
        if command[0] == "useradd":
            return self._useradd(command)
        if command[0] == "usermod":
            return self._usermod(command)
        if command[0] == "userdel":
            return self._userdel(command)
        if command[0] == "groupadd":
            return self._groupadd(command)
        if command[0] == "groupdel":
            return self._groupdel(command)
        if command[0] == "gpasswd":
            return self._gpasswd(command)
        if command[0] == "chpasswd":
            return self._chpasswd(command, kwargs.get("stdin"))
        return completed(command, 1, "", f"unexpected command: {command}")

    def _getent(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        database, key = command[1], command[2]
        if database == "shadow":
            shadow = self.shadows.get(key)
            if shadow is None:
                return completed(command, 2)
            return completed(command, 0, f"{key}:{shadow}:19000:0:99999:7:::\n")
        return completed(command, 2)

    def pwd_entry(self, name: str) -> SimpleNamespace:
        user = self.users.get(name)
        if user is None:
            raise KeyError(name)
        return SimpleNamespace(
            pw_name=name,
            pw_uid=user["uid"],
            pw_gid=user["gid"],
            pw_dir=user["home"],
            pw_shell=user["shell"],
        )

    def grp_entry(self, name: str) -> SimpleNamespace:
        group = self.groups.get(name)
        if group is None:
            raise KeyError(name)
        return SimpleNamespace(gr_name=name, gr_gid=group["gid"], gr_mem=list(group["members"]))

    def grp_entry_by_gid(self, gid: int) -> SimpleNamespace:
        for name, group in self.groups.items():
            if group["gid"] == gid:
                return SimpleNamespace(gr_name=name, gr_gid=gid, gr_mem=list(group["members"]))
        raise KeyError(gid)

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(pwd, "getpwnam", self.pwd_entry)
        monkeypatch.setattr(grp, "getgrnam", self.grp_entry)
        monkeypatch.setattr(grp, "getgrgid", self.grp_entry_by_gid)

    def _useradd(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        name = command[-1]
        options = self._options(command)
        uid = int(options["-u"]) if "-u" in options else self._next_uid()
        gid = self._gid(options["-g"]) if "-g" in options else 1000
        home = options.get("-d", f"/home/{name}")
        shell = options.get("-s", "/bin/bash")
        self.users[name] = {"uid": uid, "gid": gid, "home": home, "shell": shell}
        if "-p" in options:
            self.shadows[name] = options["-p"]
        return completed(command)

    def _usermod(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        name = command[-1]
        user = self.users[name]
        options = self._options(command)
        if "-g" in options:
            user["gid"] = self._gid(options["-g"])
        if "-d" in options:
            user["home"] = options["-d"]
        if "-s" in options:
            user["shell"] = options["-s"]
        if "-p" in options:
            self.shadows[name] = options["-p"]
        return completed(command)

    def _userdel(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        name = command[-1]
        self.users.pop(name, None)
        self.shadows.pop(name, None)
        return completed(command)

    def _groupadd(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        name = command[-1]
        options = self._options(command)
        gid = int(options["-g"]) if "-g" in options else self._next_gid()
        self.groups[name] = {"gid": gid, "members": []}
        return completed(command)

    def _groupdel(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        name = command[-1]
        group = self.groups[name]
        for user, record in self.users.items():
            if record["gid"] == group["gid"]:
                raise TaskFailed(
                    "command failed",
                    command=command,
                    stderr=f"cannot remove the primary group of user {user}",
                )
        self.groups.pop(name, None)
        return completed(command)

    def _gpasswd(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        action, user, group = command[1], command[2], command[3]
        members = self.groups[group]["members"]
        if action == "-a" and user not in members:
            members.append(user)
        elif action == "-d" and user in members:
            members.remove(user)
        return completed(command)

    def _chpasswd(self, command: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        if not stdin:
            return completed(command, 1, "", "missing stdin")
        name, separator, password = stdin.strip().partition(":")
        if not separator or not name or not password:
            return completed(command, 1, "", "invalid stdin")
        self.shadows[name] = password
        return completed(command)

    def _options(self, command: list[str]) -> dict[str, str]:
        options: dict[str, str] = {}
        index = 1
        while index < len(command) - 1:
            option = command[index]
            if option in {"-u", "-g", "-d", "-s", "-p"}:
                options[option] = command[index + 1]
                index += 2
            else:
                index += 1
        return options

    def _gid(self, value: str) -> int:
        if value.isdigit():
            return int(value)
        return int(self.groups[value]["gid"])

    def _next_uid(self) -> int:
        return max((int(record["uid"]) for record in self.users.values()), default=1000) + 1

    def _next_gid(self) -> int:
        return max((int(record["gid"]) for record in self.groups.values()), default=1000) + 1


def make_users_context(
    tmp_path, *, dry_run: bool = False, accounts: FakeAccounts | None = None, monkeypatch=None
) -> tuple[Any, FakeAccounts]:
    store = accounts or FakeAccounts()
    if monkeypatch is not None:
        store.install(monkeypatch)
    return make_context(tmp_path, dry_run=dry_run, command=store), store


def test_create_user_with_attributes_and_options(tmp_path, monkeypatch):
    # create with every attribute, including a password
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    users.user(
        "alice",
        uid=1001,
        group="devs",
        home="/home/alice",
        shell="/bin/zsh",
        password=PASSWORD,
    )

    assert store.users["alice"] == {
        "uid": 1001,
        "gid": 1500,
        "home": "/home/alice",
        "shell": "/bin/zsh",
    }
    assert store.shadows["alice"] == PASSWORD
    assert call_data(ctx.changes[0]) == {
        "user": "alice",
        "changed_attributes": ["uid", "group", "home", "shell", "password"],
    }
    assert isinstance(ctx.changes[0], users.UserResult)
    assert ctx.changes[0].action == "users.user"
    assert ctx.changes[0].summary == "create user alice; set password for alice"
    assert argvs(store) == [
        ["useradd", "-m", "-u", "1001", "-g", "devs", "-d", "/home/alice", "-s", "/bin/zsh", "alice"],
        ["chpasswd", "-e"],
        ["getent", "shadow", "alice"],
    ]
    assert store.calls[0][1]["sudo"] is True
    assert store.calls[1][1]["stdin"] == f"alice:{PASSWORD}\n"
    assert all(PASSWORD not in command for command in argvs(store))

    # a second identical run is a no-op apart from the shadow probe
    arguments = {
        "uid": 1001,
        "group": "devs",
        "home": "/home/alice",
        "shell": "/bin/zsh",
        "password": PASSWORD,
    }
    before = len(store.calls)
    second, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", **arguments)
    assert second.changes == []
    assert argvs(store)[before:] == [["getent", "shadow", "alice"]]

    # create_home=False and a numeric primary GID
    store = FakeAccounts()
    _ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", create_home=False)
    assert ["useradd", "-M", "alice"] in argvs(store)
    assert store.users["alice"]["home"] == "/home/alice"

    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    _ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", group=1500, create_home=False)
    assert store.users["alice"]["gid"] == 1500


def test_create_false_requires_an_existing_user(tmp_path, monkeypatch):
    # a missing user fails instead of being created
    store = FakeAccounts()
    _ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    with pytest.raises(TaskFailed, match="create is False"):
        users.user("alice", create=False)
    assert "alice" not in store.users
    assert not any(command[0] == "useradd" for command in argvs(store))

    # the failure also applies during a dry run
    dry, store = make_users_context(tmp_path, monkeypatch=monkeypatch, dry_run=True, accounts=store)
    with pytest.raises(TaskFailed, match="create is False"):
        users.user("alice", create=False)
    assert dry.changes == []

    # an existing user is still modified, and repeating the change is a no-op
    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1000, home="/home/alice", shell="/bin/bash")
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", shell="/bin/zsh", create=False)
    assert store.users["alice"]["shell"] == "/bin/zsh"
    assert call_data(ctx.changes[0]) == {"user": "alice", "changed_attributes": ["shell"]}
    assert argvs(store) == [["usermod", "-s", "/bin/zsh", "alice"]]

    second, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", shell="/bin/zsh", create=False)
    assert second.changes == []

    # create is ignored for state="absent": removing a missing user is a no-op
    absent, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("bob", state="absent", create=False)
    assert absent.changes == []
    assert "bob" not in store.users


def test_modify_user_and_uid_scenarios(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1000, home="/home/alice", shell="/bin/bash")
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    users.user("alice", group="devs", home="/srv/alice", shell="/bin/zsh")

    assert store.users["alice"] == {
        "uid": 1001,
        "gid": 1500,
        "home": "/srv/alice",
        "shell": "/bin/zsh",
    }
    assert call_data(ctx.changes[0]) == {
        "user": "alice",
        "changed_attributes": ["group", "home", "shell"],
    }
    assert ["usermod", "-g", "devs", "-d", "/srv/alice", "-s", "/bin/zsh", "alice"] in argvs(store)

    # changing an existing UID is rejected, while repeating the same UID is a no-op
    before = len(store.calls)
    with pytest.raises(TaskFailed, match="changing an existing UID is not supported"):
        users.user("alice", uid=1002)
    assert not any(command[0] == "usermod" for command in argvs(store)[before:])

    ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", uid=1001)
    assert ctx.changes == []


def test_password_is_set_only_when_different(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_user(
        "alice",
        uid=1001,
        gid=1000,
        home="/home/alice",
        shell="/bin/bash",
        password="$6$old",
    )
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    users.user("alice", password=PASSWORD)

    assert store.shadows["alice"] == PASSWORD
    assert call_data(ctx.changes[0]) == {
        "user": "alice",
        "changed_attributes": ["password"],
    }
    assert PASSWORD not in str(ctx.changes)
    assert all(PASSWORD not in command for command in argvs(store))
    assert ["chpasswd", "-e"] in argvs(store)

    before = len(store.calls)
    second, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.user("alice", password=PASSWORD)

    assert second.changes == []
    assert argvs(store)[before:] == [["getent", "shadow", "alice"]]


def test_remove_user_scenarios(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1000, home="/home/alice", shell="/bin/bash")
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    users.user("alice", state="absent")
    assert "alice" not in store.users
    assert call_data(ctx.changes[0]) == {"user": "alice", "changed_attributes": []}
    assert ctx.changes[0].action == "users.user"
    assert ctx.changes[0].summary == "remove user alice"
    assert ["userdel", "alice"] in argvs(store)

    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch)
    users.user("alice", state="absent")
    assert ctx.changes == []
    assert not any(command[0] == "userdel" for command in argvs(store))


def test_group_lifecycle_scenarios(tmp_path, monkeypatch):
    # create with an explicit GID and verify idempotency
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch)

    users.group("devs", gid=1500)
    assert store.groups["devs"] == {"gid": 1500, "members": []}
    assert call_data(ctx.changes[0]) == {"group": "devs"}
    assert isinstance(ctx.changes[0], users.GroupResult)
    assert ctx.changes[0].action == "users.group"
    assert ["groupadd", "-g", "1500", "devs"] in argvs(store)

    before = len(store.calls)
    second, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.group("devs", gid=1500)
    assert second.changes == []
    assert argvs(store)[before:] == []

    # a group without an explicit GID lets groupadd choose one
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch)
    users.group("devs")
    assert ["groupadd", "devs"] in argvs(store)

    # an existing GID is immutable, but the same GID is a no-op
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    with pytest.raises(TaskFailed, match="changing an existing GID is not supported"):
        users.group("devs", gid=1600)

    ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.group("devs", gid=1500)
    assert ctx.changes == []

    # remove an existing group, then confirm removing a missing group is a no-op
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.group("devs", state="absent")
    assert "devs" not in store.groups
    assert call_data(ctx.changes[0]) == {"group": "devs"}
    assert ctx.changes[0].action == "users.group"
    assert ["groupdel", "devs"] in argvs(store)

    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch)
    users.group("devs", state="absent")
    assert ctx.changes == []
    assert not any(command[0] == "groupdel" for command in argvs(store))

    # a group that is still a user's primary group cannot be removed
    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1500, home="/home/alice", shell="/bin/bash")
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    with pytest.raises(TaskFailed, match="command failed"):
        users.group("devs", state="absent")
    assert "devs" in store.groups


def test_membership_add_remove_and_failures(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1000, home="/home/alice", shell="/bin/bash")
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    # add, then repeat as a no-op, then remove
    users.membership("alice", "devs")
    assert store.groups["devs"]["members"] == ["alice"]
    assert call_data(ctx.changes[0]) == {"user": "alice", "group": "devs"}
    assert isinstance(ctx.changes[0], users.MembershipResult)
    assert ctx.changes[0].action == "users.membership"

    before = len(store.calls)
    second, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.membership("alice", "devs")
    assert second.changes == []
    assert argvs(store)[before:] == []

    third, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    users.membership("alice", "devs", state="absent")
    assert store.groups["devs"]["members"] == []
    assert call_data(third.changes[0]) == {"user": "alice", "group": "devs"}
    assert third.changes[0].action == "users.membership"

    # membership in the primary group is implicit and needs no change
    primary_store = FakeAccounts()
    primary_store.add_user("alice", uid=1001, gid=1500, home="/home/alice", shell="/bin/bash")
    primary_store.add_group("devs", gid=1500)
    primary_ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=primary_store)
    users.membership("alice", "devs")
    assert primary_ctx.changes == []

    # removing the implicit primary-group membership is refused
    with pytest.raises(TaskFailed, match="primary group"):
        users.membership("alice", "devs", state="absent")

    # missing user and missing group are reported clearly
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    _ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    with pytest.raises(TaskFailed, match="user does not exist"):
        users.membership("alice", "devs")

    store = FakeAccounts()
    store.add_user("alice", uid=1001, gid=1000, home="/home/alice", shell="/bin/bash")
    _ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)
    with pytest.raises(TaskFailed, match="group does not exist"):
        users.membership("alice", "devs")


def test_dry_run_reports_without_mutating(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, dry_run=True, accounts=store)

    users.user(
        "alice",
        uid=1001,
        group="devs",
        home="/home/alice",
        shell="/bin/zsh",
        password=PASSWORD,
    )
    users.group("newgroup", gid=1600)

    assert call_data(ctx.changes[0]) == {
        "user": "alice",
        "changed_attributes": ["uid", "group", "home", "shell", "password"],
    }
    assert call_data(ctx.changes[1]) == {"group": "newgroup"}
    assert ctx.changes[1].action == "users.group"
    assert "alice" not in store.users
    assert "newgroup" not in store.groups
    assert not any(command[0] in {"useradd", "groupadd", "chpasswd"} for command in argvs(store))


def test_invalid_arguments_are_rejected(tmp_path, monkeypatch):
    make_users_context(tmp_path, monkeypatch=monkeypatch)

    cases = [
        (lambda: users.user(""), "user name must not be empty"),
        (lambda: users.user("-bad"), "invalid user name"),
        (lambda: users.user("alice", uid=-1), "uid must be a non-negative integer"),
        (lambda: users.user("alice", home="relative"), "home must be an absolute path"),
        (lambda: users.user("alice", shell="relative"), "shell must be an absolute path"),
        (lambda: users.user("alice", password="bad\nhash"), "password must not contain"),
        (lambda: users.user("alice", password="bad:hash"), "password must not contain"),
        (
            lambda: users.user("alice", password=PASSWORD, state="absent"),
            "password is only supported",
        ),
        (lambda: users.user("alice", create_home="yes"), "create_home must be a boolean"),
        (lambda: users.user("alice", create="yes"), "create must be a boolean"),
        (lambda: users.user("alice", group="bad group"), "invalid primary group"),
        (lambda: users.group(""), "group name must not be empty"),
        (lambda: users.group("devs", gid=-1), "gid must be a non-negative integer"),
        (lambda: users.membership("", "devs"), "user name must not be empty"),
        (lambda: users.membership("alice", ""), "group name must not be empty"),
    ]
    for call, message in cases:
        with pytest.raises(TaskFailed, match=message) as error:
            call()
        assert message in str(error.value), f"unexpected failure for case {message!r}: {error.value}"


def test_command_and_password_failure_scenarios(tmp_path, monkeypatch):
    # useradd failures propagate with their stderr
    store = FakeAccounts()
    store.fail["useradd"] = "useradd: cannot create user"
    _ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    with pytest.raises(TaskFailed, match="command failed"):
        users.user("alice")

    # chpasswd failures never expose the hash in the error
    store = FakeAccounts()
    store.add_user(
        "alice",
        uid=1001,
        gid=1000,
        home="/home/alice",
        shell="/bin/bash",
        password="$6$old",
    )
    store.fail["chpasswd"] = "chpasswd: failure"
    _ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    with pytest.raises(TaskFailed) as error:
        users.user("alice", password=PASSWORD)

    assert PASSWORD not in str(error.value)
    assert PASSWORD not in str(error.value.command)
    assert PASSWORD not in str(error.value.stderr)


def test_lookup_failures(tmp_path, monkeypatch):
    _ctx, _ = make_users_context(tmp_path, monkeypatch=monkeypatch)

    def fail(name):
        raise OSError("nss failure")

    monkeypatch.setattr(pwd, "getpwnam", fail)
    with pytest.raises(TaskFailed, match="could not look up user alice"):
        users.user("alice")

    monkeypatch.setattr(grp, "getgrnam", fail)
    with pytest.raises(TaskFailed, match="could not look up group devs"):
        users.group("devs")


def test_user_results_have_a_typed_schema_across_branches(tmp_path, monkeypatch):
    store = FakeAccounts()
    store.add_group("devs", gid=1500)
    _ctx, store = make_users_context(tmp_path, monkeypatch=monkeypatch, accounts=store)

    created = users.user("alice", uid=1001, group="devs", home="/home/alice", shell="/bin/bash")
    modified = users.user("alice", shell="/bin/zsh")
    unchanged = users.user("alice", shell="/bin/zsh")
    removed = users.user("alice", state="absent")
    already_absent = users.user("alice", state="absent")

    assert created.changed_attributes == ["uid", "group", "home", "shell"]
    assert modified.changed_attributes == ["shell"]
    assert unchanged.changed_attributes == []
    assert removed.changed_attributes == []
    assert already_absent.changed_attributes == []
    for result in (created, modified, unchanged, removed, already_absent):
        assert isinstance(result, users.UserResult)
        assert result.action == "users.user"
