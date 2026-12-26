"""Tests for the language-neutral locale helper."""

import pytest

from kitup._utils.locale import parsable_env, parsable_locale
from kitup.errors import TaskFailed

from .helpers import FakeCommandRunner, completed, make_context


def test_prefers_first_available_in_preference_order(tmp_path):
    command = FakeCommandRunner()
    command.locale_available = ["POSIX", "C", "en_US.utf8", "C.utf8"]
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C.utf8"


def test_plain_c_beats_posix(tmp_path):
    command = FakeCommandRunner()
    command.locale_available = ["POSIX", "C"]
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C"


@pytest.mark.parametrize("returncode", [1, 127], ids=["nonzero-exit", "missing-binary"])
def test_falls_back_to_c_on_probe_failure(tmp_path, returncode):
    command = FakeCommandRunner()
    command.locale_returncode = returncode
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C"


def test_falls_back_to_c_on_empty_output(tmp_path):
    command = FakeCommandRunner()
    command.locale_available = []
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C"


def test_falls_back_to_c_when_no_preference_matches(tmp_path):
    command = FakeCommandRunner()
    command.locale_available = ["de_DE.utf8", "fr_FR.utf8"]
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C"


def test_falls_back_to_c_when_probe_raises(tmp_path, monkeypatch):
    ctx = make_context(tmp_path)

    def fail_probe(*argv: str, **kwargs: object) -> None:
        raise TaskFailed("probe failed")

    monkeypatch.setattr(ctx, "probe", fail_probe)
    assert parsable_locale(ctx) == "C"


def test_locale_probe_is_memoized(tmp_path):
    command = FakeCommandRunner()
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C.utf8"
    assert parsable_locale(ctx) == "C.utf8"
    parsable_env(ctx)
    assert command.locale_probes == 1


def test_parsable_env_sets_all_gettext_keys(tmp_path):
    ctx = make_context(tmp_path)
    assert parsable_env(ctx) == {
        "LC_ALL": "C.utf8",
        "LC_MESSAGES": "C.utf8",
        "LANGUAGE": "C.utf8",
        "LANG": "C.utf8",
    }


def test_parsable_env_preserves_unrelated_keys_and_overrides_locale_keys(tmp_path):
    ctx = make_context(tmp_path)
    env = parsable_env(ctx, env={"GSETTINGS_BACKEND": "memory", "LC_ALL": "de_DE.utf8"})
    assert env["GSETTINGS_BACKEND"] == "memory"
    assert env["LC_ALL"] == "C.utf8"
    assert env["LANGUAGE"] == "C.utf8"


def test_parsable_env_uses_fallback_locale(tmp_path):
    command = FakeCommandRunner()
    command.locale_returncode = 1
    ctx = make_context(tmp_path, command=command)
    assert parsable_env(ctx)["LC_ALL"] == "C"


def test_scripted_locale_probe_when_auto_answer_disabled(tmp_path):
    command = FakeCommandRunner()
    command.locale_available = None
    command.responses = [lambda argv: completed(argv, 0, "C\nPOSIX\n", "")]
    ctx = make_context(tmp_path, command=command)
    assert parsable_locale(ctx) == "C"
    assert command.calls[0][0] == ["locale", "-a"]
