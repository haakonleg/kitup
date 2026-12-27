"""Tests for the public custom-module API and project ``modules/`` discovery."""

import importlib
import sys
from pathlib import Path

import pytest

from kitup.context import current_context
from kitup.errors import BundleError, ProjectError
from kitup.registry import Bundle, Module, action_prefix, module, registered_modules
from kitup.results import CallResult

from ..helpers import write
from .helpers import import_tree, make_context, make_session

SINGLE_FILE = """
from kitup import module
from kitup.context import current_context
from kitup.results import CallResult

module("mytool")


def install():
    ctx = current_context()
    return ctx.changed(CallResult(changed=True, summary="install mytool"))
"""

PACKAGE_INIT = """
from kitup import module

module("webserver")
"""

PACKAGE_MODULE = """
from kitup.context import current_context
from kitup.results import CallResult


def install():
    ctx = current_context()
    return ctx.changed(CallResult(changed=True, summary="install webserver"))
"""

PACKAGE_WITH_HELPER = """
from kitup.context import current_context
from kitup.results import CallResult


def install():
    ctx = current_context()
    return ctx.changed(_result())


def _result():
    return CallResult(changed=True, summary="install webserver")
"""

MYTOOL = """
from kitup import module
from kitup.context import current_context
from kitup.modules import files
from kitup.results import CallResult

module("mytool")


def install():
    ctx = current_context()
    files.file(ctx.root / "out.txt", content="hello\\n")
    return ctx.changed(CallResult(changed=True, summary="install mytool"))
"""

TASKS = """
from kitup import task
from modules import mytool


@task
def install():
    mytool.install()
"""


def task_context(tmp_path: Path):
    bundle = Bundle("app")

    @bundle.task
    def run():
        ctx = current_context()
        return ctx.changed(CallResult(changed=True, summary="run"))

    context = make_context(tmp_path)
    context.begin_task(bundle.tasks[0])
    return context


def test_module_rejects_invalid_names():
    for name in (1, "", "not valid", "class", "a.b"):
        with pytest.raises(BundleError, match="module name"):
            module(name)  # type: ignore[arg-type]


def test_module_registration_prefixes_and_action_inference(tmp_path):
    name, _ = import_tree(tmp_path, {"tool.py": SINGLE_FILE})
    tool = importlib.import_module(f"{name}.tool")

    registered = tool.__kitup_module__
    assert isinstance(registered, Module)
    assert registered.name == "mytool"
    assert registered.module_name == f"{name}.tool"
    assert registered in registered_modules()
    assert action_prefix(f"{name}.tool") == "mytool"
    assert action_prefix(f"{name}.tool.submodule") == "mytool"
    task_context(tmp_path)
    assert tool.install().action == "mytool.install"

    name, _ = import_tree(
        tmp_path,
        {"mod/__init__.py": PACKAGE_INIT, "mod/nginx.py": PACKAGE_MODULE},
    )
    nginx = importlib.import_module(f"{name}.mod.nginx")

    assert action_prefix(f"{name}.mod.nginx") == "webserver"
    task_context(tmp_path)
    assert nginx.install().action == "webserver.install"

    name, _ = import_tree(
        tmp_path,
        {"mod/__init__.py": PACKAGE_INIT, "mod/nginx.py": PACKAGE_WITH_HELPER},
    )
    nginx = importlib.import_module(f"{name}.mod.nginx")

    task_context(tmp_path)
    assert nginx.install().action == "webserver.install"


