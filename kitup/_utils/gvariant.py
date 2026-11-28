"""Shared GVariant value handling for gsettings and dconf."""

import ast
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Final, Never

from ..context import TaskContext
from ..errors import TaskFailed
from .validation import require_encodable, require_text

MISSING: Final[object] = object()

_STRING_ESCAPES: Final[tuple[tuple[str, str], ...]] = (
    ("\\", "\\\\"),
    ("'", "\\'"),
    ("\a", "\\a"),
    ("\b", "\\b"),
    ("\f", "\\f"),
    ("\n", "\\n"),
    ("\r", "\\r"),
    ("\t", "\\t"),
    ("\v", "\\v"),
)

_NAMED_ANNOTATIONS: Final = frozenset(
    {
        "boolean",
        "byte",
        "double",
        "handle",
        "int16",
        "int32",
        "int64",
        "objectpath",
        "signature",
        "string",
        "uint16",
        "uint32",
        "uint64",
    }
)
_LITERALS: Final[dict[str, Any]] = {"true": True, "false": False, "nothing": None}
_SPACES: Final = " \t\r\n"
_ANNOTATION_RE: Final = re.compile(r"(?:@\S+|\w+)(?=\s)")
_DELIMITERS: Final = ",]}):"
_NUMBER: Final = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|inf|nan)")


@dataclass(slots=True, frozen=True)
class Variant:
    """Verbatim GVariant text used where Python values cannot express a type."""

    text: str


def variant(text: str, label: str) -> Variant:
    """Wrap verbatim GVariant text after validating it can cross argv."""
    require_text(text, f"{label} variant text")
    require_text_value(text, f"{label} variant text")
    return Variant(text)


