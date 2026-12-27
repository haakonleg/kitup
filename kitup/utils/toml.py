"""Line-based TOML editing helpers shared by task modules.

Operate on :func:`split_lines` output without touching the filesystem. Edits
preserve unrelated lines and are re-parsed with ``tomllib`` before being
returned. Array-of-tables targets are rejected; :func:`apply_toml_key` wraps
the editors with file creation, dry-run, and privilege handling.
"""

import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

from ..context import TaskContext
from ..errors import TaskFailed
from . import file_actions
from .text import line_body
from .validation import has_control_characters, require_text

type TomlValue = str | bool | int | float | Sequence[str]
type NormalizedTomlValue = str | bool | int | float | list[str] | None
type _KeyAction = Literal["added", "replaced", "unchanged"]
# One TOML key or table name as components.
type _KeyParts = tuple[str, ...]

_BARE_KEY_RE: Final = re.compile(r"[A-Za-z0-9_-]+")
_KEY_PART: Final = r'(?:[A-Za-z0-9_-]+|"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\')'
_KEY_LINE_RE: Final = re.compile(rf"^\s*(?P<key>{_KEY_PART}(?:\s*\.\s*{_KEY_PART})*)\s*=")
_TABLE_HEADER_RE: Final = re.compile(r"^\[(?P<name>[^\]\n]+?)\]\s*(?:#.*)?$")
_AOT_HEADER_RE: Final = re.compile(r"^\[\[(?P<name>[^\]\n]+?)\]\]\s*(?:#.*)?$")


class _Header(NamedTuple):
    """One table header line: ``line_index``, table name components, and AoT flag."""

    line_index: int
    name: _KeyParts
    is_array: bool


class _Entry(NamedTuple):
    """One key/value entry: first line, end (just past the last line), table, key components, raw value."""

    line_index: int
    end: int
    table: _KeyParts | None
    key: _KeyParts
    value: str


class _ValueState(NamedTuple):
    """Scanner state while consuming a (possibly multi-line) value: bracket depth and quote."""

    depth: int
    quote: str | None


def split_lines(text: str) -> list[str]:
    r"""Split ``text`` on ``\n`` only, keeping line endings.

    Unlike ``str.splitlines``, Unicode line separators stay inside lines.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def newline_of(lines: list[str]) -> str:
    r"""Return the dominant line ending of ``lines``: ``"\r\n"`` or ``"\n"``."""
    if lines and sum(line.endswith("\r\n") for line in lines) * 2 >= len(lines):
        return "\r\n"
    return "\n"


def toml_string(value: str) -> str:
    """Render a TOML-compatible basic string."""
    # json.dumps escapes the C0 controls but not DEL (U+007F), which TOML forbids raw
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def toml_value(value: object) -> str:
    """Render a typed value (including string arrays) as TOML value text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        require_text(value, "toml value")
        return toml_string(value)
    if isinstance(value, Sequence):
        items = list(value)
        for item in items:
            if not isinstance(item, str):
                raise TaskFailed("toml array items must be strings")
            require_text(item, "toml array item")
        return "[" + ", ".join(toml_string(item) for item in items) + "]"
    if isinstance(value, Mapping):
        raise TaskFailed(f"unsupported toml value type: {type(value).__name__}")
    if isinstance(value, Iterable):
        raise TaskFailed("toml array value must be a sequence (list or tuple), not an unordered iterable")
    raise TaskFailed(f"unsupported toml value type: {type(value).__name__}")


def toml_key_parts(key: str, label: str = "toml key") -> tuple[str, ...]:
    """Validate TOML key text and return its components.

    ``tomllib`` decides validity; malformed key text raises ``TaskFailed``.
    """
    if not isinstance(key, str):
        raise TaskFailed(f"{label} must be a string")
    require_text(key, label)
    if has_control_characters(key):
        raise TaskFailed(f"{label} must not contain control characters")
    try:
        data = tomllib.loads(f"{key} = 0\n")
    except tomllib.TOMLDecodeError as exc:
        raise TaskFailed(f"{label} is not valid TOML key text: {key!r}") from exc
    parts: list[str] = []
    node: object = data
    while isinstance(node, dict):
        name, node = next(iter(node.items()))
        parts.append(name)
    if node != 0 or not parts:
        raise TaskFailed(f"{label} is not valid TOML key text: {key!r}")
    return tuple(parts)


