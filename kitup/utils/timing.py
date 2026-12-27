"""Timing helpers for recorded calls."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(slots=True)
class Timing:
    """UTC boundaries and elapsed seconds for an operation."""

    start: datetime
    end: datetime | None = None
    duration: float = 0.0

    @property
    def start_iso(self) -> str:
        """Return the start time as an ISO 8601 string."""
        return self.start.isoformat()

    @property
    def end_iso(self) -> str:
        """Return the end time as an ISO 8601 string after timing completes."""
        if self.end is None:
            raise RuntimeError("timing is not complete")
        return self.end.isoformat()


@contextmanager
def timed() -> Iterator[Timing]:
    """Measure UTC boundaries and monotonic elapsed time for a block."""
    timing = Timing(start=datetime.now(UTC))
    clock = time.monotonic()
    try:
        yield timing
    finally:
        timing.end = datetime.now(UTC)
        timing.duration = time.monotonic() - clock
