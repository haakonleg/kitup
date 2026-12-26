"""Sequential, fail-fast task execution."""

import inspect
import time
import traceback
from collections.abc import Callable, Sequence
from typing import Any

from .context import TaskContext, reset_current_context, set_current_context
from .errors import PrivilegeError, SkipTask, TaskFailed
from .output import Output, bundle_label
from .registry import Bundle, Condition, SideEffect, Task, TaskSpec
from .resolver import BundlePlan
from .results import RunSummary, Status, TaskResult
from .runtime import BundleState


class Runner:
    """Execute a resolved plan, aborting on the first failed task."""

    def __init__(
        self,
        plan: BundlePlan,
        context: TaskContext,
        output: Output,
        *,
        tags: frozenset[str] | None = None,
        skip_tags: frozenset[str] | None = None,
    ) -> None:
        self.plan = plan
        self.context = context
        self.output = output
        self.tags = tags
        self.skip_tags = skip_tags
        self._summary = RunSummary()

    def run(self) -> int:
        """Execute the plan and return the process exit code."""
        start = time.monotonic()
        selected = [(bundle, self._select(bundle.tasks)) for bundle in self.plan.bundles]
        self.output.fit_task_names(task.name for _, tasks in selected for task in tasks)
        total = sum(len(tasks) for _, tasks in selected)
        completed = 0

        try:
            for bundle, tasks in selected:
                if not tasks:
                    continue
                bundle_start = time.monotonic()
                bundle_summary = RunSummary()
                self.output.bundle_header(bundle_label(bundle))
                state = self.context.run_state.for_bundle(bundle)

                for task in tasks:
                    progress = (completed + 1, total)
                    self.output.task_start(task.name, progress=progress)
                    try:
                        result = self._run_task(task)
                    finally:
                        self.output.task_stop()
                    completed += 1
                    self._summary.add(result.status)
                    bundle_summary.add(result.status)
                    self.output.task(result, progress=progress)

                    pending = self.context.take_side_effects()
                    if result.status is Status.CHANGED:
                        immediate = [effect for effect in pending if not effect.one_shot]
                        if immediate:
                            code = self._run_side_effects(
                                state,
                                immediate,
                                start=start,
                                total=total,
                                completed=completed,
                                bundle_summary=bundle_summary,
                            )
                            if code:
                                return code
                        state.deferred_effects.extend(effect for effect in pending if effect.one_shot)

                    if result.status is Status.FAILED:
                        self.output.failure(result)
                        return self._abort(task.name, start, total, completed)

                if state.deferred_effects:
                    code = self._run_side_effects(
                        state,
                        state.deferred_effects,
                        start=start,
                        total=total,
                        completed=completed,
                        bundle_summary=bundle_summary,
                    )
                    if code:
                        return code
                    state.deferred_effects.clear()
                self.output.bundle_rollup(bundle.id, bundle_summary.counts, time.monotonic() - bundle_start)
        except KeyboardInterrupt:
            not_run = total - completed
            self._finish(start, not_run)
            self.output.interrupted(not_run)
            return 130
        finally:
            self.context.finish_run()

        self._finish(start)
        return 0

    def _finish(self, start: float, not_run: int = 0) -> None:
        if not_run:
            self._summary.add(Status.NOT_RUN, not_run)
        self.output.summary(self._summary.counts, time.monotonic() - start)

    def _abort(self, name: str, start: float, total: int, completed: int) -> int:
        not_run = total - completed
        self._finish(start, not_run)
        self.output.aborted(name, not_run)
        return 1

    def _select(self, tasks: Sequence[Task]) -> list[Task]:
        selected: list[Task] = []
        for task in tasks:
            if self.tags is not None and not (task.tags & self.tags):
                continue
            if self.skip_tags is not None and task.tags & self.skip_tags:
                continue
            selected.append(task)
        return selected

    def _run_side_effects(
        self,
        state: BundleState,
        side_effects: list[SideEffect],
        *,
        start: float,
        total: int,
        completed: int,
        bundle_summary: RunSummary,
    ) -> int:
        self.output.fit_task_names(side_effect.name for side_effect in side_effects)
        progress = (completed, total)

        for side_effect in side_effects:
            if side_effect.one_shot and side_effect in state.executed_effects:
                continue

            task = _side_effect_task(state.bundle, side_effect)

            self.output.task_start(side_effect.name, side_effect=True, progress=progress)
            try:
                result = self._run_task(task, is_side_effect=True)
            finally:
                self.output.task_stop()

            self._summary.add(result.status)
            bundle_summary.add(result.status)
            self.output.task(result, side_effect=True, progress=progress)

            if result.status is Status.FAILED:
                self.output.failure(result)
                return self._abort(side_effect.name, start, total, completed)

            if side_effect.one_shot and result.status in (Status.OK, Status.CHANGED):
                state.executed_effects.add(side_effect)

        return 0

    def _evaluate_when(self, when: Condition | Callable[[], bool]) -> tuple[bool, str]:
        """Evaluate a ``when`` condition and return its result and skip message."""
        target = inspect.unwrap(when)
        if isinstance(target, Condition):
            # Key by predicate and bundle identity: ctx.vars is bundle-scoped,
            # so wrappers around the same predicate share one result per bundle.
            bundle_id = self.context.bundle.id
            return self.context.memo(f"when:{id(target.predicate)}:{bundle_id}", target), target.message
        return when(), ""

    def _run_task(self, task: Task, *, is_side_effect: bool = False) -> TaskResult:
        self.context.begin_task(task, is_side_effect=is_side_effect)
        status = Status.OK
        detail = ""
        error: BaseException | None = None
        value: Any = None

        token = set_current_context(self.context)
        try:
            when = task.spec.when
            if when is not None:
                holds, message = self._evaluate_when(when)
                if not holds:
                    raise SkipTask(message)
            value = task.func()
        except SkipTask as exc:
            status = Status.SKIPPED
            detail = exc.reason
            error = exc
        except (TaskFailed, PrivilegeError) as exc:
            status = Status.FAILED
            detail = str(exc)
            error = exc
        except Exception as exc:  # noqa: BLE001 - tasks may raise anything
            if self.context.verbose:
                traceback.print_exc()
            status = Status.FAILED
            detail = f"{type(exc).__name__}: {exc}"
            error = exc
        finally:
            reset_current_context(token)

        calls = self.context.calls
        notes = [] if status is Status.SKIPPED else self.context.notes
        if status is Status.OK and any(call.changed for call in calls):
            status = Status.CHANGED

        result = TaskResult(
            task=task,
            status=status,
            calls=calls,
            notes=notes,
            warnings=self.context.warnings,
            diffs=self.context.diffs,
            detail=detail,
            duration=self.output.task_elapsed,
            error=error,
            value=value,
        )
        self.context.store_result(task, result)
        return result


def _side_effect_task(bundle: Bundle, side_effect: SideEffect) -> Task:
    """Wrap a side effect as a synthetic task owned by the registering bundle."""
    return Task(
        spec=TaskSpec(
            func=side_effect.func,
            name=side_effect.name,
            tags=frozenset(),
            description=side_effect.description,
            declared_in=None,
            order=0,
            when=side_effect.when,
        ),
        bundle=bundle,
        bundle_path=bundle.path,
    )