def require_toml_key(key: str, label: str = "toml key") -> str:
    """Validate TOML key text and return its normalized form."""
    return _render_key(toml_key_parts(key, label))


def array_items(lines: list[str], table: str | None, key: str) -> list[str] | None:
    """Return the string items at ``table``/``key``, or ``None`` when absent.

    Raise ``TaskFailed`` when the entry is not an array of strings.
    """
    _, entries, resolved_table, resolved_key = _scan_resolved(lines, table, key)
    return _array_items(entries, resolved_table, resolved_key)


def _array_items(entries: list[_Entry], table: _KeyParts | None, key: _KeyParts) -> list[str] | None:
    """Return the array items for ``table``/``key`` from an existing scan."""
    entry = _find_entry(entries, table, key)
    if entry is None:
        return None
    return _parse_array(entry.value, key, table)


def set_key(lines: list[str], table: str | None, key: str, value_text: str) -> tuple[list[str], _KeyAction]:
    """Set ``key`` to ``value_text`` in ``table`` and return ``(lines, action)``.

    Keep an equal existing entry; otherwise replace the first match and drop
    duplicates, or insert at the end of the table. Dotted keys resolve against
    existing sub-table and dotted-key forms.
    """
    headers, entries, resolved_table, resolved_key = _scan_resolved(lines, table, key)
    return _set_key_scanned(lines, headers, entries, resolved_table, resolved_key, value_text)


def _set_key_scanned(
    lines: list[str],
    headers: list[_Header],
    entries: list[_Entry],
    table: _KeyParts | None,
    key: _KeyParts,
    value_text: str,
) -> tuple[list[str], _KeyAction]:
    """Set a key using an existing header and entry scan."""
    span = _table_span(lines, headers, table)
    matches = [entry for entry in entries if entry.table == table and entry.key == key]
    rendered = f"{_render_key(key)} = {value_text}{newline_of(lines)}"
    expected = _checked_value(value_text, key)
    if matches:
        first = matches[0]
        if len(matches) == 1 and _value_equals(first, value_text):
            return lines, "unchanged"
        drop = _entry_indices(matches)
        new_lines = [line for index, line in enumerate(lines) if index not in drop]
        # every dropped index is >= first.line_index, so the block lands exactly there
        new_lines[first.line_index : first.line_index] = [rendered]
        _validate_edit(new_lines, table, key, expected, present=True)
        return new_lines, "replaced"
    new_lines = _insert_block(lines, span, table, [rendered], newline_of(lines))
    _validate_edit(new_lines, table, key, expected, present=True)
    return new_lines, "added"


def remove_key(lines: list[str], table: str | None, key: str) -> list[str]:
    """Return ``lines`` without the ``key`` entry in ``table``, unchanged when absent."""
    headers, entries, resolved_table, resolved_key = _scan_resolved(lines, table, key)
    _table_span(lines, headers, resolved_table)  # rejects array-of-tables targets
    drop = _entry_indices(entry for entry in entries if entry.table == resolved_table and entry.key == resolved_key)
    if not drop:
        return lines
    new_lines = [line for index, line in enumerate(lines) if index not in drop]
    _validate_edit(new_lines, resolved_table, resolved_key, None, present=False)
    return new_lines


def remove_table(lines: list[str], table: str) -> list[str]:
    """Return ``lines`` without ``table``, unchanged when absent.

    Remove the header span, or top-level dotted keys that declare the table.
    Array-of-tables targets are rejected.
    """
    headers, entries = _scan(lines)
    parts = _parse_key_text(table)
    span = _table_span(lines, headers, parts)  # rejects array-of-tables targets
    new_lines: list[str]
    if span is not None:
        header = next(item for item in headers if item.name == parts and not item.is_array)
        start, end = header.line_index, span[1]
        new_lines = [line for index, line in enumerate(lines) if not start <= index < end]
    else:
        drop = _entry_indices(entry for entry in entries if entry.table is None and entry.key[: len(parts)] == parts)
        if not drop:
            return lines
        new_lines = [line for index, line in enumerate(lines) if index not in drop]
    _validate_table_absent(new_lines, parts)
    return new_lines


