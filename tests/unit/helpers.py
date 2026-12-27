"""Shared test doubles and builders."""

import http.server
import importlib
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import fields
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any, Final

from kitup.commands import CommandRunner, raise_for_status
from kitup.context import TaskContext, set_current_context
from kitup.output import Output
from kitup.project import Project
from kitup.registry import Bundle
from kitup.results import CallResult
from kitup.session import Session
from kitup.variables import Vars

# Names of arbitrary package trees imported by tests, cleaned up by the
# conftest cleanup_trees fixture after each test.
_imported_trees: list[str] = []

# Task contexts created by make_context, closed by the conftest
# cleanup_contexts fixture after each test.
_open_contexts: list[TaskContext] = []


def make_session(*, no_pycache: bool = True) -> Session:
    """Return a Session with pycache disabled by default for tests."""
    return Session(no_pycache=no_pycache)


def load_project(root: Any, **kwargs: Any) -> Project:
    """Load a project in a temporary session, returning the Project.

    The session closes when this returns; tests that access ``sys.modules``,
    call ``load_vars``, or run tasks needing action inference must open a
    session explicitly with ``make_session()`` instead.
    """
    with make_session() as session:
        return session.load_project(root, **kwargs)


def load_project_modules(root: Any, **kwargs: Any) -> Project:
    """Load project modules in a temporary session, returning the Project."""
    with make_session() as session:
        return session.load_project_modules(root, **kwargs)


def import_tree(
    tmp_path: Path,
    files: dict[str, str],
    *,
    entry: str | None = None,
    name: str | None = None,
) -> tuple[str, ModuleType]:
    """Write a unique package tree under ``tmp_path`` and import it.

    Returns the tree name and the imported module. The tree is registered for
    cleanup by the conftest ``cleanup_trees`` fixture.
    """
    name = name or f"pkg_{uuid.uuid4().hex}"
    for relative, text in files.items():
        write_source(tmp_path / name / relative, text)
    path_entry = str(tmp_path)
    sys.path.insert(0, path_entry)
    try:
        importlib.invalidate_caches()
        module = importlib.import_module(name if entry is None else f"{name}.{entry}")
    finally:
        sys.path.remove(path_entry)
    _imported_trees.append(name)
    return name, module


def cleanup_imported_trees() -> None:
    """Remove all registered import trees from ``sys.modules``."""
    for name in _imported_trees:
        for mod_name in tuple(sys.modules):
            if mod_name == name or mod_name.startswith(f"{name}."):
                sys.modules.pop(mod_name, None)
    _imported_trees.clear()


def close_open_contexts() -> None:
    """Close every task context created by ``make_context``."""
    for context in _open_contexts:
        context.close()
    _open_contexts.clear()


def call_data(result: CallResult) -> dict[str, Any]:
    """Return a typed call's payload fields without the reserved base fields."""
    return {
        item.name: getattr(result, item.name)
        for item in fields(result)
        if item.name not in {"action", "changed", "summary"}
    }