def test_changed_action_fallbacks_explicit_values_and_sentinels(tmp_path):
    context = task_context(tmp_path)
    assert context.changed(CallResult(changed=True, summary="run")).action == "task.run"

    name, _ = import_tree(
        tmp_path,
        {
            "tool.py": """
from kitup import module
from kitup.context import current_context
from kitup.results import CallResult

module("mytool")


def install():
    ctx = current_context()
    return ctx.changed(CallResult(action="custom.step", changed=True, summary="install"))
"""
        },
    )
    tool = importlib.import_module(f"{name}.tool")

    task_context(tmp_path)
    assert tool.install().action == "custom.step"

    name, _ = import_tree(
        tmp_path,
        {
            "tool.py": """
from kitup import module
from kitup.context import current_context
from kitup.results import CallResult

module("mytool")


def install():
    ctx = current_context()
    return ctx.changed(CallResult(changed=True, summary="install"))
"""
        },
    )
    tool = importlib.import_module(f"{name}.tool")

    task_context(tmp_path)
    assert tool.install().action == "mytool.install"


def build_project(root: Path, modules: dict[str, str]) -> Path:
    for relative, text in modules.items():
        write(root / "modules" / relative, text)
    return root


def test_project_discovers_but_does_not_import_until_discovery(tmp_path):
    build_project(
        tmp_path,
        {
            "mytool.py": SINGLE_FILE,
            "webserver/__init__.py": PACKAGE_INIT,
            "_private.py": "VALUE = 1\n",
            "notes.txt": "ignored\n",
        },
    )

    with make_session() as session:
        project = session.load_project(tmp_path)

        names = sorted(path.stem for path in project.module_paths)
        assert names == ["mytool", "webserver"]
        assert "modules.mytool" not in sys.modules

        registered = session.discover_custom_modules()

        assert [entry.name for entry in registered] == ["mytool", "webserver"]
        assert "modules.mytool" in sys.modules


def test_modules_path_discovers_external_modules_and_keeps_project_init(tmp_path):
    root = tmp_path / "machine"
    write(root / "modules" / "__init__.py", "VALUE = 'project init'\n")
    write(root / "modules" / "local.py", 'from kitup import module\n\nmodule("local")\n')
    external = tmp_path / "external-modules"
    write(external / "mytool.py", SINGLE_FILE)
    write(external / "webserver" / "__init__.py", PACKAGE_INIT)
    write(external / "external.py", 'from kitup import module\n\nmodule("external")\n')

    with make_session() as session:
        project = session.load_project(root, modules_paths=[external])
        registered = session.discover_custom_modules()

        expected = ["external", "local", "mytool", "webserver"]
        assert sorted(path.stem for path in project.module_paths) == expected
        assert sorted(entry.name for entry in registered) == expected
        assert importlib.import_module("modules.mytool") is not None
        assert importlib.import_module("modules").VALUE == "project init"


def test_bundle_tasks_can_import_external_modules(tmp_path):
    external = tmp_path / "external-modules"
    write(external / "mytool.py", MYTOOL)
    root = tmp_path / "machine"
    write(root / "bundles" / "app" / "main.py", 'from kitup import bundle\n\nbundle("App")\n')
    write(root / "bundles" / "app" / "tasks.py", TASKS)

    with make_session() as session:
        project = session.load_project(root, modules_paths=[external])
        task = project.bundles[0].tasks[0]
        context = make_context(root, project=project)
        context.begin_task(task)
        task.func()

    assert (root / "out.txt").read_text(encoding="utf-8") == "hello\n"
    assert [call.action for call in context.calls] == ["files.file", "mytool.install"]


def test_external_package_modules_support_relative_imports(tmp_path):
    external = tmp_path / "external-modules"
    write(external / "webserver" / "__init__.py", PACKAGE_INIT)
    write(
        external / "webserver" / "nginx.py",
        """from ._helper import VALUE

from kitup.context import current_context
from kitup.results import CallResult


def install():
    ctx = current_context()
    return ctx.changed(CallResult(changed=True, summary=VALUE))
""",
    )
    write(external / "webserver" / "_helper.py", "VALUE = 'external helper'\n")
    root = tmp_path / "machine"
    root.mkdir()

    with make_session() as session:
        session.load_project(root, modules_paths=[external])
        session.discover_custom_modules()
        nginx = importlib.import_module("modules.webserver.nginx")
        task_context(root)

        assert nginx.install().summary == "external helper"


