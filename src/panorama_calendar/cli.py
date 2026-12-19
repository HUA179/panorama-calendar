"""Command-line entry points."""

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import typer

from panorama_calendar.ics import render_calendar
from panorama_calendar.ics.validator import ICSValidationError
from panorama_calendar.models import (
    Alarm,
    CalendarKind,
    EventKind,
    EventRecord,
    ResultStatus,
    SessionKind,
    SourceReference,
)
from panorama_calendar.models.f1 import (
    F1GridEntry,
    F1RaceReport,
    F1ResultEntry,
    F1Session,
)
from panorama_calendar.pipelines import (
    F1ReportError,
    F1ScheduleError,
    build_f1_report_events,
    build_f1_schedule_events,
    build_holiday_events,
    build_memorial_events,
)
from panorama_calendar.publishing import CalendarArtifact, atomic_write_bytes, write_calendar
from panorama_calendar.services.audit import append_publish_record
from panorama_calendar.services.event_state import (
    EventStateError,
    load_event_state,
    save_event_state,
)
from panorama_calendar.services.feed_snapshot import (
    FeedSnapshotError,
    read_published_sequences,
    sync_remote_feed_floor,
)
from panorama_calendar.services.guardrails import PublishGuardError
from panorama_calendar.services.revision import reconcile_events
from panorama_calendar.services.rollback import RollbackError, rollback_to_snapshot
from panorama_calendar.sources.datasets import (
    DatasetError,
    load_anniversary_registry,
    load_holiday_dataset,
)
from panorama_calendar.sources.f1_metadata import F1MetadataError
from panorama_calendar.sources.f1_official import F1OfficialClient, F1SourceError
from panorama_calendar.sources.f1_results import F1ResultsClient, F1ResultsError, F1RoundLink
from panorama_calendar.sources.fia_documents import (
    FiaDocumentsClient,
    FiaDocumentsError,
    FiaEventRegistry,
    load_fia_event_registry,
    race_classification_status,
)
from panorama_calendar.sources.jolpica import (
    JolpicaClient,
    load_official_schedule_with_optional_cross_check,
)

logger = logging.getLogger(__name__)

app = typer.Typer(help="Personal panorama calendar tools")

@dataclass(frozen=True, slots=True)
class FeedSpec:
    """Single source of truth for feed names, filenames and calendar titles."""

    slug: str
    kind: CalendarKind
    calendar_name: str
    short_alias: str | None = None

    @property
    def filename_pattern(self) -> str:
        """Return the year-templated ICS filename."""
        return f"{self.slug}-{{year}}.ics"


FEED_SPECS: tuple[FeedSpec, ...] = (
    FeedSpec("cn-holidays", CalendarKind.CN_HOLIDAY, "全国假期｜法定节假日与调休", "cn"),
    FeedSpec("guangxi-holidays", CalendarKind.GX_HOLIDAY, "广西假期", "gx"),
    FeedSpec("memorial-days", CalendarKind.MEMORIAL, "国家纪念日", "memorial"),
    FeedSpec("f1-reports", CalendarKind.F1_REPORT, "F1 战报｜正赛成绩"),
    FeedSpec("f1-schedule", CalendarKind.F1_SCHEDULE, "F1 赛历｜排位赛、冲刺赛与正赛"),
)
FEED_SPECS_BY_SLUG: dict[str, FeedSpec] = {spec.slug: spec for spec in FEED_SPECS}

CALENDAR_SPECS: dict[str, tuple[CalendarKind, str, str]] = {
    spec.short_alias: (spec.kind, spec.calendar_name, spec.filename_pattern)
    for spec in FEED_SPECS
    if spec.short_alias is not None
}

_RESULTS_GRACE_PERIOD = timedelta(hours=4)


def _utc_now() -> datetime:
    """Return the current UTC instant (monkeypatched in deterministic tests)."""
    return datetime.now(UTC)


@app.callback()
def main() -> None:
    """Root callback keeps the app a command group and configures logging.

    Without it Typer collapses a single-command app into the root command,
    which breaks the documented ``python -m panorama_calendar demo`` form.
    """
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