def completed(
    argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a scripted command result for FakeCommandRunner."""
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


# Matches FakeCommandRunner's default locale_available, which selects "C.utf8".
DEFAULT_PARSABLE_ENV: Final = {"LC_ALL": "C.utf8", "LC_MESSAGES": "C.utf8", "LANGUAGE": "C.utf8", "LANG": "C.utf8"}


class FakeCommandRunner:
    """Records commands and returns a scripted result.

    ``["locale", "-a"]`` is auto-answered from ``locale_available`` instead of
    ``responses`` and counted in ``locale_probes``; set it to ``None`` to
    script the probe explicitly.
    """

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.responses: list[Callable[[list[str]], int | subprocess.CompletedProcess[str]]] = []
        self.locale_available: list[str] | None = ["C", "C.utf8", "POSIX"]
        self.locale_returncode: int = 0
        self.locale_probes: int = 0

    def run(self, *argv: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        if command == ["locale", "-a"] and self.locale_available is not None:
            self.locale_probes += 1
            result = completed(command, self.locale_returncode, "".join(f"{name}\n" for name in self.locale_available))
        else:
            self.calls.append((command, kwargs))
            response = self.responses.pop(0)(command) if self.responses else self.returncode
            result = (
                response
                if isinstance(response, subprocess.CompletedProcess)
                else subprocess.CompletedProcess(command, response, self.stdout, self.stderr)
            )
        if kwargs.get("check", True):
            raise_for_status(result)
        return result


def response(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    """Build a scripted response for ``FakeCommandRunner.responses``."""
    return lambda argv: completed(argv, returncode, stdout, stderr)


def argvs(command: FakeCommandRunner) -> list[list[str]]:
    """Return the argv of every command recorded by a fake runner."""
    return [argv for argv, _ in command.calls]


def plain_output() -> Output:
    """Return a non-interactive output sink for rendering assertions."""
    return Output(StringIO(), no_color=True)


def write_source(path: Path, content: str) -> None:
    """Write UTF-8 source text, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@contextmanager
def serve_http(handler: type[http.server.BaseHTTPRequestHandler]) -> Iterator[str]:
    """Run a local HTTP server on a random port and yield its base URL.

    Handler exceptions are relayed to the caller once the body exits cleanly,
    and the server thread must terminate during cleanup.
    """
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    errors: list[BaseException] = []

    def handle_error(*_: object) -> None:
        error = sys.exc_info()[1]
        if error is not None:
            errors.append(error)

    server.handle_error = handle_error  # type: ignore[method-assign]
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive(), "HTTP test server thread did not terminate"
    if errors:
        raise errors[0]


class FakeSudo:
    """Minimal PrivilegeManager stand-in."""

    def __init__(self, *, is_root: bool = False) -> None:
        self.is_root = is_root
        self.refresh_count = 0
        self.require_count = 0
        self.reasons: list[str | None] = []
        self.valid = False

    def validate(self) -> None:
        if self.credentials_valid():
            return
        self.authenticate()

    def authenticate(self, reason: str | None = None) -> None:
        self.refresh_count += 1
        self.reasons.append(reason)
        self.valid = True

    def require_available(self) -> None:
        self.require_count += 1

    def credentials_valid(self) -> bool:
        return self.valid

    def is_auth_failure(self, result: subprocess.CompletedProcess[str]) -> bool:
        if result.returncode == 0:
            return False
        if not any(line.startswith("sudo: ") for line in result.stderr.splitlines()):
            return False
        return not self.credentials_valid()

    def wrap(self, argv: list[str]) -> list[str]:
        return argv if self.is_root else ["sudo", "-n", "--", *argv]


class PassthroughSudo(FakeSudo):
    """Sudo stand-in that lets tests execute helper commands locally."""

    def wrap(self, argv: list[str]) -> list[str]:
        return argv


def make_context(
    tmp_path,
    *,
    dry_run: bool = False,
    diff: bool = False,
    verbose: bool = False,
    command: FakeCommandRunner | None = None,
    sudo: FakeSudo | None = None,
    root: Path | None = None,
    project: Project | None = None,
    vars: Vars | None = None,
    facts: dict[str, Any] | None = None,
    bundle_vars: Mapping[Bundle, Vars] | None = None,
    output=None,
) -> TaskContext:
    root = tmp_path if root is None else root
    context = TaskContext(
        dry_run=dry_run,
        diff=diff,
        verbose=verbose,
        root=root,
        project=project or Project(root=root),
        vars=vars or Vars(),
        facts=facts or {},
        sudo=sudo or FakeSudo(),  # type: ignore[arg-type]
        command=command or FakeCommandRunner(),  # type: ignore[arg-type]
        bundle_vars=bundle_vars,
        output=output,
    )
    set_current_context(context)
    _open_contexts.append(context)
    return context


def privileged_context(tmp_path) -> TaskContext:
    """Return a context whose privileged commands run locally."""
    sudo = PassthroughSudo()
    return make_context(tmp_path, command=CommandRunner(sudo), sudo=sudo, output=plain_output())


def local_sudo_context(tmp_path, **kwargs) -> TaskContext:
    """Return a context where ``sudo=True`` file operations run locally in tests."""
    return make_context(tmp_path, sudo=FakeSudo(is_root=True), **kwargs)


def add_task(
    bundle: Bundle,
    func: Callable[[], Any],
    *,
    name: str | None = None,
    tags: Sequence[str] = (),
    when: Callable[[], bool] | None = None,
) -> Callable[[], Any]:
    if name is None:
        return bundle.task(func, tags=tags, when=when)
    return bundle.task(name, tags=tags, when=when)(func)