def format_value(value: Any, *, label: str) -> str:
    """Return the GVariant text for a Python value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Variant):
        return value.text
    if value is None:
        return "nothing"
    if isinstance(value, str):
        require_text_value(value, f"{label} value")
        return f"'{_escape_string(value)}'"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, bytes):
        return _format_bytes(value)
    if isinstance(value, dict):
        items = (
            f"{format_value(item_key, label=label)}: {format_value(item_value, label=label)}"
            for item_key, item_value in value.items()
        )
        return "{" + ", ".join(items) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(format_value(item, label=label) for item in value) + "]"
    if isinstance(value, tuple):
        if len(value) == 1:
            return f"({format_value(value[0], label=label)},)"
        return "(" + ", ".join(format_value(item, label=label) for item in value) + ")"
    raise TaskFailed(
        f"unsupported {label} value type: {type(value).__name__}; use {label}.variant() for verbatim GVariant text"
    )


def parse_value(text: str, *, label: str) -> Any:
    """Parse canonical GVariant text into a Python value.

    Inverts :func:`format_value` for the text that ``gsettings get`` and
    ``dconf read`` print, including type annotations such as ``uint32 5`` and
    ``@as []``. Text outside that grammar raises ``TaskFailed``.
    """
    require_text(text, f"{label} value")
    parser = _Parser(text, label=label)
    _, value = parser.parse_annotated()
    parser.skip_space()
    if not parser.at_end():
        parser.fail(f"unexpected trailing text {parser.rest()!r}")
    return value


def require_text_value(value: str, label: str) -> None:
    """Reject text that cannot cross argv as UTF-8 without being truncated."""
    require_encodable(value, label)
    if "\x00" in value:
        raise TaskFailed(f"{label} must not contain NUL characters")


def require_user_session(ctx: TaskContext, name: str) -> None:
    """Reject running a user-session tool as root."""
    if ctx.sudo.is_root:
        raise TaskFailed(f"{name} must run as the target user, not root")


def detail(result: subprocess.CompletedProcess[str]) -> str:
    """Return the most useful captured output for a failed command."""
    return result.stderr.strip() or result.stdout.strip() or "key unavailable"


def _escape_string(value: str) -> str:
    """Escape a Python string for a single-quoted GVariant string."""
    # Escape the backslash first so later replacements are not doubled.
    for literal, escaped in _STRING_ESCAPES:
        value = value.replace(literal, escaped)
    return value


def _format_bytes(value: bytes) -> str:
    """Format bytes as a bytestring when possible, otherwise as a byte array."""
    # A GVariant bytestring always ends in NUL, so it can only represent bytes
    # with a single trailing NUL and no interior NULs (it truncates at the first).
    if value.endswith(b"\x00") and b"\x00" not in value[:-1]:
        return f"b'{_escape_bytestring(value[:-1])}'"
    # Without a schema, ``[0x61]`` infers an int32 array; the explicit ``ay``
    # annotation keeps dconf bytes as bytes.
    return "@ay [" + ", ".join(f"0x{byte:02x}" for byte in value) + "]"


def _escape_bytestring(value: bytes) -> str:
    """Escape bytes for a single-quoted GVariant bytestring."""
    parts: list[str] = []
    for byte in value:
        if byte == ord("\\"):
            parts.append("\\\\")
        elif byte == ord("'"):
            parts.append("\\'")
        elif 0x20 <= byte <= 0x7E:
            parts.append(chr(byte))
        else:
            # Bytestrings accept octal escapes only; ``\x`` is not a hex escape.
            parts.append(f"\\{byte:03o}")
    return "".join(parts)


class _Parser:
    """Recursive-descent parser for the GVariant text printed by GLib."""

    __slots__ = ("_label", "_pos", "_text")

    def __init__(self, text: str, *, label: str) -> None:
        self._text = text
        self._label = label
        self._pos = 0

    def parse_annotated(self) -> tuple[str | None, Any]:
        """Parse one value, returning its type annotation and Python form."""
        self.skip_space()
        annotation = self._take_annotation()
        self.skip_space()
        return annotation, self._parse_value(annotation)

    def skip_space(self) -> None:
        """Advance past whitespace."""
        while self._pos < len(self._text) and self._text[self._pos] in _SPACES:
            self._pos += 1

    def at_end(self) -> bool:
        """Return whether the whole input has been consumed."""
        return self._pos == len(self._text)

    def rest(self) -> str:
        """Return the unconsumed input."""
        return self._text[self._pos :]

    def fail(self, detail: str) -> Never:
        """Raise a parse failure with this parser's label."""
        raise self._failure(detail)

    def _failure(self, detail: str) -> TaskFailed:
        return TaskFailed(f"{self._label} value is not valid GVariant text: {detail}")

    def _peek(self, offset: int = 0) -> str | None:
        pos = self._pos + offset
        return self._text[pos] if pos < len(self._text) else None

    def _parse_value(self, annotation: str | None) -> Any:
        char = self._peek()
        if char is None:
            self.fail("unexpected end of text")
        if char in "'\"":
            return self._parse_string()
        if char == "b" and self._peek(1) in ("'", '"'):
            return self._parse_bytestring()
        if char == "<":
            return self._parse_variant()
        if char == "[":
            # An annotation on a maybe describes the child value, which may be a
            # container: ``@may []`` is an empty ``ay`` inside a maybe.
            return self._parse_array(annotation.lstrip("m") if annotation is not None else None)
        if char == "(":
            return self._parse_tuple()
        if char == "{":
            return self._parse_braced()
        return self._parse_scalar()

    def _take_annotation(self) -> str | None:
        """Consume an optional type annotation and return an ``@`` type string.

        GLib separates an annotation from its value with whitespace and never
        puts whitespace inside the type, so the token before the whitespace is
        the whole annotation. Named annotations such as ``uint32`` carry no
        information the parser needs, so they are consumed and ignored.
        """
        match = _ANNOTATION_RE.match(self._text, self._pos)
        if match is None:
            return None
        token = match.group()
        if token.startswith("@"):
            self._pos = match.end()
            return token[1:]
        if token in _NAMED_ANNOTATIONS:
            self._pos = match.end()
        return None

    def _skip_quoted(self, start: int) -> int:
        """Return the index just past the quoted literal that starts at ``start``."""
        quote = self._text[start]
        pos = start + 1
        while pos < len(self._text):
            char = self._text[pos]
            if char == "\\":
                pos += 2
                continue
            if char == quote:
                return pos + 1
            pos += 1
        raise self._failure("unterminated string")

    def _find_close(self, open_char: str, close_char: str) -> int:
        """Return the index of the ``close_char`` that closes the current container."""
        depth = 1
        pos = self._pos + 1
        while pos < len(self._text):
            char = self._text[pos]
            if char in "'\"":
                pos = self._skip_quoted(pos)
                continue
            if char == open_char:
                depth += 1
            elif char == close_char:
                depth -= 1
                if depth == 0:
                    return pos
            pos += 1
        raise self._failure(f"unterminated {open_char}{close_char} value")

    def _parse_string(self) -> str:
        start = self._pos
        self._pos = self._skip_quoted(start)
        literal = self._text[start : self._pos]
        value = _literal_value(literal, self._label)
        if not isinstance(value, str):
            self.fail(f"expected a string, got {literal!r}")
        return value

    def _parse_bytestring(self) -> bytes:
        start = self._pos
        self._pos = self._skip_quoted(start + 1)
        literal = self._text[start : self._pos]
        value = _literal_value(literal, self._label)
        if not isinstance(value, bytes):
            self.fail(f"expected a bytestring, got {literal!r}")
        # A GVariant bytestring is NUL-terminated; GLib omits the terminator.
        return value + b"\x00"

    def _parse_variant(self) -> Variant:
        end = self._find_close("<", ">")
        # ``Variant`` holds verbatim GVariant text, so keep the angle brackets.
        text = self._text[self._pos : end + 1]
        self._pos = end + 1
        return Variant(text)

    def _parse_array(self, annotation: str | None) -> Any:
        self._pos += 1
        self.skip_space()
        if self._peek() == "]":
            self._pos += 1
            return b"" if annotation == "ay" else []
        first_start = self._pos
        _, first = self.parse_annotated()
        first_text = self._text[first_start : self._pos].lstrip()
        values: list[Any] = [first]
        while True:
            self.skip_space()
            char = self._peek()
            if char == ",":
                self._pos += 1
                _, item = self.parse_annotated()
                values.append(item)
                continue
            if char == "]":
                self._pos += 1
                break
            self.fail("expected ',' or ']'")
        if annotation == "ay" or first_text.startswith(("byte ", "0x", "0X")):
            # GLib prints bytes in hex and annotates only the first element of
            # an array, so a hex first element identifies a byte array even when
            # it is nested and unannotated, for example ``[[byte 0x61], [0x62]]``.
            return _to_bytes(values, self._label)
        return _coerce_empty_byte_arrays(values)

    def _parse_tuple(self) -> tuple[Any, ...]:
        self._pos += 1
        self.skip_space()
        if self._peek() == ")":
            self._pos += 1
            return ()
        items: list[Any] = []
        while True:
            _, item = self.parse_annotated()
            items.append(item)
            self.skip_space()
            char = self._peek()
            if char == ",":
                self._pos += 1
                self.skip_space()
                if self._peek() == ")":
                    self._pos += 1
                    break
                continue
            if char == ")":
                self._pos += 1
                break
            self.fail("expected ',' or ')'")
        return tuple(items)

    def _parse_braced(self) -> dict[Any, Any] | Variant:
        start = self._pos
        self._pos += 1
        self.skip_space()
        if self._peek() == "}":
            self._pos += 1
            return {}
        _, item_key = self.parse_annotated()
        self.skip_space()
        if self._peek() == ",":
            # A free-standing dict entry has no Python mapping; keep it verbatim
            # so it round-trips through ``format_value``. GLib prints it as
            # ``{key, value}``, unlike a dictionary's ``{key: value}``.
            self._pos += 1
            _, item_value = self.parse_annotated()
            self.skip_space()
            if self._peek() != "}":
                self.fail("expected '}'")
            self._pos += 1
            return Variant(self._text[start : self._pos])
        items: dict[Any, Any] = {}
        while True:
            if self._peek() != ":":
                self.fail("expected ':'")
            self._pos += 1
            _, item_value = self.parse_annotated()
            items[item_key] = item_value
            self.skip_space()
            char = self._peek()
            if char == ",":
                self._pos += 1
                _, item_key = self.parse_annotated()
                self.skip_space()
                continue
            if char == "}":
                self._pos += 1
                break
            self.fail("expected ',' or '}'")
        keys = list(items)
        return dict(zip(keys, _coerce_empty_byte_arrays(list(items.values())), strict=True))

    def _parse_scalar(self) -> Any:
        # A nested maybe prints one ``just`` per outer maybe level; Python
        # collapses them into the inner value or ``None``.
        while self._text.startswith("just", self._pos) and _at_boundary(self._text, self._pos + 4):
            self._pos += 4
            self.skip_space()
        for literal, value in _LITERALS.items():
            end = self._pos + len(literal)
            if self._text.startswith(literal, self._pos) and _at_boundary(self._text, end):
                self._pos = end
                return value
        number = _NUMBER.match(self._text, self._pos)
        if number is None:
            self.fail(f"unexpected value {self.rest()!r}")
        token = number.group(0)
        self._pos = number.end()
        return _number_value(token, self._label)