@app.command()
def demo(
    output: Path = typer.Option(Path("dist/valarm-ios-test.ics"), help="Output ICS path"),
    workday: str | None = typer.Option(None, help="Adjusted workday in YYYY-MM-DD format"),
    in_days: list[int] = typer.Option(
        [],
        "--in-days",
        help="Offset in days from today; repeat the flag for several chances to hear the alarm",
    ),
) -> None:
    """Generate future all-day events for real iPhone VALARM verification."""
    if workday and in_days:
        raise typer.BadParameter("use either --workday or --in-days, not both")
    if any(offset < 1 for offset in in_days):
        raise typer.BadParameter("--in-days must be 1 or more; the alarm fires the evening before")
    try:
        if in_days:
            event_dates = sorted({date.today() + timedelta(days=offset) for offset in in_days})
        elif workday:
            event_dates = [date.fromisoformat(workday)]
        else:
            event_dates = [date.today() + timedelta(days=7)]
    except ValueError as error:
        raise typer.BadParameter("workday must use YYYY-MM-DD") from error

    events = [_demo_event(event_date) for event_date in event_dates]
    data = render_calendar(events, "全国假期｜VALARM 验证")
    atomic_write_bytes(output, data)
    typer.echo(f"Generated: {output.resolve()} ({len(events)} event(s))")
    for event_date in event_dates:
        alarm_date = event_date - timedelta(days=1)
        typer.echo(f"Workday: {event_date.isoformat()}; alarm: {alarm_date} 20:00")


def _demo_event(event_date: date) -> EventRecord:
    """Build one self-describing verification event with a prior-evening alarm."""
    alarm = Alarm(
        description="明天调休上班：这是 iPhone 订阅日历提醒验证事件。",
        purpose="adjusted-workday-evening",
    )
    return EventRecord(
        event_key=f"demo:adjusted-workday:{event_date.isoformat()}",
        calendar_kind=CalendarKind.CN_HOLIDAY,
        event_kind=EventKind.ADJUSTED_WORKDAY,
        summary="调休上班｜iOS VALARM 验证",
        description=(
            "此事件用于验证 VALARM 内的独立 UID 与 X-WR-ALARMUID。"
            "提醒应在设备本地时间的前一晚20:00出现；同时验证中文、逗号、分号、"
            "反斜杠\\和长文本的UTF-8字节折行。"
        ),
        start_date=event_date,
        end_date_exclusive=event_date + timedelta(days=1),
        alarms=[alarm],
        categories=["调休上班", "兼容性验证"],
        dtstamp=datetime.now(UTC),
    )


def _events_for(kind: CalendarKind, year: int) -> list[EventRecord]:
    """Load the dataset for one calendar and turn it into events."""
    if kind is CalendarKind.MEMORIAL:
        return build_memorial_events(load_anniversary_registry(), year)
    return build_holiday_events(load_holiday_dataset(kind, year))


@app.command()
def build(
    calendar: str = typer.Option(
        "all",
        "--calendar",
        "-c",
        help="Which feed to build: cn | gx | memorial | all",
    ),
    year: int | None = typer.Option(
        None,
        "--year",
        "-y",
        help="Calendar year to build; defaults to the current year",
    ),
    out: Path = typer.Option(Path("dist"), "--out", "-o", help="Output directory"),
) -> None:
    """Build one or more subscription feeds from the packaged datasets."""
    target_year = date.today().year if year is None else year
    if not 1949 <= target_year <= 2100:
        raise typer.BadParameter("year must be between 1949 and 2100")
    selected = list(CALENDAR_SPECS) if calendar == "all" else [calendar]
    unknown = [name for name in selected if name not in CALENDAR_SPECS]
    if unknown:
        raise typer.BadParameter(
            f"unknown calendar {unknown[0]!r}; choose from {', '.join(CALENDAR_SPECS)} or all"
        )

    failures = 0
    for name in selected:
        kind, calendar_name, pattern = CALENDAR_SPECS[name]
        feed = pattern.removesuffix("{year}.ics").rstrip("-") or name
        output = out / pattern.format(year=target_year)
        state_path = out / f"{feed}-{target_year}.state.json"
        try:
            previous = load_event_state(state_path)
            events = reconcile_events(
                previous,
                _events_for(kind, target_year),
                minimum_sequences=read_published_sequences(output),
            )
            artifact = write_calendar(
                events,
                calendar_name,
                output,
                calendar_kind=kind,
            )
            save_event_state(state_path, events)
            _record_publication(out, feed, target_year, "build", events, artifact)
        except (
            DatasetError,
            PublishGuardError,
            EventStateError,
            FeedSnapshotError,
            ICSValidationError,
        ) as error:
            failures += 1
            typer.echo(f"[FAILED] {name}: {error}", err=True)
            continue
        typer.echo(
            f"{artifact.path.name}: {artifact.event_count} events, {artifact.byte_count} bytes"
        )

    if failures:
        raise typer.Exit(code=1)


