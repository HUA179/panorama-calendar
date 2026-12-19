"""TEXT escaping tests."""

import pytest

from panorama_calendar.ics.escape import escape_text, unescape_text


def test_text_escape_round_trip() -> None:
    """Backslashes, separators and newlines survive a round trip."""
    original = "one,two;three\\four\r\nfive\rsix\nseven"
    escaped = escape_text(original)
    assert "\r" not in escaped
    assert "\n" not in escaped
    assert unescape_text(escaped) == "one,two;three\\four\nfive\nsix\nseven"


def test_text_escape_prevents_property_injection() -> None:
    """Injected source text cannot create a new ICS property."""
    escaped = escape_text("hello\nBEGIN:VALARM")
    assert escaped == "hello\\nBEGIN:VALARM"


@pytest.mark.parametrize("bad_char", ["\x00", "\x0b", "\x0c", "\x1f", "\x7f"])
def test_text_escape_rejects_forbidden_control_chars(bad_char: str) -> None:
    """RFC 5545 forbids C0/DEL control characters inside TEXT values."""
    with pytest.raises(ValueError, match="control characters"):
        escape_text(f"abc{bad_char}def")


def test_text_escape_keeps_tab_and_normalizes_unicode_line_separators() -> None:
    """Tabs remain intact while U+2028/U+2029 are neutralized as escaped newlines."""
    escaped = escape_text("a\tb\u2028c\u2029d")
    assert escaped == "a\tb\\nc\\nd"
    assert unescape_text(escaped) == "a\tb\nc\nd"
