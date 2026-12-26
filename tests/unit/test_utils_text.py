from kitup._utils.text import parse_properties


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
