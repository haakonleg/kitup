from kitup._utils.text import parse_properties, strip_controls


def test_strip_controls_strips_c0_controls():
    assert strip_controls("hello\x00\x01\x02world") == "helloworld"
    assert strip_controls("foo\x07\x08bar") == "foobar"


def test_strip_controls_strips_escape_byte():
    # ESC is stripped; the remaining bytes are harmless printable text.
    assert strip_controls("hello\x1b[31mred\x1b[0m") == "hello[31mred[0m"
    assert strip_controls("\x1b[2J\x1b[H") == "[2J[H"


def test_strip_controls_strips_c1_controls():
    # C1 controls (0x80-0x9F) are stripped, preventing 8-bit sequence introducers.
    assert strip_controls("foo\x9b31mbar") == "foo31mbar"
    assert strip_controls("foo\x9d0;title\x07bar") == "foo0;titlebar"
    assert strip_controls("foo\x80\x9fbar") == "foobar"


def test_strip_controls_strips_del():
    assert strip_controls("foo\x7fbar") == "foobar"


def test_strip_controls_strips_bel_and_other_c0():
    # BEL (0x07) can ring the terminal bell; BS (0x08) can overwrite characters.
    assert strip_controls("foo\x07bar\x08baz") == "foobarbaz"
    assert strip_controls("foo\x0dbar") == "foobar"  # CR
    assert strip_controls("foo\x0cbar") == "foobar"  # FF


def test_strip_controls_preserves_tab_and_newline():
    assert strip_controls("hello\tworld\nfoo") == "hello\tworld\nfoo"


def test_strip_controls_preserves_printable_unicode():
    assert strip_controls("héllo wörld ✓ ▲ × › –") == "héllo wörld ✓ ▲ × › –"  # noqa: RUF001


def test_strip_controls_handles_empty_string():
    assert strip_controls("") == ""


def test_strip_controls_no_escape_byte_means_no_sequence():
    # The core guarantee: without ESC or C1 introducers, no sequence can form.
    result = strip_controls("\x1b]52;c;SGVsbG8=\x07\x1b[2J\x1b[H\x9b31m")
    assert "\x1b" not in result
    assert not any(0x80 <= ord(c) <= 0x9F for c in result)


def test_parse_properties_reads_key_value_lines():
    text = "LoadState=loaded\nActiveState=active\nLoadError=\n"
    assert parse_properties(text) == {"LoadState": "loaded", "ActiveState": "active", "LoadError": ""}


def test_parse_properties_skips_lines_without_a_separator():
    assert parse_properties("garbage\nKey=value\n") == {"Key": "value"}


def test_parse_properties_strips_keys_and_values():
    assert parse_properties("  Key  =  some value  \n") == {"Key": "some value"}


def test_parse_properties_keeps_inner_equals_and_spaces():
    text = 'LoadError=org.freedesktop.systemd1.NoSuchUnit "Unit x not found."\n'
    assert parse_properties(text) == {"LoadError": 'org.freedesktop.systemd1.NoSuchUnit "Unit x not found."'}


def test_parse_properties_last_duplicate_key_wins():
    assert parse_properties("Key=one\nKey=two\n") == {"Key": "two"}
