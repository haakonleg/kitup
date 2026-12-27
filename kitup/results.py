"""Typed result and call-tracking data structures used by the runner."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from .registry import Task


@dataclass(slots=True, kw_only=True)
class CallResult:
    """Base result of a module call, also used directly for no-payload calls.

    ``changed`` and ``summary`` are required keyword-only fields. ``action``
    identifies the API method as ``"<module>.<method>"``; an empty action is a
    sentinel that :meth:`TaskContext.changed` fills from the calling frame.
    Subclasses declare their payload as typed dataclass fields with neutral
    defaults.
    """

    action: str = ""
    changed: bool
    summary: str

    def __post_init__(self) -> None:
        if not isinstance(self.action, str):
            raise TypeError("action must be a string")


@dataclass(slots=True, kw_only=True)
class UntypedCallResult(CallResult):
    """Result with an ad-hoc ``data`` payload for task code without a schema.

    Payload keys are accessed through ``data`` and have no per-key type hints.
    """

    data: dict[str, Any] = field(default_factory=dict)


def format_items(items: Iterable[str], *, sign: Literal["+", "-"]) -> str:
    """Format ``items`` as space-separated tokens prefixed with ``sign``."""
    return " ".join(f"{sign}{item}" for item in items)


class Status(StrEnum):
    """Final status of a task."""

    OK = "ok"
    CHANGED = "changed"
    SKIPPED = "skipped"
    FAILED = "failed"
    NOT_RUN = "not run"


@dataclass(slots=True)
class TaskResult:
    """Outcome and timing for one executed task."""

    task: Task
    status: Status
    calls: list[CallResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)
    detail: str = ""
    duration: float = 0.0
    error: BaseException | None = None
    value: Any = None

    @property
    def changed(self) -> bool:
        """Whether the task reported at least one change."""
        return self.status is Status.CHANGED

    @property
    def changes(self) -> list[CallResult]:
        """Return the calls that changed something."""
        return [call for call in self.calls if call.changed]

    @property
    def ok(self) -> bool:
        """Whether the task completed successfully."""
        return self.status in (Status.OK, Status.CHANGED)

    @property
    def skipped(self) -> bool:
        """Whether the task was skipped."""
        return self.status is Status.SKIPPED

    @property
    def failed(self) -> bool:
        """Whether the task failed."""
        return self.status is Status.FAILED


@dataclass(slots=True)
class RunSummary:
    """Aggregate counts for one run."""

    counts: dict[Status, int] = field(default_factory=dict)

    def add(self, status: Status, count: int = 1) -> None:
        """Add a count for the given status."""
        self.counts[status] = self.counts.get(status, 0) + count
