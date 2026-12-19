"""End-to-end rollback: restore an older snapshot without rewinding SEQUENCE."""

import shutil
from pathlib import Path

from typer.testing import CliRunner

from panorama_calendar.cli import app
from panorama_calendar.models import F1ResultEntry
from panorama_calendar.sources.f1_results import F1ResultsClient
from tests.integration.test_f1_report_cli import (
    RESULT_URL,
    _source,
    _wire_offline_sources,
)

CORRECTED_RESULTS = [
    F1ResultEntry(
        position="1",
        car_number="16",
        driver="Charles Leclerc",
        team="Ferrari",
        laps=71,
        time_or_status="1:37:00.000",
        points=25,
    )
]


def _build(runner: CliRunner, out: Path) -> None:
    result = runner.invoke(app, ["f1-report", "--year", "2026", "--out", str(out)])
    assert result.exit_code == 0, result.output


def _prepare_two_revisions(
    tmp_path: Path,
    monkeypatch: object,
) -> tuple[CliRunner, Path]:
    """Build once, keep that snapshot, then publish a corrected classification."""
    _wire_offline_sources(monkeypatch)
    runner = CliRunner()
    _build(runner, tmp_path)
    snapshot = tmp_path / "revision-1.state.json"
    shutil.copy(tmp_path / "f1-reports-2026.state.json", snapshot)

    monkeypatch.setattr(  # type: ignore[attr-defined]
        F1ResultsClient,
        "fetch_race_result",
        lambda self, round_link: (CORRECTED_RESULTS, _source(RESULT_URL)),
    )
    _build(runner, tmp_path)
    return runner, snapshot


