"""Build, validate and atomically write calendar artifacts."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from panorama_calendar.ics import render_calendar
from panorama_calendar.models import EventRecord
from panorama_calendar.models.enums import CalendarKind
from panorama_calendar.services.guardrails import ensure_publishable


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to a unique sibling temporary file and atomically replace ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(data)
        os.replace(temporary_path, path)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


@dataclass(frozen=True, slots=True)
class CalendarArtifact:
    """Result of writing one calendar feed to disk."""

    calendar_kind: CalendarKind
    path: Path
    event_count: int
    byte_count: int
    sha256: str = ""


def write_calendar(
    events: Iterable[EventRecord],
    calendar_name: str,
    path: Path,
    *,
    calendar_kind: CalendarKind,
    allow_shrink: bool = False,
) -> CalendarArtifact:
    """Serialize events, validate the bytes, then replace the target atomically.

    The guardrail runs before serialization so a degraded build never reaches
    disk, and the write goes through a temporary file so a crash cannot leave a
    half-written feed behind.

    Args:
        events: Events for this feed.
        calendar_name: Human readable name shown by calendar clients.
        path: Destination ``.ics`` path.
        calendar_kind: Feed identity, used for guardrail floors.
        allow_shrink: When true, skip the sharp-shrink check (for emergency rollbacks).

    Returns:
        The written artifact metadata.

    Raises:
        PublishGuardError: If the candidate looks empty or degraded.
        ICSValidationError: If the produced bytes violate RFC 5545 invariants.
    """
    ordered = list(events)
    ensure_publishable(
        calendar_kind,
        len(ordered),
        existing_path=path,
        allow_shrink=allow_shrink,
    )
    data = render_calendar(ordered, calendar_name)
    atomic_write_bytes(path, data)

    return CalendarArtifact(
        calendar_kind=calendar_kind,
        path=path,
        event_count=len(ordered),
        byte_count=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