def set_array(lines: list[str], table: str | None, key: str, items: list[str]) -> tuple[list[str], _KeyAction]:
    """Set the string array at ``table``/``key`` to ``items``.

    Keep an equal existing entry; otherwise preserve its single- or multi-line
    style. Return ``(lines, action)``.
    """
    headers, entries, resolved_table, resolved_key = _scan_resolved(lines, table, key)
    return _set_array_scanned(lines, headers, entries, resolved_table, resolved_key, items)


def _set_array_scanned(
    lines: list[str],
    headers: list[_Header],
    entries: list[_Entry],
    table: _KeyParts | None,
    key: _KeyParts,
    items: list[str],
) -> tuple[list[str], _KeyAction]:
    """Set an array using an existing header and entry scan."""
    span = _table_span(lines, headers, table)
    entry = _find_entry(entries, table, key)
    nl = newline_of(lines)
    if entry is not None and _parse_array(entry.value, key, table) == items:
        return lines, "unchanged"
    rendered_items = [toml_string(item) for item in items]
    if entry is not None:
        block = _render_array_block(key, rendered_items, multiline=entry.end - entry.line_index > 1, nl=nl)
        new_lines = list(lines)
        new_lines[entry.line_index : entry.end] = block
        _validate_edit(new_lines, table, key, items, present=True)
        return new_lines, "replaced"
    block = _render_array_block(key, rendered_items, multiline=len(items) > 1, nl=nl)
    new_lines = _insert_block(lines, span, table, block, nl)
    _validate_edit(new_lines, table, key, items, present=True)
    return new_lines, "added"


@dataclass(frozen=True, slots=True)
class TomlOutcome:
    """Outcome and payload of a TOML edit before module result composition."""

    changed: bool
    summary: str
    path: str
    table: str | None
    key: str | None
    value: NormalizedTomlValue
    toml_action: str


def apply_toml_key(
    ctx: TaskContext,
    target: Path,
    *,
    table: str | None,
    key: str | None,
    value: TomlValue | None,
    sudo: bool,
    create: bool = True,
    rendered: str | None = None,
) -> TomlOutcome:
    """Apply one TOML edit to ``target`` and return the outcome.

    ``value=None`` removes ``key``, or the whole ``table`` when ``key`` is also
    ``None``. ``rendered`` avoids rendering twice. Sequence values keep an
    existing array's layout. Missing files are created unless ``create=False``.
    The caller composes and records its module result with ``ctx.changed``.
    """
    snapshot = file_actions.read_snapshot(ctx, target, sudo=sudo)
    exists = snapshot.info is not None
    if not create and not exists:
        raise TaskFailed(f"file does not exist and create=False: {target}")
    text = snapshot.text(target)
    lines = split_lines(text)
    where = f"[{table}] of {target}" if table is not None else str(target)
    stored: NormalizedTomlValue = list(value) if isinstance(value, Sequence) and not isinstance(value, str) else value

    new_lines: list[str]
    toml_action: str
    if value is not None:
        if key is None:
            raise TaskFailed("setting a toml value requires a key")
        value_text = rendered if rendered is not None else toml_value(value)
        if isinstance(value, Sequence) and not isinstance(value, str):
            new_lines, toml_action = _set_array_value(lines, table, key, list(value), value_text)
        else:
            new_lines, toml_action = set_key(lines, table, key, value_text)
        summary = f"set {key} in {where}"
        unchanged_summary = f"ensure {key} is {value_text} in {where}"
    elif key is not None:
        new_lines = remove_key(lines, table, key)
        toml_action = "removed"
        summary = f"remove {key} from {where}"
        unchanged_summary = f"ensure {key} is absent from {where}"
    elif table is not None:
        new_lines = remove_table(lines, table)
        toml_action = "removed"
        summary = f"remove table [{table}] from {target}"
        unchanged_summary = f"ensure table [{table}] is absent from {target}"
    else:
        raise TaskFailed("toml edit requires a key or a table")

    if new_lines == lines:
        # the editor made no change; never rewrite just to add a trailing newline
        return TomlOutcome(
            changed=False,
            summary=unchanged_summary,
            path=str(target),
            table=table,
            key=key,
            value=stored,
            toml_action="unchanged",
        )
    new_text = "".join(new_lines)
    if new_text and not new_text.endswith("\n"):
        new_text += newline_of(lines)
    if not exists:
        file_actions.ensure_parent(ctx, target, sudo=sudo)
    outcome = file_actions.apply_text(
        ctx,
        target,
        new_text,
        snapshot=snapshot,
        summary=summary,
        sudo=sudo,
    )
    return TomlOutcome(
        changed=outcome.changed,
        summary=outcome.summary,
        path=str(target),
        table=table,
        key=key,
        value=stored,
        toml_action=toml_action,
    )


