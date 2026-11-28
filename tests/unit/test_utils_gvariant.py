"""Unit tests for shared GVariant value parsing."""

import pytest

from kitup._utils import gvariant
from kitup.errors import TaskFailed

# Python value, the text ``gvariant.format_value`` produces for it, and the
# canonical text that ``gsettings get`` prints for it after a round-trip through
# the key's type. Shared with the gsettings unit suite.
VALUE_CASES = [
    ("dark", "'dark'", "'dark'"),
    ("it's dark", "'it\\'s dark'", '"it\'s dark"'),
    ("a'b\"c", "'a\\'b\"c'", '"a\'b\\"c"'),
    ("a\\b", "'a\\\\b'", "'a\\\\b'"),
    ("a\nb", "'a\\nb'", "'a\\nb'"),
    ("a\x01b", "'a\x01b'", "'a\\u0001b'"),
    (True, "true", "true"),
    (3, "3", "3"),
    (0.1, "0.1", "0.10000000000000001"),
    (None, "nothing", "@ms nothing"),
    ([], "[]", "@as []"),
    (["a", "b"], "['a', 'b']", "['a', 'b']"),
    (("xkb", "us"), "('xkb', 'us')", "('xkb', 'us')"),
    (("only",), "('only',)", "('only',)"),
    (b"", "@ay []", "@ay []"),
    (b"abc", "@ay [0x61, 0x62, 0x63]", "[byte 0x61, 0x62, 0x63]"),
    (b"abc\x00", "b'abc'", "b'abc'"),
    (b"a'b\x00", "b'a\\'b'", 'b"a\'b"'),
    (b"a\x00b", "@ay [0x61, 0x00, 0x62]", "[byte 0x61, 0x00, 0x62]"),
    ({"a": "b"}, "{'a': 'b'}", "{'a': 'b'}"),
    (gvariant.variant("<42>", "gvariant"), "<42>", "<42>"),
    ({"a": gvariant.variant("<'b'>", "gvariant")}, "{'a': <'b'>}", "{'a': <'b'>}"),
]


@pytest.mark.parametrize(("value", "text", "canonical"), VALUE_CASES)
def test_canonical_text_parses_to_the_python_value(value, text, canonical):
    assert gvariant.parse_value(canonical, label="gvariant") == value


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("uint32 5", 5),
        ("int16 -3", -3),
        ("uint64 9223372036854775808", 2**63),
        ("byte 0x61", 0x61),
        ("byte 0x1e", 0x1E),
        ("handle 3", 3),
        ("objectpath '/org/example'", "/org/example"),
        ("signature 'as'", "as"),
        ("boolean true", True),
        ("int32 7", 7),
        ("double 1.0", 1.0),
        ("string 'x'", "x"),
        ("1.0", 1.0),
        ("1e+20", 1e20),
        ("inf", float("inf")),
        ("-inf", float("-inf")),
        ("@ms 'x'", "x"),
        ("@mi 4", 4),
        ("@mmi just nothing", None),
        ("@as []", []),
        ("@ay []", b""),
        ("@may []", b""),
        ("@may [0x61]", b"a"),
        ("[uint32 1, 2]", [1, 2]),
        ("[byte 0x61, 0x00]", b"a\x00"),
        ("[byte 0x61, 0x1e]", b"a\x1e"),
        ("[byte 0x61, 0xbe, 0xef]", b"a\xbe\xef"),
        ("[[byte 0x61], [0x62]]", [b"a", b"b"]),
        ("[[byte 0x61], []]", [b"a", b""]),
        ("[[1], []]", [[1], []]),
        ("{'a': [byte 0x61], 'b': [0x62]}", {"a": b"a", "b": b"b"}),
        ("{'a': [byte 0x61], 'c': []}", {"a": b"a", "c": b""}),
        ("{'a': ['x'], 'c': []}", {"a": ["x"], "c": []}),
        ("[@mmi just nothing, 4]", [None, 4]),
        ("[@ms nothing, 'x']", [None, "x"]),
        ("(uint32 1, uint32 2)", (1, 2)),
        ("()", ()),
        ("[('a', 'b'), ('c', 'd')]", [("a", "b"), ("c", "d")]),
        ("[<1>, <'x'>]", [gvariant.variant("<1>", "gvariant"), gvariant.variant("<'x'>", "gvariant")]),
        ("{'k': <true>}", {"k": gvariant.variant("<true>", "gvariant")}),
        ("{'a', 1}", gvariant.variant("{'a', 1}", "gvariant")),
        ("@m{si} {'a', 2}", gvariant.variant("{'a', 2}", "gvariant")),
        ("({'a', 1}, 'b')", (gvariant.variant("{'a', 1}", "gvariant"), "b")),
        ("@a{sv} {}", {}),
        ("[objectpath '/a', '/b']", ["/a", "/b"]),
        ("[[uint32 1], [2, 3]]", [[1], [2, 3]]),
    ],
)
def test_typed_and_nested_prints_parse(text, expected):
    assert gvariant.parse_value(text, label="gvariant") == expected


@pytest.mark.parametrize("text", ["", "  ", "wat", "[1,", "{'a'}", "<42", "'x", "@ nonsense"])
def test_invalid_text_raises(text):
    with pytest.raises(TaskFailed):
        gvariant.parse_value(text, label="gvariant")


def test_byte_array_values_must_fit_in_a_byte():
    with pytest.raises(TaskFailed, match="not a valid byte array"):
        gvariant.parse_value("[byte 0x1ff]", label="gvariant")
