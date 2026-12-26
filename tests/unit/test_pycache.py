"""Tests for relocating and disabling bytecode caches for project code."""

import sys
from pathlib import Path

from kitup import cli
from kitup._utils import importer
from kitup.variables import load_vars

from ..helpers import make_project
from .helpers import make_session


def build_project(root: Path) -> Path:
    """Create a project with a bundle, a var file, and a custom module."""
    return make_project(
        root,
        vars="VALUE = 1\n",
        bundles={"base": "from kitup import task\n\n@task\ndef run():\n    pass\n"},
        modules={"mytool.py": 'from kitup import module\n\nmodule("mytool")\n'},
    )


def load_everything(session, root: Path) -> None:
    """Load bundles, vars, and custom modules from ``root`` within ``session``."""
    project = session.load_project(root)
    load_vars(project.var_paths)
    session.discover_custom_modules()


def test_project_imports_and_cli_write_cache_or_disable_it(tmp_path, monkeypatch):
    root = build_project(tmp_path / "proj")
    cache = tmp_path / "cache"
    monkeypatch.setattr(importer, "default_pycache_prefix", lambda: cache)

    with make_session(no_pycache=False) as session:
        load_everything(session, root)

    assert not list(root.rglob("__pycache__"))
    assert list(cache.rglob("*.pyc"))

    disabled_root = build_project(tmp_path / "disabled")
    disabled_cache = tmp_path / "disabled-cache"
    monkeypatch.setattr(importer, "default_pycache_prefix", lambda: disabled_cache)

    with make_session(no_pycache=True) as session:
        load_everything(session, disabled_root)

    assert not list(disabled_root.rglob("__pycache__"))
    assert not list(disabled_cache.rglob("*.pyc"))

    cli_root = build_project(tmp_path / "cli")
    cli_cache = tmp_path / "default-cache"
    monkeypatch.setattr(importer, "default_pycache_prefix", lambda: cli_cache)

    code = cli.main(["check", str(cli_root), "--no-color"])

    assert code == 0
    assert not list(cli_root.rglob("__pycache__"))
    assert list(cli_cache.rglob("*.pyc"))


def test_context_restores_previous_sys_settings(tmp_path, monkeypatch):
    prefix = tmp_path / "cache"
    monkeypatch.setattr(importer, "default_pycache_prefix", lambda: prefix)
    monkeypatch.setattr(sys, "pycache_prefix", "/sentinel/prefix")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)

    with make_session(no_pycache=False) as session, session._importer.project_bytecode_cache():
        assert sys.pycache_prefix == str(prefix)
        with session._importer.project_bytecode_cache():
            assert sys.pycache_prefix == str(prefix)
        assert sys.pycache_prefix == str(prefix)

    assert sys.pycache_prefix == "/sentinel/prefix"
    assert sys.dont_write_bytecode is False

    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)

    with make_session(no_pycache=True) as session, session._importer.project_bytecode_cache():
        assert sys.dont_write_bytecode is True
        assert sys.pycache_prefix is None

    assert sys.dont_write_bytecode is False


def test_default_prefix_honors_absolute_and_ignores_relative_xdg_cache_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    assert importer.default_pycache_prefix() == tmp_path / "kitup" / "pycache"

    monkeypatch.setenv("XDG_CACHE_HOME", "relative/path")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert importer.default_pycache_prefix() == tmp_path / ".cache" / "kitup" / "pycache"