def _record_publication(
    out: Path,
    feed: str,
    year: int,
    action: str,
    events: list[EventRecord],
    artifact: CalendarArtifact,
) -> None:
    """Append one line to the feed's audit trail after a successful write.

    A build that reproduces the exact bytes already published adds no line: the
    audit trail records revisions, not heartbeats. Without this the state branch
    would gain a commit every scheduled run and say nothing new.
    """
    sequences = [event.sequence for event in events]
    digest = artifact.sha256 or hashlib.sha256(artifact.path.read_bytes()).hexdigest()
    append_publish_record(
        out / f"{feed}-{year}.revisions.jsonl",
        {
            "action": action,
            "feed": feed,
            "events": len(events),
            "sequence_min": min(sequences) if sequences else None,
            "sequence_max": max(sequences) if sequences else None,
            "ics_sha256": digest,
        },
        skip_if_unchanged=True,
    )


@app.command("f1-schedule")
def f1_schedule(
    year: int = typer.Option(..., "--year", "-y", help="F1 championship season"),
    out: Path = typer.Option(Path("dist"), "--out", "-o", help="Output directory"),
) -> None:
    """Build the F1 schedule from official pages with optional Jolpica checks."""
    output = out / f"f1-schedule-{year}.ics"
    state_path = out / f"f1-schedule-{year}.state.json"
    try:
        with F1OfficialClient() as official, JolpicaClient() as jolpica:
            sessions = load_official_schedule_with_optional_cross_check(
                year,
                official.fetch_schedule,
                jolpica,
            )
            previous = load_event_state(state_path)
            events = build_f1_schedule_events(
                sessions,
                previous=previous,
                minimum_sequences=read_published_sequences(output),
            )
            artifact = write_calendar(
                events,
                FEED_SPECS_BY_SLUG["f1-schedule"].calendar_name,
                output,
                calendar_kind=CalendarKind.F1_SCHEDULE,
            )
            save_event_state(state_path, events)
            _record_publication(out, "f1-schedule", year, "build", events, artifact)
    except (
        F1SourceError,
        F1ScheduleError,
        F1MetadataError,
        httpx.HTTPError,
        PublishGuardError,
        EventStateError,
        FeedSnapshotError,
        ICSValidationError,
    ) as error:
        typer.echo(f"[FAILED] f1-schedule: {error}", err=True)
        raise typer.Exit(code=1) from error
    typer.echo(f"{artifact.path.name}: {artifact.event_count} events, {artifact.byte_count} bytes")


def _race_local_date(session: F1Session) -> date:
    """Return the date the Grand Prix is held at the circuit, not in UTC."""
    return session.start_at_utc.astimezone(ZoneInfo(session.circuit_timezone)).date()


def _fetch_pole(
    results: F1ResultsClient,
    link: F1RoundLink,
    slug: str,
    *,
    sprint: bool = False,
) -> tuple[F1GridEntry | None, SourceReference | None]:
    """Fetch pole position from a qualifying classification.

    The pole-sitter is the fastest qualifier (position 1), which is not always
    the driver starting first after grid penalties. A page without a table yet
    yields ``(None, None)``; parse and transport failures propagate so the
    round is retried on the next run instead of publishing a pole-less report.
    """
    fetch = results.fetch_sprint_qualifying if sprint else results.fetch_qualifying
    fetched = fetch(link)
    if fetched is None:
        label = "sprint qualifying" if sprint else "qualifying"
        logger.warning("%s: %s classification not published yet", slug, label)
        return None, None
    entries, source = fetched
    leader = next(
        (entry for entry in entries if entry.position == "1"),
        None,
    )
    if leader is None:
        label = "sprint qualifying" if sprint else "qualifying"
        raise F1ResultsError(f"{slug}: {label} classification has no position 1")
    return leader.as_pole(), source


