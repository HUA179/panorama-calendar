"""Read the revision chain that subscribers have already received.

The published ``.ics`` is the only artefact that witnesses what clients actually
hold; the local snapshot is a cache that can be lost, restored from an old
backup or simply never written on a fresh runner. Parsing the live feed gives the
sequence floor that keeps ``SEQUENCE`` monotonic when that happens.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from icalendar import Calendar

from panorama_calendar.publishing import atomic_write_bytes
from panorama_calendar.sources._http import ManagedHttpClient, get_with_retry

logger = logging.getLogger(__name__)


class FeedSnapshotError(RuntimeError):
    """Raised when a published feed exists but cannot be trusted."""


def parse_sequences_from_ics_bytes(raw: bytes, source_label: str) -> dict[str, int]:
    """Extract ``UID`` to highest ``SEQUENCE`` from raw iCalendar bytes.

    Args:
        raw: Raw bytes of an ICS document.
        source_label: Human-readable location used in error messages.

    Returns:
        Mapping of event UID to its highest ``SEQUENCE``. Duplicate UIDs keep
        the highest sequence.

    Raises:
        FeedSnapshotError: If the bytes are not valid iCalendar or an event has
            a missing UID or invalid/negative sequence.
    """
    try:
        calendar = Calendar.from_ical(raw)
    except Exception as error:  # noqa: BLE001 - third-party parser raises many types
        raise FeedSnapshotError(
            f"published feed {source_label} is not valid iCalendar: {error}"
        ) from error

    sequences: dict[str, int] = {}
    for component in calendar.walk("VEVENT"):
        uid = component.get("UID")
        if uid is None:
            raise FeedSnapshotError(f"published feed {source_label} has an event without UID")
        raw_sequence = component.get("SEQUENCE", 0)
        try:
            sequence = int(raw_sequence)
        except (TypeError, ValueError) as error:
            raise FeedSnapshotError(
                f"published feed {source_label} has a non-numeric SEQUENCE for {uid}"
            ) from error
        if sequence < 0:
            raise FeedSnapshotError(
                f"published feed {source_label} has a negative SEQUENCE for {uid}"
            )
        key = str(uid)
        sequences[key] = max(sequences.get(key, -1), sequence)
    return sequences


def read_published_sequences(path: Path) -> dict[str, int]:
    """Return ``UID`` to highest published ``SEQUENCE`` for one feed.

    Args:
        path: The calendar file currently published for this feed.

    Returns:
        An empty mapping when the file does not exist yet, otherwise one entry
        per event UID. Duplicate UIDs keep the highest sequence.

    Raises:
        FeedSnapshotError: The file exists but is unreadable, unparsable, or
            contains an event without a usable UID or sequence. Guessing here
            would silently publish a lower version, so the build stops instead.
    """
    if not path.is_file():
        return {}
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise FeedSnapshotError(f"cannot read published feed {path}: {error}") from error
    return parse_sequences_from_ics_bytes(raw, str(path))


def sync_remote_feed_floor(
    base_url: str,
    filename: str,
    local_path: Path,
    *,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> bool:
    """Refresh ``local_path`` when the live published feed carries higher sequences.

    If a previous run deployed to Cloudflare Pages but failed to push the state
    branch, the restored local ``.ics`` lags behind what subscribers already
    hold. Pulling the live copy restores the true monotonic floor.

    Args:
        base_url: Public HTTPS base URL serving the published ``.ics`` feeds.
        filename: Single-segment feed filename (for example ``cn-holidays-2026.ics``).
        local_path: Local baseline ``.ics`` path inside the build workspace.
        client: Optional injected ``httpx.Client`` for offline tests.
        timeout: Timeout in seconds when creating a default HTTP client.

    Returns:
        ``True`` when ``local_path`` was updated from the live feed, else ``False``.
    """
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError(f"invalid feed filename: {filename!r}")
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"base_url must be an HTTPS URL: {base_url!r}")
    url = f"{base_url.rstrip('/')}/{filename}"
    try:
        with ManagedHttpClient(client=client, timeout=timeout) as http:
            response = get_with_retry(
                http._client,
                url,
                allowed_hosts=frozenset({parsed.hostname}),
                max_attempts=2,
            )
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            return False
        logger.warning("Remote floor fetch failed for %s: HTTP %d", url, error.response.status_code)
        return False
    except httpx.HTTPError as error:
        logger.warning("Remote floor fetch failed for %s: %s", url, error)
        return False

    raw = response.content
    if not raw.lstrip().startswith(b"BEGIN:VCALENDAR"):
        logger.warning("Remote floor response for %s is not an ICS calendar; ignoring", url)
        return False
    try:
        remote_seq = parse_sequences_from_ics_bytes(raw, url)
    except FeedSnapshotError as error:
        logger.warning("Ignoring unparsable remote feed %s: %s", url, error)
        return False

    if not local_path.is_file():
        if remote_seq:
            atomic_write_bytes(local_path, raw)
            logger.info("Bootstrapped local sequence floor from live feed: %s", filename)
            return True
        return False

    try:
        local_seq = read_published_sequences(local_path)
    except FeedSnapshotError:
        atomic_write_bytes(local_path, raw)
        logger.info("Replaced corrupt local sequence floor with live feed: %s", filename)
        return True

    if any(seq > local_seq.get(uid, -1) for uid, seq in remote_seq.items()):
        atomic_write_bytes(local_path, raw)
        logger.info("Synced higher sequence floor from live feed: %s", filename)
        return True
    return False
