"""Semantic revision tests."""

from datetime import UTC, datetime

import pytest

from panorama_calendar.models import EventRecord, SourceReference
from panorama_calendar.services.revision import reconcile_events

NOW = datetime(2026, 2, 1, tzinfo=UTC)


def test_unchanged_event_reuses_revision_metadata(workday_event: EventRecord) -> None:
    """A scheduled rebuild must not notify clients about unchanged content."""
    original = workday_event.model_copy(deep=True)
    original.sequence = 4
    result = reconcile_events(
        [original],
        [workday_event],
        now=datetime(2026, 2, 1, tzinfo=UTC),
    )
    assert result[0].sequence == 4
    assert result[0].dtstamp == original.dtstamp


def test_unchanged_event_keeps_its_original_provenance(workday_event: EventRecord) -> None:
    """Fetch timestamps must not rewrite the snapshot of an unchanged event.

    ``retrieved_at`` sits outside the semantic fingerprint, so a rebuild always
    carries a new one. Persisting it made the state file differ on every run and
    produced a commit per schedule tick, even with no content change.
    """
    original = workday_event.model_copy(deep=True)
    original.sequence = 3
    original.sources = [
        SourceReference(
            url="https://www.gov.cn/zhengce/content/202511/content_7047090.htm",
            authority="中国政府网",
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]
    refetched = workday_event.model_copy(deep=True)
    refetched.sources = [
        SourceReference(
            url="https://www.gov.cn/zhengce/content/202511/content_7047090.htm",
            authority="中国政府网",
            retrieved_at=datetime(2026, 3, 9, tzinfo=UTC),
        )
    ]

    result = reconcile_events([original], [refetched], now=NOW)

    assert result[0].sources == original.sources
    assert result[0].sources[0].retrieved_at == datetime(2026, 1, 1, tzinfo=UTC)


def test_changed_event_takes_the_fresh_provenance(workday_event: EventRecord) -> None:
    """When the content really changed, the new fetch record is the accurate one."""
    original = workday_event.model_copy(deep=True)
    original.sources = [
        SourceReference(
            url="https://www.gov.cn/a.htm",
            authority="中国政府网",
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]
    changed = workday_event.model_copy(deep=True)
    changed.summary = "调休上班｜已修订"
    changed.sources = [
        SourceReference(
            url="https://www.gov.cn/b.htm",
            authority="中国政府网",
            retrieved_at=datetime(2026, 3, 9, tzinfo=UTC),
        )
    ]

    result = reconcile_events([original], [changed], now=NOW)

    assert result[0].sequence == original.sequence + 1
    assert result[0].sources[0].url == "https://www.gov.cn/b.htm"


def test_changed_event_advances_only_its_sequence(workday_event: EventRecord) -> None:
    """A business change increments SEQUENCE and keeps the same UID."""
    original = workday_event.model_copy(deep=True)
    original.sequence = 4
    changed = workday_event.model_copy(deep=True)
    changed.summary = "调休上班｜已修订"
    result = reconcile_events(
        [original],
        [changed],
        now=datetime(2026, 2, 1, tzinfo=UTC),
    )
    assert result[0].uid == original.uid
    assert result[0].sequence == 5
    assert result[0].last_modified == NOW


def test_content_rollback_advances_between_adjacent_builds(workday_event: EventRecord) -> None:
    """Repeating an older value is still a new revision, not a rewind."""
    first = reconcile_events([], [workday_event], now=NOW)[0]
    changed = workday_event.model_copy(deep=True)
    changed.summary = "调休上班｜中间版本"
    second = reconcile_events([first], [changed], now=NOW)[0]
    rolled_back = reconcile_events([second], [workday_event], now=NOW)[0]

    assert rolled_back.summary == workday_event.summary
    assert rolled_back.sequence == 2
    assert rolled_back.uid == first.uid


def test_lost_snapshot_continues_from_the_published_floor(workday_event: EventRecord) -> None:
    """A missing state file must not restart the feed at SEQUENCE 0."""
    published = workday_event.model_copy(deep=True)
    published.sequence = 7

    result = reconcile_events(
        [],
        [workday_event],
        now=NOW,
        minimum_sequences={published.uid: 7},
    )

    assert result[0].sequence == 8
    assert result[0].uid == published.uid


def test_stale_snapshot_advances_past_published_floor(
    workday_event: EventRecord,
) -> None:
    """A lagging snapshot cannot prove live content matches, so it advances past floor."""
    stale = workday_event.model_copy(deep=True)
    stale.sequence = 2

    result = reconcile_events(
        [stale],
        [workday_event],
        now=NOW,
        minimum_sequences={stale.uid: 9},
    )

    assert result[0].sequence == 10
    assert result[0].dtstamp == NOW
    assert result[0].last_modified == NOW


def test_lagging_snapshot_prevents_silent_a_b_a_drop(workday_event: EventRecord) -> None:
    """When state still holds A(seq=0) but live holds B(seq=1), republishing A gets seq=2."""
    old_a = workday_event.model_copy(deep=True)
    old_a.sequence = 0

    result = reconcile_events(
        [old_a],
        [workday_event],
        now=NOW,
        minimum_sequences={old_a.uid: 1},
    )

    assert result[0].sequence == 2


def test_primary_url_change_advances_sequence(workday_event: EventRecord) -> None:
    """Updating only the official source URL must emit a new revision."""
    original = workday_event.model_copy(deep=True)
    original.sequence = 2
    original.sources = [
        SourceReference(
            url="https://www.gov.cn/old.htm",
            authority="国务院办公厅",
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]
    updated = workday_event.model_copy(deep=True)
    updated.sources = [
        SourceReference(
            url="https://www.gov.cn/new.htm",
            authority="国务院办公厅",
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]

    result = reconcile_events([original], [updated], now=NOW)

    assert result[0].sequence == 3
    assert result[0].sources[0].url == "https://www.gov.cn/new.htm"


def test_naive_now_is_rejected(workday_event: EventRecord) -> None:
    """Naive timestamps must not be silently interpreted in the host timezone."""
    with pytest.raises(ValueError, match="timezone-aware"):
        reconcile_events([], [workday_event], now=datetime(2026, 2, 1))


def test_floor_below_the_snapshot_is_ignored(workday_event: EventRecord) -> None:
    """A floor read from an old feed cannot pull an up-to-date snapshot back."""
    current = workday_event.model_copy(deep=True)
    current.sequence = 5

    result = reconcile_events(
        [current],
        [workday_event],
        now=NOW,
        minimum_sequences={current.uid: 2},
    )

    assert result[0].sequence == 5
    assert result[0].dtstamp == current.dtstamp


def test_negative_floor_is_rejected(workday_event: EventRecord) -> None:
    """A corrupt floor fails loudly instead of publishing a lower version."""
    with pytest.raises(ValueError, match="must not be negative"):
        reconcile_events(
            [],
            [workday_event],
            now=NOW,
            minimum_sequences={workday_event.uid or "": -1},
        )