def _collect_round_report(
    *,
    year: int,
    session: F1Session,
    race_date: date,
    now_utc: datetime,
    links: dict[str, F1RoundLink],
    sprint_rounds: set[str],
    registry: FiaEventRegistry,
    results: F1ResultsClient,
    fia: FiaDocumentsClient,
) -> tuple[F1RaceReport | None, str | None]:
    """Fetch race, qualifying, sprint and FIA finality data for one round.

    Args:
        year: Championship season.
        session: Official race session metadata.
        race_date: Local race date at the circuit.
        now_utc: Current UTC instant used for the post-race listing grace window.
        links: Mapping from round slug to official results link.
        sprint_rounds: Set of round slugs that include a sprint race.
        registry: Reviewed FIA event title registry and slug aliases.
        results: Official F1 results HTTP client.
        fia: FIA decision documents HTTP client.

    Returns:
        ``(report, None)`` when complete, ``(None, None)`` when the round is not
        published yet (clean skip), or ``(None, error_message)`` on failure.
    """
    slug = session.event_id
    link = links.get(slug) or links.get(registry.aliases.get(slug, ""))
    if link is None:
        grace_deadline = (session.end_at_utc or session.start_at_utc) + _RESULTS_GRACE_PERIOD
        if now_utc <= grace_deadline:
            typer.echo(f"[SKIP] {slug}: official results page not listed yet")
            return None, None
        return None, "no official results page"
    try:
        fetched = results.fetch_race_result(link)
    except (F1ResultsError, httpx.HTTPError) as error:
        return None, str(error)
    if fetched is None:
        typer.echo(f"[SKIP] {slug}: classification not published yet")
        return None, None
    entries, result_source = fetched
    if not entries:
        # 官网会提前建好成绩页但留空（如比赛日前一天），此时是干净跳过，
        # 不能把空列表传给 F1RaceReport（results 要求至少 1 项）而误报失败。
        typer.echo(f"[SKIP] {slug}: classification page is empty (not published yet)")
        return None, None

    try:
        pole, pole_source = _fetch_pole(results, link, slug)
    except (F1ResultsError, httpx.HTTPError) as error:
        return None, f"qualifying unavailable: {error}"

    sprint_entries: list[F1ResultEntry] = []
    sprint_source: SourceReference | None = None
    sprint_pole: F1GridEntry | None = None
    sprint_pole_source: SourceReference | None = None
    if slug in sprint_rounds:
        try:
            sprint_fetched = results.fetch_sprint_results(link)
        except (F1ResultsError, httpx.HTTPError) as error:
            return None, f"sprint unavailable: {error}"
        if sprint_fetched is None:
            return None, "sprint weekend has no sprint classification"
        sprint_entries, sprint_source = sprint_fetched
        if not sprint_entries:
            return None, "sprint classification page is empty"
        try:
            sprint_pole, sprint_pole_source = _fetch_pole(results, link, slug, sprint=True)
        except (F1ResultsError, httpx.HTTPError) as error:
            return None, f"sprint qualifying unavailable: {error}"

    fia_title = registry.title_for(slug)
    if fia_title is None:
        return None, "no reviewed FIA event title"
    try:
        status, fia_url = race_classification_status(fia.fetch_event_documents(year, fia_title))
    except (FiaDocumentsError, httpx.HTTPError) as error:
        return None, f"FIA documents unavailable: {error}"
    if status is ResultStatus.NOT_AVAILABLE:
        status, fia_url = ResultStatus.PROVISIONAL, None

    try:
        report = F1RaceReport(
            season=year,
            event_id=slug,
            grand_prix_name=fia_title,
            official_name=session.grand_prix_name,
            race_date=race_date,
            status=status,
            results=entries,
            result_source=result_source,
            pole=pole,
            pole_source=pole_source,
            sprint_results=sprint_entries,
            sprint_source=sprint_source,
            sprint_pole=sprint_pole,
            sprint_pole_source=sprint_pole_source,
            fia_classification_url=fia_url,
        )
    except ValueError as error:
        return None, f"invalid report data: {error}"
    return report, None