def test_rollback_republishes_old_content_with_a_higher_sequence(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """The feed returns to the old facts and clients still see a new revision."""
    runner, snapshot = _prepare_two_revisions(tmp_path, monkeypatch)
    changed = (tmp_path / "f1-reports-2026.ics").read_bytes()
    assert b"SEQUENCE:1" in changed
    assert b"Charles Leclerc" in changed

    result = runner.invoke(
        app,
        [
            "rollback",
            "--feed",
            "f1-reports",
            "--year",
            "2026",
            "--from-state",
            str(snapshot),
            "--out",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0, result.output
    data = (tmp_path / "f1-reports-2026.ics").read_bytes()
    assert b"SEQUENCE:2" in data
    unfolded = data.decode("utf-8").replace("\r\n ", "")
    assert "Max Verstappen" in unfolded
    # The corrected P1 is gone; Leclerc still appears as the pole-sitter.
    assert "🏅 P1 16 LEC" not in unfolded
    state = (tmp_path / "f1-reports-2026.state.json").read_text(encoding="utf-8")
    assert '"sequence": 2' in state


def test_rollback_dry_run_reports_without_touching_the_feed(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """A rehearsal prints the planned numbers and leaves the files byte-identical."""
    runner, snapshot = _prepare_two_revisions(tmp_path, monkeypatch)
    before = (tmp_path / "f1-reports-2026.ics").read_bytes()

    result = runner.invoke(
        app,
        [
            "rollback",
            "--feed",
            "f1-reports",
            "--year",
            "2026",
            "--from-state",
            str(snapshot),
            "--out",
            str(tmp_path),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "[DRY]" in result.output
    assert "SEQUENCE 1 -> 2" in result.output
    assert (tmp_path / "f1-reports-2026.ics").read_bytes() == before


def test_rollback_rejects_an_unknown_feed(tmp_path: Path) -> None:
    """Typos cannot roll back the wrong subscription."""
    result = CliRunner().invoke(
        app,
        [
            "rollback",
            "--feed",
            "f1-schedule-backup",
            "--year",
            "2026",
            "--from-state",
            str(tmp_path / "any.json"),
            "--out",
            str(tmp_path),
        ],
    )

    assert result.exit_code != 0


def test_rollback_requires_an_existing_snapshot(tmp_path: Path) -> None:
    """A missing snapshot is a parameter error, not a silent no-op."""
    result = CliRunner().invoke(
        app,
        [
            "rollback",
            "--feed",
            "f1-reports",
            "--year",
            "2026",
            "--from-state",
            str(tmp_path / "missing.json"),
            "--out",
            str(tmp_path),
        ],
    )

    assert result.exit_code != 0
    assert "snapshot not found" in result.output


def test_rollback_cancel_extra_flag(tmp_path: Path) -> None:
    """Passing --cancel-extra turns extra current events into CANCELLED tombstones."""
    from datetime import date

    from panorama_calendar.models import CalendarKind, EventKind, EventRecord
    from panorama_calendar.services.event_state import load_event_state, save_event_state

    runner = CliRunner()
    assert runner.invoke(
        app, ["build", "--calendar", "cn", "--year", "2026", "--out", str(tmp_path)]
    ).exit_code == 0
    state_path = tmp_path / "cn-holidays-2026.state.json"
    snapshot = tmp_path / "before.state.json"
    shutil.copy(state_path, snapshot)

    current = load_event_state(state_path)
    extra = EventRecord(
        event_key="cn:2026:extra:test",
        calendar_kind=CalendarKind.CN_HOLIDAY,
        event_kind=EventKind.ADJUSTED_WORKDAY,
        summary="临时加班测试",
        start_date=date(2026, 12, 20),
        end_date_exclusive=date(2026, 12, 21),
        sequence=0,
    )
    save_event_state(state_path, [*current, extra])

    result = runner.invoke(
        app,
        [
            "rollback",
            "--feed",
            "cn-holidays",
            "--year",
            "2026",
            "--from-state",
            str(snapshot),
            "--out",
            str(tmp_path),
            "--cancel-extra",
        ],
    )
    assert result.exit_code == 0, result.output
    ics = (tmp_path / "cn-holidays-2026.ics").read_text(encoding="utf-8")
    assert "STATUS:CANCELLED" in ics
    assert "SEQUENCE:1" in ics


def test_rollback_allow_shrink_flag(tmp_path: Path) -> None:
    """--allow-shrink lets an explicit rollback bypass the 34% shrink guardrail."""
    from datetime import date

    from panorama_calendar.ics import render_calendar
    from panorama_calendar.models import CalendarKind, EventKind, EventRecord

    runner = CliRunner()
    assert runner.invoke(
        app, ["build", "--calendar", "cn", "--year", "2026", "--out", str(tmp_path)]
    ).exit_code == 0
    state_path = tmp_path / "cn-holidays-2026.state.json"
    snapshot = tmp_path / "before.state.json"
    shutil.copy(state_path, snapshot)
    dummy_events = [
        EventRecord(
            event_key=f"cn:2026:dummy:{idx}",
            calendar_kind=CalendarKind.CN_HOLIDAY,
            event_kind=EventKind.ADJUSTED_WORKDAY,
            summary=f"占位事件 {idx}",
            start_date=date(2026, 12, 1),
            end_date_exclusive=date(2026, 12, 2),
            sequence=0,
        )
        for idx in range(30)
    ]
    (tmp_path / "cn-holidays-2026.ics").write_bytes(
        render_calendar(dummy_events, "全国假期")
    )

    args = [
        "rollback",
        "--feed",
        "cn-holidays",
        "--year",
        "2026",
        "--from-state",
        str(snapshot),
        "--out",
        str(tmp_path),
    ]
    blocked = runner.invoke(app, args)
    assert blocked.exit_code == 1
    assert "dropped" in blocked.output

    allowed = runner.invoke(app, [*args, "--allow-shrink"])
    assert allowed.exit_code == 0, allowed.output


def test_rollback_help_uses_root_state_path() -> None:
    """The CLI help points at the root of the state branch, not dist/."""
    result = CliRunner().invoke(
        app,
        ["rollback", "--help"],
        env={"COLUMNS": "240", "NO_COLOR": "1"},
    )
    assert result.exit_code == 0
    compact = " ".join(result.output.replace("│", " ").split())
    assert "git show <sha>:<feed>-<year>.state.json" in compact
    assert ":dist/" not in compact
