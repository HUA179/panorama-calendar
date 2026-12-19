"""Property tests for UTF-8 octet folding, escaping and ICS rendering."""

from datetime import UTC, date, datetime

from hypothesis import given
from hypothesis import strategies as st

from panorama_calendar.ics import render_calendar, validate_ics_bytes
from panorama_calendar.ics.escape import escape_text, unescape_text
from panorama_calendar.ics.folding import CRLF, fold_logical_line, unfold_logical_line
from panorama_calendar.models import CalendarKind, EventKind, EventRecord

_FORBIDDEN_CONTROLS = "".join(
    chr(code) for code in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0x7F)
)
_SAFE_ICS_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters=_FORBIDDEN_CONTROLS),
    max_size=200,
)


@given(
    st.text(
        alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\r\n"),
        max_size=400,
    )
)
def test_fold_unfold_round_trip_and_line_width(value: str) -> None:
    """Any Unicode logical line must round-trip and respect 75 octets."""
    folded = fold_logical_line(value)
    assert unfold_logical_line(folded) == value.encode("utf-8")
    assert all(len(line) <= 75 for line in folded.split(CRLF))
    folded.decode("utf-8", errors="strict")


@given(_SAFE_ICS_TEXT)
def test_escape_unescape_round_trip(value: str) -> None:
    """Valid TEXT values round-trip cleanly with line breaks normalized to LF."""
    expected = (
        value.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    escaped = escape_text(value)
    assert "\r" not in escaped
    assert "\n" not in escaped
    assert unescape_text(escaped) == expected


@given(
    summary=_SAFE_ICS_TEXT.filter(lambda item: bool(item.strip())),
    description=_SAFE_ICS_TEXT,
)
def test_random_text_renders_valid_ics(summary: str, description: str) -> None:
    """Arbitrary safe summary/description text must always serialize to valid ICS."""
    event = EventRecord(
        event_key="prop:random-text",
        calendar_kind=CalendarKind.CN_HOLIDAY,
        event_kind=EventKind.REST_PERIOD,
        summary=summary,
        description=description,
        start_date=date(2026, 5, 1),
        end_date_exclusive=date(2026, 5, 2),
        dtstamp=datetime(2026, 1, 1, tzinfo=UTC),
    )
    data = render_calendar([event], "属性测试")
    validate_ics_bytes(data)
