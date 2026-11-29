"""A capture refused off-hours must not take the rest of the processing run with it.

dbt depends on `option_chains`, so a failure there skips the marts. Refusing is right, and no retry
can help; failing is what cost the marts a day on 2026-11-03. The refusal still has to be seen,
because a missed capture cannot be fetched again, and any other failure still has to fail.

The night after a NYSE holiday is the exception: there was no session to capture, so a refusal
then is not a miss unless the session before it is (Thanksgiving, 2026-11-27).
"""

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

import dagster as dg
from quantpulse.options.ingest import EmptyUniverseSnapshotError, OffHoursSnapshotError
from quantpulse.orchestration import assets

SESSION = dt.date(2026, 11, 25)  # a Wednesday NYSE traded
THANKSGIVING = dt.date(2026, 11, 26)  # closed; the session before it is SESSION


@contextmanager
def _session() -> Iterator[MagicMock]:
    yield MagicMock()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    recorded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(assets, "get_session", _session)
    monkeypatch.setattr("quantpulse.data.universe.options_tickers", lambda session: ["AAPL"])
    monkeypatch.setattr("quantpulse.options.book.held_contracts", lambda session: {})
    monkeypatch.setattr(
        "quantpulse.monitoring.alerts.record_failure",
        lambda job, run, error: recorded.append((job, run, error)),
    )
    _today(monkeypatch, SESSION)
    return recorded


def _today(monkeypatch: pytest.MonkeyPatch, day: dt.date) -> None:
    """Pin the gate's clock. The real `is_trading_day` decides, so the holiday is the library's."""
    monkeypatch.setattr("quantpulse.data.calendar.market_today", lambda exchange=None: day)
    monkeypatch.setattr(
        "quantpulse.data.calendar.last_closed_session",
        lambda now=None, exchange=None: SESSION,
    )


def _last_snapshot(monkeypatch: pytest.MonkeyPatch, coverage: float | None) -> list[dt.date]:
    """Stub the coverage query: None is a complete snapshot, a number is a thin or missing one."""
    asked: list[dt.date] = []

    def incomplete(day: dt.date, exchange: str = "XNYS") -> float | None:
        asked.append(day)
        return coverage

    monkeypatch.setattr("quantpulse.orchestration.catchup.option_snapshot_incomplete", incomplete)
    return asked


def _capture_raises(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def capture(*_args: object, **_kwargs: object) -> int:
        raise error

    monkeypatch.setattr("quantpulse.options.ingest.snapshot_option_chains", capture)


def test_an_off_hours_refusal_finishes_the_step_and_raises_the_alert(
    alerts: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_raises(monkeypatch, OffHoursSnapshotError("before the close"))
    asked = _last_snapshot(monkeypatch, None)
    result = dg.materialize_to_memory([assets.option_chains], selection=["option_chains"])
    assert result.success, "a failed step here skips dbt"
    assert "before the close" in str(
        result.asset_materializations_for_node("option_chains")[0].metadata["skipped"]
    )
    assert len(alerts) == 1, "a missed capture must still be seen"
    assert alerts[0][0] == "option_chains"
    assert "before the close" in alerts[0][2]
    assert not asked, "on a session day a refusal is a miss, whatever the last snapshot holds"


def test_the_night_after_a_us_holiday_finishes_without_an_alert(
    alerts: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _today(monkeypatch, THANKSGIVING)
    _capture_raises(monkeypatch, OffHoursSnapshotError("before the close"))
    asked = _last_snapshot(monkeypatch, None)
    result = dg.materialize_to_memory([assets.option_chains], selection=["option_chains"])
    assert result.success
    assert not alerts, "no session traded, so nothing was missed"
    assert asked == [SESSION], "it is the session before the holiday that must be complete"
    skipped = str(result.asset_materializations_for_node("option_chains")[0].metadata["skipped"])
    assert "not a NYSE session" in skipped


def test_a_holiday_after_a_missed_capture_still_raises_the_alert(
    alerts: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _today(monkeypatch, THANKSGIVING)
    _capture_raises(monkeypatch, OffHoursSnapshotError("before the close"))
    _last_snapshot(monkeypatch, 0.0)  # the stack was down the evening before the holiday
    result = dg.materialize_to_memory([assets.option_chains], selection=["option_chains"])
    assert result.success, "a failed step here skips dbt"
    assert len(alerts) == 1, "the session before the holiday is a permanent hole"


def test_a_real_capture_failure_still_fails_the_run(
    alerts: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_raises(monkeypatch, EmptyUniverseSnapshotError("no chain for any ticker"))
    result = dg.materialize_to_memory(
        [assets.option_chains], selection=["option_chains"], raise_on_error=False
    )
    assert not result.success
    assert not alerts, "the failure sensor raises this one's alert"
