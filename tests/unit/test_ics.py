"""ICS generation and iOS alarm compatibility tests."""

from datetime import UTC, date, datetime

import pytest

from panorama_calendar.ics import build_calendar_lines, render_calendar, serialize_logical_lines
from panorama_calendar.ics.folding import CRLF
from panorama_calendar.ics.validator import ICSValidationError, validate_ics_bytes
from panorama_calendar.models import Alarm, CalendarKind, EventKind, EventRecord


def _unfold(data: bytes) -> str:
    """Unfold a complete test document for semantic assertions."""
    return data.replace(CRLF + b" ", b"").replace(CRLF + b"\t", b"").decode("utf-8")


def test_generate_event_with_valarm_and_x_wr_alarmuid(workday_event: EventRecord) -> None:
    """Emit an independent UID and matching X-WR-ALARMUID inside VALARM."""
    data = render_calendar([workday_event], "全国假期｜提醒验证")
    validate_ics_bytes(data)
    text = _unfold(data)
    alarm_block = text.split("BEGIN:VALARM", maxsplit=1)[1].split("END:VALARM", maxsplit=1)[0]
    alarm = workday_event.alarms[0]

    assert alarm.uid is not None
    assert alarm.uid != workday_event.uid
    assert f"UID:{alarm.uid}\n" in alarm_block.replace("\r\n", "\n")
    assert f"X-WR-ALARMUID:{alarm.uid}\n" in alarm_block.replace("\r\n", "\n")
    assert "TRIGGER;RELATED=START:-PT4H" in alarm_block
    assert "ACTION:DISPLAY" in alarm_block


def test_every_physical_line_is_at_most_75_octets(workday_event: EventRecord) -> None:
    """Long Chinese content is folded by bytes, not character count."""
    data = render_calendar([workday_event], "全国假期｜提醒验证")
    assert all(len(line) <= 75 for line in data[:-2].split(CRLF))
    assert data.endswith(CRLF)


def test_calendar_advertises_refresh_interval(workday_event: EventRecord) -> None:
    """Clients are told how often to re-poll instead of guessing."""
    text = _unfold(render_calendar([workday_event], "全国假期｜提醒验证"))
    assert "X-PUBLISHED-TTL:PT6H" in text
    assert "REFRESH-INTERVAL;VALUE=DURATION:PT6H" in text
    header = text.split("BEGIN:VEVENT", maxsplit=1)[0]
    assert header.count("X-PUBLISHED-TTL") == 1
    assert header.count("REFRESH-INTERVAL") == 1


def test_refresh_interval_is_configurable(workday_event: EventRecord) -> None:
    """The interval is a parameter, so the cloud cadence can change alone."""
    text = _unfold(render_calendar([workday_event], "全国假期｜提醒验证", refresh_interval="PT1H"))
    assert "X-PUBLISHED-TTL:PT1H" in text
    assert "REFRESH-INTERVAL;VALUE=DURATION:PT1H" in text


def test_multi_line_refresh_interval_is_rejected(workday_event: EventRecord) -> None:
    """A header-injection attempt must fail loudly, not corrupt the feed."""
    with pytest.raises(ValueError, match="single-line"):
        render_calendar([workday_event], "全国假期｜提醒验证", refresh_interval="PT6H\r\nX-EVIL:1")


@pytest.mark.parametrize("bad_interval", ["", "garbage", "-PT6H", "P1DT", "P", "PT"])
def test_invalid_refresh_interval_duration_is_rejected(
    workday_event: EventRecord,
    bad_interval: str,
) -> None:
    """REFRESH-INTERVAL must be a positive RFC 5545 duration."""
    with pytest.raises(ValueError, match="duration|single-line"):
        render_calendar([workday_event], "全国假期｜提醒验证", refresh_interval=bad_interval)


@pytest.mark.parametrize("bad_trigger", ["P", "-P", "PT", "-PT", "P1DT", "-P1DT", "1H"])
def test_invalid_alarm_trigger_duration_is_rejected(bad_trigger: str) -> None:
    """Incomplete durations such as -P1DT must be rejected by the model."""
    with pytest.raises(ValueError, match="duration"):
        Alarm(description="测试提醒", trigger=bad_trigger)


def test_reused_alarm_instance_is_not_mutated() -> None:
    """Sharing one Alarm instance across two events yields independent UIDs."""
    shared = Alarm(description="明天调休上班", purpose="shared")
    first = EventRecord(
        event_key="cn:2026:workday:1",
        calendar_kind=CalendarKind.CN_HOLIDAY,
        event_kind=EventKind.ADJUSTED_WORKDAY,
        summary="补班 1",
        start_date=date(2026, 2, 14),
        end_date_exclusive=date(2026, 2, 15),
        alarms=[shared],
        dtstamp=datetime(2026, 1, 1, tzinfo=UTC),
    )
    second = EventRecord(
        event_key="cn:2026:workday:2",
        calendar_kind=CalendarKind.CN_HOLIDAY,
        event_kind=EventKind.ADJUSTED_WORKDAY,
        summary="补班 2",
        start_date=date(2026, 2, 28),
        end_date_exclusive=date(2026, 3, 1),
        alarms=[shared],
        dtstamp=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert shared.uid is None
    assert first.alarms[0].uid != second.alarms[0].uid


def test_validator_rejects_duplicate_event_uid(workday_event: EventRecord) -> None:
    """Two VEVENT components with the same UID fail validation."""
    duplicate = workday_event.model_copy(deep=True)
    raw = serialize_logical_lines(build_calendar_lines([workday_event, duplicate], "测试"))
    with pytest.raises(ICSValidationError, match="duplicate VEVENT UID"):
        validate_ics_bytes(raw)


def test_validator_rejects_mismatched_or_missing_alarm_uid(workday_event: EventRecord) -> None:
    """VALARM UID and X-WR-ALARMUID invariants are enforced on raw bytes."""
    data = render_calendar([workday_event], "测试")
    alarm_uid = workday_event.alarms[0].uid or ""
    mismatched = data.replace(
        f"X-WR-ALARMUID:{alarm_uid}".encode(),
        b"X-WR-ALARMUID:alarm-different@panorama.local",
    )
    with pytest.raises(ICSValidationError, match="X-WR-ALARMUID must match UID"):
        validate_ics_bytes(mismatched)

    missing_ext = data.replace(f"X-WR-ALARMUID:{alarm_uid}\r\n".encode(), b"")
    with pytest.raises(ICSValidationError, match="X-WR-ALARMUID"):
        validate_ics_bytes(missing_ext)

    same_as_event = data.replace(
        alarm_uid.encode(),
        (workday_event.uid or "").encode(),
    )
    with pytest.raises(ICSValidationError, match="must differ from parent VEVENT UID"):
        validate_ics_bytes(same_as_event)


def test_validator_rejects_forbidden_control_bytes(workday_event: EventRecord) -> None:
    """Raw NUL or vertical-tab bytes must be rejected by the byte validator."""
    raw = render_calendar([workday_event], "测试").replace(b"SUMMARY:", b"SUMMARY:\x0b")
    with pytest.raises(ICSValidationError, match="control characters"):
        validate_ics_bytes(raw)