@app.command("f1-report")
def f1_report(
    year: int = typer.Option(..., "--year", "-y", help="F1 championship season"),
    event: list[str] = typer.Option(
        [],
        "--event",
        "-e",
        help="Event slug to refresh; repeatable. Defaults to every completed round.",
    ),
    out: Path = typer.Option(Path("dist"), "--out", "-o", help="Output directory"),
) -> None:
    """Build alarm-free race reports backed by FIA finality evidence."""
    output = out / f"f1-reports-{year}.ics"
    state_path = out / f"f1-reports-{year}.state.json"
    failures: list[str] = []
    reports: list[F1RaceReport] = []
    try:
        with (
            F1OfficialClient() as official,
            F1ResultsClient() as results,
            FiaDocumentsClient() as fia,
        ):
            registry = load_fia_event_registry(year)
            sessions = official.fetch_schedule(year)
            races = {
                session.event_id: session
                for session in sessions
                if session.session_kind is SessionKind.RACE
            }
            sprint_rounds = {
                session.event_id
                for session in sessions
                if session.session_kind is SessionKind.SPRINT
            }
            unique_events = list(dict.fromkeys(event))
            if unique_events:
                unknown = [slug for slug in unique_events if slug not in races]
                if unknown:
                    raise typer.BadParameter(
                        f"unknown event {unknown[0]!r}; known rounds: {', '.join(sorted(races))}"
                    )
                targets = [races[slug] for slug in unique_events]
            else:
                targets = sorted(races.values(), key=lambda session: session.start_at_utc)

            previous = load_event_state(state_path)
            now_utc = _utc_now()
            links = (
                {link.event_id: link for link in results.fetch_round_links(year)}
                if any(session.start_at_utc <= now_utc for session in targets)
                else {}
            )

            for session in targets:
                slug = session.event_id
                race_date = _race_local_date(session)
                if session.start_at_utc > now_utc:
                    typer.echo(f"[SKIP] {slug}: race on {race_date} has not run yet")
                    continue
                report, failure = _collect_round_report(
                    year=year,
                    session=session,
                    race_date=race_date,
                    now_utc=now_utc,
                    links=links,
                    sprint_rounds=sprint_rounds,
                    registry=registry,
                    results=results,
                    fia=fia,
                )
                if failure is not None:
                    failures.append(slug)
                    typer.echo(f"[FAILED] {slug}: {failure}", err=True)
                    continue
                if report is None:
                    continue
                reports.append(report)
                sprint_note = (
                    f", sprint: {len(report.sprint_results)}" if report.sprint_results else ""
                )
                pole_note = f", pole: {report.pole.driver}" if report.pole is not None else ""
                typer.echo(
                    f"{slug}: {report.status.value}, {report.classified_count} classified"
                    f"{sprint_note}{pole_note}, {report.race_date}"
                )

            if not reports and not previous:
                if failures:
                    typer.echo(f"rounds with failures: {', '.join(failures)}", err=True)
                    raise typer.Exit(code=1)
                typer.echo("[SKIP] no completed round has a published classification yet")
                return

            events = build_f1_report_events(
                reports,
                previous=previous,
                minimum_sequences=read_published_sequences(output),
            )
            artifact = write_calendar(
                events,
                FEED_SPECS_BY_SLUG["f1-reports"].calendar_name,
                output,
                calendar_kind=CalendarKind.F1_REPORT,
            )
            save_event_state(state_path, events)
            _record_publication(out, "f1-reports", year, "build", events, artifact)
    except (
        F1SourceError,
        F1ResultsError,
        FiaDocumentsError,
        F1ReportError,
        F1MetadataError,
        EventStateError,
        FeedSnapshotError,
        PublishGuardError,
        ICSValidationError,
        httpx.HTTPError,
    ) as error:
        typer.echo(f"[FAILED] f1-report: {error}", err=True)
        raise typer.Exit(code=1) from error

    typer.echo(f"{artifact.path.name}: {artifact.event_count} events, {artifact.byte_count} bytes")
    if failures:
        typer.echo(f"rounds with failures: {', '.join(failures)}", err=True)
        raise typer.Exit(code=1)


ROLLBACK_FEEDS: dict[str, tuple[CalendarKind, str, str]] = {
    spec.slug: (spec.kind, f"{spec.slug}-{{year}}", spec.calendar_name)
    for spec in FEED_SPECS
}