def test_project_requires_module_registration(tmp_path):
    build_project(tmp_path, {"mytool.py": "def install():\n    pass\n"})

    with make_session() as session, pytest.raises(ProjectError, match=r"must call module\(\.\.\.\)"):
        session.load_project(tmp_path)
        session.discover_custom_modules()


def test_project_allows_a_custom_module_name(tmp_path):
    build_project(
        tmp_path,
        {
            "mytool.py": """
from kitup import module
from kitup.context import current_context
from kitup.results import CallResult

module("other")


def install():
    ctx = current_context()
    return ctx.changed(CallResult(changed=True, summary="install"))
"""
        },
    )

    with make_session() as session:
        project = session.load_project(tmp_path)

        assert [path.stem for path in project.module_paths] == ["mytool"]
        session.discover_custom_modules()
        tool = importlib.import_module("modules.mytool")
        task_context(tmp_path)
        assert tool.install().action == "other.install"


def test_project_rejects_package_without_init(tmp_path):
    build_project(tmp_path, {"webserver/nginx.py": PACKAGE_MODULE})

    with make_session() as session, pytest.raises(ProjectError, match=r"missing __init__\.py"):
        session.load_project(tmp_path)


def test_project_rejects_module_file_shadowing_directory(tmp_path):
    build_project(tmp_path, {"mytool.py": SINGLE_FILE})
    write(tmp_path / "modules.py", "VALUE = 1\n")

    with make_session() as session, pytest.raises(ProjectError, match="shadows"):
        session.load_project(tmp_path)


def test_sequential_sessions_reload_modules_between_roots(tmp_path):
    first = build_project(
        tmp_path / "first",
        {"tool.py": 'from kitup import module\n\nmodule("tool")\n\n\ndef value():\n    return "first"\n'},
    )
    second = build_project(
        tmp_path / "second",
        {"tool.py": 'from kitup import module\n\nmodule("tool")\n\n\ndef value():\n    return "second"\n'},
    )

    with make_session() as session:
        session.load_project(first)
        session.discover_custom_modules()
        assert importlib.import_module("modules.tool").value() == "first"

    with make_session() as session:
        session.load_project(second)
        session.discover_custom_modules()
        assert importlib.import_module("modules.tool").value() == "second"


@pytest.fixture
def custom_project(tmp_path: Path) -> Path:
    build_project(tmp_path, {"mytool.py": MYTOOL})
    write(tmp_path / "bundles" / "app" / "main.py", 'from kitup import bundle\n\nbundle("App")\n')
    write(tmp_path / "bundles" / "app" / "tasks.py", TASKS)
    return tmp_path


def run_task(root: Path, *, dry_run: bool = False):
    with make_session() as session:
        project = session.load_project(root)
        task = project.bundles[0].tasks[0]
        context = make_context(root, project=project, dry_run=dry_run)
        context.begin_task(task)
        task.func()
        return context


def test_project_task_uses_custom_module_and_is_idempotent_and_dry_run_safe(custom_project):
    context = run_task(custom_project)

    assert (custom_project / "out.txt").read_text() == "hello\n"
    assert [call.action for call in context.calls] == ["files.file", "mytool.install"]

    context = run_task(custom_project)

    assert context.calls[0].action == "files.file"
    assert context.calls[0].changed is False

    dry_root = custom_project / "dry-run"
    dry_root.mkdir()
    write(dry_root / "modules" / "mytool.py", MYTOOL)
    write(dry_root / "bundles" / "app" / "main.py", 'from kitup import bundle\n\nbundle("App")\n')
    write(dry_root / "bundles" / "app" / "tasks.py", TASKS)

    context = run_task(dry_root, dry_run=True)

    assert not (dry_root / "out.txt").exists()
    assert context.calls[0].action == "files.file"
    assert context.calls[0].changed is True
