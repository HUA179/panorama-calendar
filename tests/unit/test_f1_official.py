"""Golden samples for official F1 discovery and JSON-LD parsing."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from panorama_calendar.models import SessionKind
from panorama_calendar.sources.f1_official import (
    F1OfficialClient,
    F1SourceError,
    discover_f1_event_urls,
    parse_f1_event_page,
)

URL = "https://www.formula1.com/en/racing/2026/brazil"
_DEFAULT_START = object()


def _event_page(*, drop_race: bool = False, start_date: object = _DEFAULT_START) -> str:
    """Return a compact official-shaped event with practice and sprint sessions."""

    def subevent(fragment: str, start: object) -> dict[str, object]:
        return {
            "@type": "SportsEvent",
            "@id": f"{URL}#{fragment}",
            "name": fragment,
            "startDate": start,
            "endDate": "2026-11-08T19:00:00.000Z",
            "eventStatus": "https://schema.org/EventScheduled",
        }

    subevents = [
        subevent("Practice-1", "2026-11-06T15:30:00.000Z"),
        subevent("SprintQualifying", "2026-11-06T18:30:00.000Z"),
        subevent("Sprint", "2026-11-07T14:00:00.000Z"),
        subevent("Qualifying", "2026-11-07T18:00:00.000Z"),
    ]
    if not drop_race:
        race_start = (
            "2026-11-08T17:00:00.000Z" if start_date is _DEFAULT_START else start_date
        )
        subevents.append(subevent("Race", race_start))
    payload = {
        "@type": "SportsEvent",
        "@id": URL,
        "name": "FORMULA 1 GRANDE PRÊMIO DE SÃO PAULO 2026",
        "location": {"@type": "City", "name": "São Paulo"},
        "subEvent": subevents,
    }
    return f'<html><script type="application/ld+json">{json.dumps(payload)}</script></html>'


def test_parse_official_page_keeps_only_whitelisted_sessions() -> None:
    """Practice disappears while sprint qualifying remains distinct."""
    sessions = parse_f1_event_page(
        _event_page(),
        season=2026,
        url=URL,
        circuit_timezones={"brazil": "America/Sao_Paulo"},
        retrieved_at=datetime(2026, 11, 2, tzinfo=UTC),
    )
    assert [item.session_kind for item in sessions] == [
        SessionKind.SPRINT_QUALIFYING,
        SessionKind.SPRINT,
        SessionKind.QUALIFYING,
        SessionKind.RACE,
    ]
    assert sessions[-1].start_at_utc == datetime(2026, 11, 8, 17, tzinfo=UTC)
    assert sessions[-1].event_key == "f1:session:2026:brazil:RACE"
    assert sessions[-1].source.url == URL


@pytest.mark.parametrize("start", [None, "2026-11-08T17:00:00"])
def test_missing_or_naive_official_time_is_rejected(start: object) -> None:
    """No midnight is invented for absent or timezone-less official times."""
    with pytest.raises(F1SourceError, match="startDate"):
        parse_f1_event_page(
            _event_page(start_date=start),
            season=2026,
            url=URL,
            circuit_timezones={"brazil": "America/Sao_Paulo"},
        )


def test_incomplete_event_is_rejected_instead_of_partially_published() -> None:
    """A missing race record fails closed rather than publishing half an event."""
    with pytest.raises(F1SourceError, match="lacks qualifying or race"):
        parse_f1_event_page(
            _event_page(drop_race=True),
            season=2026,
            url=URL,
            circuit_timezones={"brazil": "America/Sao_Paulo"},
        )


def test_season_discovery_excludes_testing_and_foreign_links() -> None:
    """Only unique same-season official race links become fetch targets."""
    html = """
    <html><title>2026 FIA Formula One World Championship</title>
    <a href="/en/racing/2026/brazil">Brazil</a>
    <a href="https://www.formula1.com/en/racing/2026/brazil#top">Again</a>
    <a href="/en/racing/2026/pre-season-testing-1">Testing</a>
    <a href="https://example.com/en/racing/2026/fake">Foreign</a>
    </html>
    """
    assert discover_f1_event_urls(html, 2026) == [URL]


def test_invalid_unrelated_json_ld_block_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    """A broken unrelated JSON-LD script warns without hiding the valid SportsEvent."""
    html = f'<script type="application/ld+json">{{broken</script>{_event_page()}'
    with caplog.at_level(logging.WARNING):
        sessions = parse_f1_event_page(
            html,
            season=2026,
            url=URL,
            circuit_timezones={"brazil": "America/Sao_Paulo"},
            retrieved_at=datetime(2026, 11, 2, tzinfo=UTC),
        )
    assert len(sessions) == 4
    assert "Skipping invalid JSON-LD block" in caplog.text


def test_fetch_schedule_retries_503_and_keeps_injected_client_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient 503 responses retry and injected httpx clients are never closed."""
    from panorama_calendar.sources import _http

    monkeypatch.setattr(_http.time, "sleep", lambda _seconds: None)
    attempts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        target = str(request.url)
        attempts[target] = attempts.get(target, 0) + 1
        if target == "https://www.formula1.com/en/racing/2026":
            if attempts[target] == 1:
                return httpx.Response(503, request=request)
            index_html = (
                "<html><title>2026 FIA Formula One World Championship</title>"
                '<a href="/en/racing/2026/brazil">Brazil</a></html>'
            )
            return httpx.Response(200, text=index_html, request=request)
        if target == URL:
            return httpx.Response(200, text=_event_page(), request=request)
        return httpx.Response(404, request=request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with F1OfficialClient(http_client) as client:
        sessions = client.fetch_schedule(2026, min_rounds=1)

    assert len(sessions) == 4
    assert attempts["https://www.formula1.com/en/racing/2026"] == 2
    assert http_client.is_closed is False