@app.command("sync-floors")
def sync_floors(
    base_url: str = typer.Option(..., "--base-url", help="Published HTTPS base URL"),
    year: list[int] = typer.Option(
        [],
        "--year",
        "-y",
        help="Year(s) to sync from the live site; defaults to local ICS files or current year",
    ),
    out: Path = typer.Option(Path("dist"), "--out", "-o", help="Output directory"),
) -> None:
    """Pull higher SEQUENCE baselines from the live published feeds."""
    if year:
        targets = [
            spec.filename_pattern.format(year=target_year)
            for target_year in dict.fromkeys(year)
            for spec in FEED_SPECS
        ]
    else:
        existing = sorted(path.name for path in out.glob("*.ics")) if out.is_dir() else []
        targets = existing or [
            spec.filename_pattern.format(year=date.today().year) for spec in FEED_SPECS
        ]
    synced = 0
    try:
        for filename in targets:
            if sync_remote_feed_floor(base_url, filename, out / filename):
                synced += 1
                typer.echo(f"[SYNCED] {filename}")
    except ValueError as error:
        typer.echo(f"[FAILED] sync-floors: {error}", err=True)
        raise typer.Exit(code=1) from error
    typer.echo(f"sync-floors complete: {synced} feed(s) updated")


@app.command("rollback")
def rollback(
    feed: str = typer.Option(..., "--feed", help="Feed to roll back; run --help to see choices"),
    year: int = typer.Option(..., "--year", "-y", help="Season being rolled back"),
    from_state: Path = typer.Option(
        ...,
        "--from-state",
        help="Older state snapshot, e.g. written by 'git show <sha>:<feed>-<year>.state.json'",
    ),
    out: Path = typer.Option(Path("dist"), "--out", "-o", help="Output directory"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print the planned revision numbers without writing"
    ),
    cancel_extra: bool = typer.Option(
        False,
        "--cancel-extra",
        help="Mark events absent from the snapshot as STATUS:CANCELLED tombstones",
    ),
    allow_shrink: bool = typer.Option(
        False,
        "--allow-shrink",
        help="Bypass the 34% shrink guardrail for explicit emergency rollbacks",
    ),
) -> None:
    """Republish an older snapshot as a new revision instead of rewinding SEQUENCE."""
    spec = ROLLBACK_FEEDS.get(feed)
    if spec is None:
        raise typer.BadParameter(f"unknown feed {feed!r}; choose from {', '.join(ROLLBACK_FEEDS)}")
    if not from_state.is_file():
        raise typer.BadParameter(f"snapshot not found: {from_state}")
    kind, pattern, calendar_name = spec
    stem = pattern.format(year=year)
    output = out / f"{stem}.ics"
    state_path = out / f"{stem}.state.json"

    try:
        current = load_event_state(state_path)
        snapshot = load_event_state(from_state)
        events = rollback_to_snapshot(
            snapshot,
            current,
            calendar_kind=kind,
            minimum_sequences=read_published_sequences(output),
            cancel_extra=cancel_extra,
        )
        if dry_run:
            current_by_key = {event.event_key: event for event in current}
            for event in events:
                old = current_by_key.get(event.event_key)
                before = old.sequence if old is not None else "new"
                status = f" [{event.status.value}]" if cancel_extra else ""
                typer.echo(
                    f"[DRY] {event.event_key}: SEQUENCE {before} -> {event.sequence}{status}"
                )
            return
        artifact = write_calendar(
            events,
            calendar_name,
            output,
            calendar_kind=kind,
            allow_shrink=allow_shrink,
        )
        save_event_state(state_path, events)
        _record_publication(out, feed, year, "rollback", events, artifact)
    except (
        EventStateError,
        FeedSnapshotError,
        RollbackError,
        PublishGuardError,
        ICSValidationError,
    ) as error:
        typer.echo(f"[FAILED] rollback: {error}", err=True)
        raise typer.Exit(code=1) from error

    typer.echo(
        f"{artifact.path.name}: rolled back to {from_state.name}, "
        f"{artifact.event_count} events, {artifact.byte_count} bytes"
    )


if __name__ == "__main__":
    app()
