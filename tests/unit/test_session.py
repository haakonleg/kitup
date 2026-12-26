"""Tests for the project-scoped import Session lifecycle."""

import json
import subprocess
import sys
import threading

import pytest

from kitup._utils.importer import TASK_PREFIX, VAR_PREFIX, load_task_module, load_var_module
from kitup.errors import ProjectError, VarsError
from kitup.modules import discover_builtin_modules
from kitup.registry import action_prefix, registered_modules
from kitup.variables import load_vars

from ..helpers import make_project, write
from .helpers import make_session

TASK_SOURCE = "from kitup import task\n\n@task\ndef run():\n    pass\n"
MODULE_SOURCE = 'from kitup import module\n\nmodule("mytool")\n'


def _owned_names() -> set[str]:
    """Return sys.modules keys under session-owned prefixes."""
    roots = {"bundles", "modules", "vars"}
    return {name for name in sys.modules if name.split(".")[0] in roots or name.startswith((TASK_PREFIX, VAR_PREFIX))}


def test_clean_close_removes_owned_names_and_path_entry(tmp_path):
    root = make_project(
        tmp_path,
        bundles={"base": TASK_SOURCE},
        vars="VALUE = 1\n",
        modules={"mytool.py": MODULE_SOURCE},
    )
    path_before = list(sys.path)

    with make_session() as session:
        project = session.load_project(root)
        load_vars(project.var_paths)
        session.discover_custom_modules()
        assert _owned_names()

    assert _owned_names() == set()
    assert sys.path == path_before


def test_clean_close_derived_registrations_disappear_builtins_persist(tmp_path):
    discover_builtin_modules()
    builtin_count = len(registered_modules("kitup.modules"))
    assert builtin_count > 0

    root = make_project(tmp_path, modules={"mytool.py": MODULE_SOURCE})

    with make_session() as session:
        session.load_project(root)
        session.discover_custom_modules()
        assert action_prefix("modules.mytool") == "mytool"
        assert any(entry.name == "mytool" for entry in registered_modules("modules"))

    assert action_prefix("modules.mytool") is None
    assert registered_modules("modules") == ()
    # Built-in registrations persist because kitup.modules.* is never purged.
    assert len(registered_modules("kitup.modules")) == builtin_count


def test_load_failure_cleans_up_and_releases_slot(tmp_path):
    root = make_project(
        tmp_path,
        bundles={"base": {"main.py": "raise RuntimeError('boom')\n", "tasks.py": TASK_SOURCE}},
    )

    with make_session() as session, pytest.raises(ProjectError, match="failed to import bundle"):
        session.load_project(root)

    assert _owned_names() == set()
    # A subsequent session opens without error, proving no slot leak.
    with make_session() as session:
        session.load_project(make_project(tmp_path / "ok", bundles={"base": TASK_SOURCE}))


def test_open_failure_releases_slot(tmp_path):
    sys.modules["modules"] = object()  # type: ignore[assignment]
    try:
        with pytest.raises(ProjectError, match=r"already exists in sys\.modules"), make_session():
            pass
    finally:
        sys.modules.pop("modules", None)

    # The failed open released the slot; a new session opens fine.
    with make_session() as session:
        session.load_project(make_project(tmp_path, bundles={"base": TASK_SOURCE}))


def test_sequential_sessions_no_cross_contamination(tmp_path):
    first_root = make_project(
        tmp_path / "first",
        bundles={"base": {"main.py": "from kitup import bundle\n\nbundle('First')\n", "tasks.py": TASK_SOURCE}},
    )
    second_root = make_project(
        tmp_path / "second",
        bundles={"base": {"main.py": "from kitup import bundle\n\nbundle('Second')\n", "tasks.py": TASK_SOURCE}},
    )

    with make_session() as session:
        first = session.load_project(first_root)
        assert first.bundles[0].name == "First"

    with make_session() as session:
        second = session.load_project(second_root)
        assert second.bundles[0].name == "Second"

    assert _owned_names() == set()


