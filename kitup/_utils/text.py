"""Small text helpers shared across modules."""

from typing import Final

# Every character str.splitlines() treats as a line boundary: written tokens must
# not contain them, or the next read would split the line we just wrote.
LINE_BREAKS: Final = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"

# Deletion table: C0 controls except tab/newline, plus DEL and C1 controls.
# No ESC or C1 introducer survives, so no escape sequence can form.
_TERMINAL_CONTROLS: Final = dict.fromkeys((*range(0x09), *range(0x0B, 0x20), *range(0x7F, 0xA0)))


def strip_controls(text: str) -> str:
    r"""Strip terminal control characters, preserving tab and newline.

    Removes C0 controls (except ``\t`` and ``\n``), DEL, and C1 controls.
    Without the ESC byte or C1 introducers, no escape sequence can form, so
    untrusted text cannot modify terminal state. Sequence fragments (e.g.
    ``[31m``) remain as harmless printable text.
    """
    return text.translate(_TERMINAL_CONTROLS)


def line_body(line: str) -> str:
    """Return ``line`` without its line ending."""
    return line.removesuffix("\n").removesuffix("\r")


def parse_properties(text: str) -> dict[str, str]:
    """Parse ``Key=value`` lines into a mapping, skipping lines without a separator."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return values


def truncate(text: str, width: int) -> str:
    """Shorten ``text`` to ``width`` characters, ending with an ellipsis.

    Returns an empty string for a non-positive width and leaves text that
    already fits unchanged.
    """
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return f"{text[: width - 1]}…"