def _set_array_value(
    lines: list[str], table: str | None, key: str, items: list[str], value_text: str
) -> tuple[list[str], _KeyAction]:
    """Set an array value, keeping an existing array entry's layout.

    A missing or non-array entry is written via :func:`set_key`.
    """
    headers, entries, resolved_table, resolved_key = _scan_resolved(lines, table, key)
    try:
        existing = _array_items(entries, resolved_table, resolved_key)
    except TaskFailed:
        existing = None  # a non-array entry is replaced wholesale
    if existing is None:
        return _set_key_scanned(lines, headers, entries, resolved_table, resolved_key, value_text)
    return _set_array_scanned(lines, headers, entries, resolved_table, resolved_key, items)


def _quote_run(text: str, index: int) -> int:
    """Return the length of the run of ``text[index]`` starting at ``index``."""
    char = text[index]
    end = index + 1
    while end < len(text) and text[end] == char:
        end += 1
    return end - index


def _scan_chunk(text: str, state: _ValueState) -> _ValueState:
    """Consume one line of a value, tracking bracket depth, strings, and comments."""
    depth, quote = state
    index = 0
    while index < len(text):
        if quote is not None:
            if quote in ('"', '"""') and text[index] == "\\":
                index += 2
                continue
            if text.startswith(quote, index):
                run = _quote_run(text, index)
                if len(quote) == 3 and run < 3:
                    # one or two quote chars inside a triple-quoted string are content
                    index += run
                    continue
                # a run of >= 3 quotes closes a triple-quoted string; any extra
                # quotes in the run are content (e.g. """say "hi"""")
                index += run if len(quote) == 3 else 1
                quote = None
                continue
            index += 1
            continue
        if text.startswith('"""', index):
            quote = '"""'
            index += 3
            continue
        if text.startswith("'''", index):
            quote = "'''"
            index += 3
            continue
        char = text[index]
        if char == '"':
            quote = '"'
        elif char == "'":
            quote = "'"
        elif char == "#":
            break  # comment: the rest of the line is not part of the value
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        index += 1
    return _ValueState(depth, quote)


def _scan(lines: list[str]) -> tuple[list[_Header], list[_Entry]]:
    """Classify ``lines`` into table headers and key/value entries.

    Values may span lines (arrays, inline tables, triple-quoted strings); the
    scanner consumes continuation lines so brackets in values are not headers.
    """
    headers: list[_Header] = []
    entries: list[_Entry] = []
    table: _KeyParts | None = None
    index = 0
    while index < len(lines):
        body = line_body(lines[index])
        stripped = body.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        aot = _AOT_HEADER_RE.match(stripped)
        if aot is not None:
            name = _parse_key_text(aot.group("name"))
            headers.append(_Header(index, name, is_array=True))
            table = name
            index += 1
            continue
        header = _TABLE_HEADER_RE.match(stripped)
        if header is not None:
            name = _parse_key_text(header.group("name"))
            headers.append(_Header(index, name, is_array=False))
            table = name
            index += 1
            continue
        key_match = _KEY_LINE_RE.match(body)
        if key_match is None:
            index += 1
            continue
        key = _parse_key_text(key_match.group("key"))
        state = _ValueState(0, None)
        parts: list[str] = []
        start = index
        while index < len(lines):
            chunk = body[key_match.end() :] if index == start else line_body(lines[index])
            parts.append(chunk)
            state = _scan_chunk(chunk, state)
            index += 1
            if state.depth == 0 and state.quote is None:
                break
        entries.append(_Entry(start, index, table, key, "\n".join(parts)))
    return headers, entries