def test_concurrent_session_conflict_fails_fast(tmp_path):
    root = make_project(tmp_path, bundles={"base": TASK_SOURCE})
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def open_second() -> None:
        barrier.wait()
        try:
            with make_session():
                pass
        except ProjectError as exc:
            errors.append(exc)

    with make_session() as session:
        session.load_project(root)
        thread = threading.Thread(target=open_second)
        thread.start()
        barrier.wait()
        thread.join(timeout=5)

    assert len(errors) == 1
    assert "another session is active" in str(errors[0])

    # After close, a new session opens fine.
    with make_session():
        pass


def test_nested_session_conflict_fails_fast(tmp_path):
    with make_session(), pytest.raises(ProjectError, match="another session is active"), make_session():
        pass


def test_double_load_rejected(tmp_path):
    root = make_project(tmp_path, bundles={"base": TASK_SOURCE})

    with make_session() as session:
        session.load_project(root)
        with pytest.raises(ProjectError, match="already loaded"):
            session.load_project(root)
        with pytest.raises(ProjectError, match="already loaded"):
            session.load_project_modules(root)


def test_preexisting_owned_names_fail_fast(tmp_path):
    for name in ("bundles", "modules", "vars", f"{TASK_PREFIX}pkg_0", f"{VAR_PREFIX}pkg_0"):
        sys.modules[name] = object()  # type: ignore[assignment]
        try:
            with pytest.raises(ProjectError, match=f"{name!r} already exists"), make_session():
                pass
        finally:
            sys.modules.pop(name, None)


def test_importer_functions_require_active_session(tmp_path):
    task_file = tmp_path / "tasks.py"
    write(task_file, TASK_SOURCE)
    var_file = tmp_path / "vars.py"
    write(var_file, "VALUE = 1\n")

    with pytest.raises(ProjectError, match="no active session"):
        load_task_module(task_file)
    with pytest.raises(ProjectError, match="no active session"):
        load_var_module(var_file)
    # load_vars wraps the importer error in VarsError.
    with pytest.raises(VarsError, match="no active session"):
        load_vars([var_file])


def test_new_session_yields_fresh_module_objects(tmp_path):
    task_file = tmp_path / "tasks.py"
    write(task_file, TASK_SOURCE)

    with make_session():
        first = load_task_module(task_file)
    with make_session():
        second = load_task_module(task_file)

    assert first is not second


def test_reopened_session_yields_fresh_module_objects(tmp_path):
    """A closed-then-reopened Session must not return stale cached modules."""
    task_file = tmp_path / "tasks.py"
    write(task_file, TASK_SOURCE)

    session = make_session()
    with session:
        first = load_task_module(task_file)
    with session:
        second = load_task_module(task_file)

    assert first is not second


def test_third_party_imports_and_path_additions_survive_close(tmp_path):
    root = make_project(tmp_path, bundles={"base": TASK_SOURCE})
    marker = tmp_path / "marker"
    marker.mkdir()

    with make_session() as session:
        session.load_project(root)
        sys.path.insert(0, str(marker))
        assert "json" in sys.modules or json is not None

    assert str(marker) in sys.path
    assert "json" in sys.modules
    sys.path.remove(str(marker))


def test_discover_custom_modules_requires_loaded_project(tmp_path):
    with make_session() as session, pytest.raises(ProjectError, match="no project loaded"):
        session.discover_custom_modules()


def test_session_not_open_errors(tmp_path):
    session = make_session()
    with pytest.raises(ProjectError, match="not open"):
        session.load_project(tmp_path)
    with pytest.raises(ProjectError, match="not open"):
        session.discover_custom_modules()


def test_import_smoke(tmp_path):
    """Fresh interpreters import the package, session, and CLI cleanly."""
    for module_name in ("kitup", "kitup.session", "kitup.cli"):
        result = subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            capture_output=True,
            check=False,
            text=True,
            cwd=tmp_path,
        )
        assert result.returncode == 0, f"import {module_name} failed: {result.stderr}"
