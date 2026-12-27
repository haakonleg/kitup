"""Tests for per-run bundle runtime state."""

import pytest

from kitup.errors import TaskFailed
from kitup.registry import Bundle, side_effect
from kitup.results import Status, TaskResult
from kitup.runtime import BundleState

from .helpers import add_task


def _state(bundle_id: str = "test") -> BundleState:
    return BundleState(Bundle(bundle_id))


def test_record_result_stores_under_task_id():
    bundle = Bundle("test")
    add_task(bundle, lambda: None, name="Check")
    task = bundle.tasks[0]
    state = BundleState(bundle)
    result = TaskResult(task=task, status=Status.OK)
    state.record_result(task.id, result)
    assert state.results == {task.id: result}


def test_register_side_effect_queues_and_rejects_duplicate_names():
    state = _state()

    def refresh():
        pass

    first = side_effect("Refresh")(refresh)
    second = side_effect("Refresh again")(refresh)
    state.register_side_effect(first)
    state.register_side_effect(first)
    with pytest.raises(TaskFailed, match="duplicate side effect function name in bundle 'test': refresh"):
        state.register_side_effect(second)


def test_register_side_effect_rejects_task_name_collisions():
    bundle = Bundle("test")

    def shared():
        pass

    add_task(bundle, shared, name="Shared")
    state = BundleState(bundle)
    with pytest.raises(TaskFailed, match="collides with a task in bundle 'test'"):
        state.register_side_effect(side_effect("Shared effect")(shared))


def test_dispatch_side_effects_discards_unless_the_task_changed():
    state = _state()

    def refresh():
        pass

    effect = side_effect("Refresh")(refresh)
    for status in (Status.OK, Status.SKIPPED, Status.FAILED):
        state.register_side_effect(effect)
        assert state.dispatch_side_effects(status) == []
        assert state.drain_deferred_effects() == []


def test_dispatch_side_effects_splits_immediate_and_deferred():
    state = _state()

    def refresh():
        pass

    def reload_config():
        pass

    deferred = side_effect("Refresh")(refresh)
    immediate = side_effect("Reload", one_shot=False)(reload_config)
    state.register_side_effect(deferred)
    state.register_side_effect(immediate)

    assert state.dispatch_side_effects(Status.CHANGED) == [immediate]
    assert state.dispatch_side_effects(Status.CHANGED) == []
    assert state.drain_deferred_effects() == [deferred]
    assert state.drain_deferred_effects() == []


def test_discard_pending_effects_drops_undrained_registrations():
    state = _state()

    def refresh():
        pass

    state.register_side_effect(side_effect("Refresh")(refresh))
    state.discard_pending_effects()
    assert state.dispatch_side_effects(Status.CHANGED) == []


def test_one_shot_effects_run_once_and_retry_after_a_skip():
    state = _state()

    def refresh():
        pass

    effect = side_effect("Refresh")(refresh)
    assert state.should_run(effect)
    state.mark_executed(effect, Status.SKIPPED)
    assert state.should_run(effect)
    state.mark_executed(effect, Status.OK)
    assert not state.should_run(effect)


def test_immediate_effects_are_never_deduplicated():
    state = _state()

    def reload_config():
        pass

    effect = side_effect("Reload", one_shot=False)(reload_config)
    state.mark_executed(effect, Status.OK)
    state.mark_executed(effect, Status.CHANGED)
    assert state.should_run(effect)