def _find_entry(entries: list[_Entry], table: _KeyParts | None, key: _KeyParts) -> _Entry | None:
    """Return the first entry for ``table``/``key``."""
    return next((entry for entry in entries if entry.table == table and entry.key == key), None)


def _scan_resolved(
    lines: list[str], table: str | None, key: str
) -> tuple[list[_Header], list[_Entry], _KeyParts | None, _KeyParts]:
    """Scan ``lines`` and resolve a dotted ``key`` against existing sub-table and dotted-key forms."""
    headers, entries = _scan(lines)
    table_parts = None if table is None else _parse_key_text(table)
    resolved_table, resolved_key = _resolve_target(headers, entries, table_parts, _parse_key_text(key))
    return headers, entries, resolved_table, resolved_key


def _entry_indices(entries: Iterable[_Entry]) -> set[int]:
    """Return the line indices covered by the given entries (first line through end)."""
    return {index for entry in entries for index in range(entry.line_index, entry.end)}


def _table_span(lines: list[str], headers: list[_Header], table: _KeyParts | None) -> tuple[int, int] | None:
    """Return the body span ``(start, end)`` of ``table``, or ``None``.

    ``table=None`` selects the preamble; an array-of-tables header raises.
    """
    if table is None:
        first = headers[0].line_index if headers else len(lines)
        return (0, first)
    header = None
    for candidate in headers:
        if candidate.name == table:
            if candidate.is_array:
                raise TaskFailed(
                    f"array-of-tables [[{_render_key(table)}]] cannot be edited line-based; "
                    "edit the file with the files module instead"
                )
            header = candidate
    if header is None:
        return None
    end = next((item.line_index for item in headers if item.line_index > header.line_index), len(lines))
    return (header.line_index + 1, end)


def _insert_block(
    lines: list[str], span: tuple[int, int] | None, table: _KeyParts | None, block: list[str], nl: str
) -> list[str]:
    """Insert ``block`` at the end of the table span, creating the table when missing."""
    new_lines = list(lines)
    if span is None:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += nl
        if table is not None:
            new_lines.append(f"[{_render_key(table)}]{nl}")
        new_lines.extend(block)
        return new_lines
    start, end = span
    insert_at = start
    for index in range(start, end):
        body = line_body(lines[index]).strip()
        if body and not body.startswith("#"):
            insert_at = index + 1
    if insert_at > 0 and not new_lines[insert_at - 1].endswith("\n"):
        new_lines[insert_at - 1] += nl
    new_lines[insert_at:insert_at] = block
    return new_lines


def _render_array_block(key: _KeyParts, rendered_items: list[str], *, multiline: bool, nl: str) -> list[str]:
    """Render a ``key = [...]`` block, single-line or one item per line."""
    rendered_key = _render_key(key)
    if not rendered_items:
        return [f"{rendered_key} = []{nl}"]
    if not multiline:
        return [f"{rendered_key} = [{', '.join(rendered_items)}]{nl}"]
    block = [f"{rendered_key} = [{nl}"]
    block.extend(f"    {item},{nl}" for item in rendered_items)
    block.append(f"]{nl}")
    return block


