"""Per-run bundle runtime state."""

from dataclasses import dataclass, field

from .errors import TaskFailed
from .registry import Bundle, SideEffect
from .results import Status, TaskResult


@dataclass(slots=True)
class BundleState:
    """Mutable state for one bundle during a single run.

    Side-effect queues are private; the methods below are their only
    mutation path.
    """

    bundle: Bundle
    results: dict[str, TaskResult] = field(default_factory=dict)
    _pending_effects: list[SideEffect] = field(default_factory=list)
    _deferred_effects: list[SideEffect] = field(default_factory=list)
    _executed_effects: set[SideEffect] = field(default_factory=set)
    _registered_effects: dict[str, SideEffect] = field(default_factory=dict)

    def record_result(self, task_id: str, result: TaskResult) -> None:
        """Store a task result under its task id."""
        self.results[task_id] = result

    def register_side_effect(self, effect: SideEffect) -> None:
        """Validate and queue a side effect raised by the current task."""
        func_name = effect.func.__name__
        if any(task.func.__name__ == func_name for task in self.bundle.tasks):
            raise TaskFailed(f"side effect function {func_name!r} collides with a task in bundle {self.bundle.id!r}")
        existing = self._registered_effects.get(func_name)
        if existing is not None and existing is not effect:
            raise TaskFailed(f"duplicate side effect function name in bundle {self.bundle.id!r}: {func_name}")
        self._registered_effects[func_name] = effect
        self._pending_effects.append(effect)

    def discard_pending_effects(self) -> None:
        """Drop effects queued but never dispatched, resetting between tasks."""
        self._pending_effects.clear()

    def dispatch_side_effects(self, status: Status) -> list[SideEffect]:
        """Return the immediate effects triggered by a task result.

        One-shot effects defer to bundle end; nothing runs unless the task changed.
        """
        pending, self._pending_effects = self._pending_effects, []
        if status is not Status.CHANGED:
            return []
        immediate = [effect for effect in pending if not effect.one_shot]
        self._deferred_effects.extend(effect for effect in pending if effect.one_shot)
        return immediate

    def drain_deferred_effects(self) -> list[SideEffect]:
        """Return and clear the deferred one-shot effects due at bundle end."""
        effects, self._deferred_effects = self._deferred_effects, []
        return effects

    def should_run(self, effect: SideEffect) -> bool:
        """Return whether ``effect`` may run: one-shot effects run at most once per bundle."""
        return not (effect.one_shot and effect in self._executed_effects)

    def mark_executed(self, effect: SideEffect, status: Status) -> None:
        """Mark a one-shot effect executed after an ok or changed result; skipped effects can retry."""
        if effect.one_shot and status in (Status.OK, Status.CHANGED):
            self._executed_effects.add(effect)


@dataclass(slots=True)
class RunState:
    """Runtime state for all bundles in one run."""

    bundles: dict[str, BundleState] = field(default_factory=dict)
    current: BundleState | None = None

    def for_bundle(self, bundle: Bundle) -> BundleState:
        """Return the state for ``bundle``, creating it on first use."""
        state = self.bundles.get(bundle.id)
        if state is None:
            state = BundleState(bundle)
            self.bundles[bundle.id] = state
        return state
