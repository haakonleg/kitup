"""Idempotent line editing for managed text files."""

import re
from dataclasses import dataclass
from pathlib import Path

from ...context import current_context
from ...errors import TaskFailed
from ...results import CallResult
from ...utils import file_actions
from ...utils.paths import expand_path
from ...utils.validation import State, require_bool, require_path, require_regex, require_single_line, require_state


@dataclass(slots=True, kw_only=True)
class LineResult(CallResult):
    """Result of ``files.line``."""

    path: str = ""


def line(
    path: str | Path, line: str, *, match: str | None = None, state: State = "present", sudo: bool = False
) -> LineResult:
    """Add, replace, or remove a line selected by an exact value or regex."""
    ctx = current_context()
    require_state(state, "line")
    require_path(path, "line path")
    require_single_line(line, "line")
    require_bool(sudo, "line sudo")
    pattern: re.Pattern[str] | None = None
    if match is not None:
        pattern = require_regex(match, "line match")

    target = expand_path(path, error=TaskFailed)
    snapshot = file_actions.read_snapshot(ctx, target, sudo=sudo)
    text = snapshot.text(target)
    lines = text.splitlines(keepends=True)

    if state == "present":
        index = _matching_line(lines, line, pattern)
        rendered = line + "\n"
        if index is None:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            new_lines = [*lines, rendered]
        elif lines[index].rstrip("\r\n") == line:
            new_lines = lines
        else:
            new_lines = list(lines)
            new_lines[index] = rendered
        summary = f"{'replace' if index is not None else 'append'} line in {target}"
        unchanged_summary = f"ensure line in {target}"
    else:
        summary = f"remove line from {target}"
        unchanged_summary = f"ensure line is absent from {target}"
        if snapshot.info is None:
            # Ensure-absent must not create a missing file.
            return ctx.changed(LineResult(changed=False, summary=unchanged_summary, path=str(target)))
        new_lines = [existing for existing in lines if not _line_matches(existing, line, pattern)]

    new_text = "".join(new_lines)
    outcome = file_actions.apply_text(
        ctx, target, new_text, snapshot=snapshot, summary=summary, unchanged_summary=unchanged_summary, sudo=sudo
    )
    return ctx.changed(LineResult(changed=outcome.changed, summary=outcome.summary, path=str(target)))


def _matching_line(lines: list[str], desired: str, match: re.Pattern[str] | None) -> int | None:
    for index, existing in enumerate(lines):
        if _line_matches(existing, desired, match):
            return index
    if match is not None:
        # A replaced line may no longer satisfy `match`; accept an exact copy so re-runs converge.
        for index, existing in enumerate(lines):
            if existing.rstrip("\r\n") == desired:
                return index
    return None


def _line_matches(existing: str, desired: str, match: re.Pattern[str] | None) -> bool:
    candidate = existing.rstrip("\r\n")
    if match is None:
        return candidate == desired
    return match.search(candidate) is not None
