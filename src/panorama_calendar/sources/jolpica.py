"""Optional Jolpica cross-checks that never block official F1 data."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import httpx

from panorama_calendar.models.enums import SessionKind
from panorama_calendar.sources._http import ManagedHttpClient, get_with_retry

logger = logging.getLogger(__name__)
_JOLPICA_ALLOWED_HOSTS: frozenset[str] = frozenset({"api.jolpi.ca"})


class JolpicaClient(ManagedHttpClient):
    """Small synchronous client for optional Jolpica schedule data."""

    def __init__(self, client: httpx.Client | None = None, timeout: float = 10.0) -> None:
        """Inject a transport for tests or create a bounded HTTP client."""
        super().__init__(client=client, timeout=timeout)

    def fetch_schedule_or_none(self, season: int) -> dict[str, object] | None:
        """Return schedule JSON, or log WARNING and return None on any failure."""
        url = f"https://api.jolpi.ca/ergast/f1/{season}.json"
        try:
            response = get_with_retry(
                self._client,
                url,
                allowed_hosts=_JOLPICA_ALLOWED_HOSTS,
                max_attempts=2,
            )
            payload = response.json()
            if not isinstance(payload, dict) or "MRData" not in payload:
                raise ValueError("Jolpica response is missing MRData")
            return payload
        except (httpx.HTTPError, ValueError) as error:
            logger.warning(
                "Jolpica request failed; continuing with the F1 official calendar: %s",
                error,
            )
            return None


def _parse_jolpica_race_starts(payload: dict[str, object]) -> list[datetime]:
    """Extract UTC race start timestamps from a Jolpica Ergast schedule payload."""
    mrdata = payload.get("MRData")
    if not isinstance(mrdata, dict):
        raise ValueError("MRData must be a mapping")
    table = mrdata.get("RaceTable")
    if not isinstance(table, dict):
        raise ValueError("RaceTable must be a mapping")
    races = table.get("Races")
    if not isinstance(races, list):
        raise ValueError("Races must be a list")
    starts: list[datetime] = []
    for race in races:
        if not isinstance(race, dict):
            continue
        race_date = race.get("date")
        race_time = race.get("time")
        if isinstance(race_date, str) and isinstance(race_time, str):
            stamp = datetime.fromisoformat(f"{race_date}T{race_time}".replace("Z", "+00:00"))
            if stamp.tzinfo is not None and stamp.utcoffset() is not None:
                starts.append(stamp.astimezone(UTC))
    return starts


def _cross_check_schedule(
    season: int,
    official_events: Sequence[object],
    payload: dict[str, object],
) -> None:
    """Log discrepancies between official race sessions and Jolpica without failing."""
    official_races = [
        event
        for event in official_events
        if getattr(event, "session_kind", None) is SessionKind.RACE
        and isinstance(getattr(event, "start_at_utc", None), datetime)
    ]
    if not official_races:
        return
    try:
        jolpica_starts = _parse_jolpica_race_starts(payload)
    except (ValueError, TypeError) as error:
        logger.warning(
            "Jolpica cross-check skipped for %d due to unexpected payload: %s",
            season,
            error,
        )
        return
    official_starts = {event.start_at_utc.astimezone(UTC) for event in official_races}  # type: ignore[attr-defined]
    jolpica_set = set(jolpica_starts)
    if len(jolpica_starts) != len(official_races):
        logger.warning(
            "Jolpica cross-check mismatch for %d: official has %d races, Jolpica has %d",
            season,
            len(official_races),
            len(jolpica_starts),
        )
    if official_starts != jolpica_set:
        only_official = sorted(stamp.isoformat() for stamp in official_starts - jolpica_set)
        only_jolpica = sorted(stamp.isoformat() for stamp in jolpica_set - official_starts)
        logger.warning(
            "Jolpica race start times differ for %d: official_only=%s jolpica_only=%s",
            season,
            only_official,
            only_jolpica,
        )


def load_official_schedule_with_optional_cross_check[T](
    season: int,
    official_loader: Callable[[int], Sequence[T]],
    jolpica: JolpicaClient,
) -> list[T]:
    """Load authoritative F1 data and make Jolpica strictly optional.

    Official-source errors intentionally propagate. Jolpica errors and
    cross-check mismatches only emit WARNING logs and never interrupt generation.
    """
    official_events = list(official_loader(season))
    payload = jolpica.fetch_schedule_or_none(season)
    if payload is not None:
        _cross_check_schedule(season, official_events, payload)
    return official_events