def _parse_array(raw: str, key: _KeyParts, table: _KeyParts | None) -> list[str]:
    """Parse a raw TOML value that must be an array of strings."""
    try:
        parsed = _parse_value(raw)
    except tomllib.TOMLDecodeError as exc:
        raise TaskFailed(f"could not parse the value of {_where(key, table)}: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise TaskFailed(f"{_where(key, table)} is not an array of strings")
    return parsed


def _parse_value(raw: str) -> object:
    """Parse a raw TOML value (``key = <raw>`` form) with stdlib ``tomllib``."""
    return tomllib.loads(f"_ = {raw}\n")["_"]


def _value_equals(entry: _Entry, value_text: str) -> bool:
    """Return whether the entry's raw value parses equal to ``value_text``, type included.

    The type check keeps ``true`` distinct from ``1`` and ``1`` from ``1.0``.
    """
    try:
        left = _parse_value(entry.value)
        right = _parse_value(value_text)
    except tomllib.TOMLDecodeError:
        return False
    return type(left) is type(right) and left == right


def _resolve_target(
    headers: list[_Header], entries: list[_Entry], table: _KeyParts | None, key: _KeyParts
) -> tuple[_KeyParts | None, _KeyParts]:
    """Resolve ``key`` components against existing sub-tables and dotted keys.

    For example, ``pip.no-cache`` in ``tool.uv`` targets an existing
    ``[tool.uv.pip]`` table when present.
    """
    prefix = table if table is not None else ()
    names = {header.name for header in headers if not header.is_array}
    for length in range(len(key) - 1, 0, -1):
        candidate = (*prefix, *key[:length])
        if candidate in names:
            return candidate, key[length:]
    if (
        table is not None
        and table not in names
        and any(entry.table is None and entry.key[: len(table)] == table for entry in entries)
    ):
        return None, (*prefix, *key)
    return table, key


def _checked_value(value_text: str, key: _KeyParts) -> object:
    """Parse rendered ``value_text`` for post-edit validation."""
    try:
        return _parse_value(value_text)
    except tomllib.TOMLDecodeError as exc:
        raise TaskFailed(f"invalid rendered value for {_render_key(key)!r}: {exc}") from exc


def _load_edit(new_lines: list[str], target: str) -> dict[str, Any]:
    """Parse an edited document, raising ``TaskFailed`` when it is invalid TOML."""
    try:
        return tomllib.loads("".join(new_lines))
    except tomllib.TOMLDecodeError as exc:
        raise TaskFailed(f"refusing to write invalid TOML ({exc}): the edit target was {target}") from exc


def _navigate(data: object, parts: _KeyParts) -> tuple[bool, object]:
    """Walk ``parts`` through nested tables and return ``(found, node)``."""
    node = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _where(key: _KeyParts, table: _KeyParts | None) -> str:
    """Describe a key target for error messages."""
    return f"{_render_key(key)!r} in table {_show_table(table)!r}"


def _validate_edit(
    new_lines: list[str], table: _KeyParts | None, key: _KeyParts, expected: object, *, present: bool
) -> None:
    """Assert that an edited document parses and holds ``key`` as expected.

    A line-based edit that would produce invalid TOML raises instead of writing.
    """
    where = _where(key, table)
    data = _load_edit(new_lines, f"{_show_table(table)}.{_render_key(key)}")
    found, node = _navigate(data, (*(table if table is not None else ()), *key))
    if not found:
        if present:
            raise TaskFailed(f"internal error: {where} is missing from the edited TOML")
        return
    if not present:
        raise TaskFailed(f"internal error: {where} is still present after removal")
    if type(node) is not type(expected) or node != expected:
        raise TaskFailed(f"internal error: {where} was written as {node!r}, expected {expected!r}")


def _validate_table_absent(new_lines: list[str], table: _KeyParts) -> None:
    """Assert that an edited document parses and no longer holds ``table``."""
    data = _load_edit(new_lines, f"[{_render_key(table)}]")
    found, _ = _navigate(data, table)
    if found:
        raise TaskFailed(f"internal error: table [{_render_key(table)}] is still present after removal")


def _unquote_part(part: str) -> str:
    """Return one key part without its surrounding quotes, when quoted."""
    if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'":
        if part[0] == '"':
            try:
                decoded = json.loads(part)
            except json.JSONDecodeError:
                return part[1:-1]
            return decoded if isinstance(decoded, str) else part[1:-1]
        return part[1:-1]
    return part


def _parse_key_text(text: str) -> _KeyParts:
    """Parse TOML key text into components.

    Backslash escapes inside basic strings do not close the quote.
    """
    parts: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            buffer.append(char)
            if quote == '"' and char == "\\" and index + 1 < len(text):
                buffer.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            buffer.append(char)
        elif char == ".":
            parts.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
        index += 1
    parts.append("".join(buffer))
    return tuple(_unquote_part(part.strip()) for part in parts)


def _render_key(parts: _KeyParts) -> str:
    """Render key components as TOML key text, quoting parts that are not bare."""
    return ".".join(part if _BARE_KEY_RE.fullmatch(part) else toml_string(part) for part in parts)


def _show_table(table: _KeyParts | None) -> str | None:
    """Render a table for messages, keeping ``None`` for the top level."""
    return None if table is None else _render_key(table)
