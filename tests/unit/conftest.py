"""Shared fixtures for the unit suite."""

import pytest

from kitup.context import set_current_context

from .helpers import cleanup_imported_trees, close_open_contexts


@pytest.fixture(autouse=True)
def clear_ambient_context():
    """Run each test without a task context."""
    set_current_context(None)
    yield
    set_current_context(None)


@pytest.fixture(autouse=True)
def cleanup_trees():
    """Drop arbitrary package trees imported by tests."""
    yield
    cleanup_imported_trees()


@pytest.fixture(autouse=True)
def clear_no_color(monkeypatch):
    """Ignore the ambient NO_COLOR so color output tests are deterministic."""
    monkeypatch.delenv("NO_COLOR", raising=False)


@pytest.fixture(autouse=True)
def cleanup_contexts():
    """Close task contexts created via ``make_context`` after each test."""
    yield
    close_open_contexts()