def _at_boundary(text: str, pos: int) -> bool:
    """Return whether ``pos`` ends a bare keyword."""
    return pos == len(text) or text[pos] in _SPACES or text[pos] in _DELIMITERS


def _number_value(token: str, label: str) -> int | float:
    """Turn a numeric token into an int or float.

    GLib prints doubles with a ``.``, an exponent, or ``inf``/``nan``, and
    prints bytes in hex. Check hex first so digits such as ``e`` are not
    mistaken for an exponent.
    """
    unsigned = token.lstrip("+-")
    if unsigned.startswith(("0x", "0X")):
        return _parse_int(token, label)
    if any(char in token for char in ".eE") or unsigned in ("inf", "nan"):
        return float(token)
    return _parse_int(token, label)


def _parse_int(token: str, label: str) -> int:
    try:
        return int(token, 0)
    except ValueError as exc:
        raise TaskFailed(f"{label} value is not a valid integer: {token!r}") from exc


def _to_bytes(values: list[Any], label: str) -> bytes:
    """Convert parsed byte-array elements into bytes, rejecting out-of-range values."""
    out = bytearray()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFF:
            raise TaskFailed(f"{label} value is not a valid byte array")
        out.append(value)
    return bytes(out)


def _coerce_empty_byte_arrays(values: list[Any]) -> list[Any]:
    """Type empty arrays as bytes when their container's element type is ``ay``.

    GLib annotates only the first array element or dictionary value, so an empty
    ``ay`` printed after it is just ``[]``. The container's elements share one
    type, so a leading byte value proves that the empty ones are also ``ay``.
    """
    if values and isinstance(values[0], bytes):
        return [b"" if value == [] else value for value in values]
    return values


def _literal_value(token: str, label: str) -> Any:
    """Evaluate one quoted GVariant literal with Python's literal rules."""
    try:
        return ast.literal_eval(token)
    except (ValueError, SyntaxError) as exc:
        raise TaskFailed(f"{label} value is not valid GVariant text: {token!r}") from exc
