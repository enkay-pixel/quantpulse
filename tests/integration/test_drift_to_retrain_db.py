"""From a drift reading to a retrain request, through the rows actually stored.

The measurement's tests read its report, and the sensor's tests write their own rows, so nothing
checked the row in between: storing `drifted = false` every time would silence the trigger for
good, and look like a calm market. These follow one reading through the table, and test the
query behind "the champion changed", which the sensor's own test replaces.
"""

import datetime as dt

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

import dagster as dg
from quantpulse.db import DriftMetric, ModelRun
from quantpulse.features.engineering import FEATURE_COLUMNS
from quantpulse.monitoring.drift import compute_drift, store_drift_report
from quantpulse.orchestration.definitions import defs, drift_retrain_sensor

pytestmark = pytest.mark.integration

TODAY = dt.date(2026, 8, 11)
FIRST = TODAY - dt.timedelta(days=2)


def _evaluate(retrain: tuple[str, str] | None = None) -> dg.SensorResult:
    """Evaluate the sensor, after a drift retrain with this run_key and final event, if any.

    The retrain starts and ends through its events, as a real one does. A run created already
    finished has no start time, and the sensor would fall back to when it was created.
    """
    job = defs.resolve_job_def("training_job")
    with dg.DagsterInstance.ephemeral() as instance:
        if retrain:
            key, end = retrain
            tags = {"trigger": "drift", "exchange": key.split("-")[2], "dagster/run_key": key}
            starting = dg.DagsterRunStatus.STARTING
            run = instance.create_run_for_job(job_def=job, status=starting, tags=tags)
            for kind in ("PIPELINE_START", end):
                event = dg.DagsterEvent(event_type_value=kind, job_name=job.name)
                instance.report_dagster_event(event, run_id=run.run_id)
            (record,) = instance.get_run_records()
            assert record.start_time, "the stand-in retrain must have a start, as a real one does"
        return drift_retrain_sensor(dg.build_sensor_context(instance=instance))


@pytest.mark.parametrize(("moved", "retrain"), [(3, False), (4, True)])
def test_a_reading_reaches_the_retrain_trigger_as_measured(
    db_engine: Engine, moved: int, retrain: bool
) -> None:
    """At 30% or more of the 13 inputs the model is retrained early: 3 are 23%, 4 are 31%.

    Every input's shift and flag, and the share and its flag, are stored as the report has them,
    for the market and the day that were measured.
    """
    calm = pd.DataFrame({c: np.arange(1000.0) for c in FEATURE_COLUMNS})
    recent = calm.copy()
    recent[list(FEATURE_COLUMNS[:moved])] += 1e4
    report = compute_drift(calm, recent, TODAY)
    with Session(db_engine) as session:
        store_drift_report(session, report, "XJSE")
        session.commit()
        stored = {
            (m.exchange, m.date, m.metric_name): (m.value, m.drifted)
            for m in session.scalars(select(DriftMetric))
        }

    expected = {("XJSE", TODAY, f"psi:{f.feature}"): (f.psi, f.drifted) for f in report.features}
    expected["XJSE", TODAY, "share_drifted"] = (report.share_drifted, retrain)
    assert stored == expected
    requested = [r.tags["exchange"] for r in _evaluate().run_requests or []]
    assert requested == (["XJSE"] if retrain else [])


def _persisting_drift(session: Session) -> None:
    """London drifting for three days, first on FIRST."""
    for offset in range(3):
        session.add(
            DriftMetric(
                date=TODAY - dt.timedelta(days=offset),
                exchange="XLON",
                feature_version="v1",
                metric_name="share_drifted",
                value=0.308,
                drifted=True,
            )
        )


@pytest.mark.parametrize(
    ("exchange", "decision", "hours", "reopens"),
    [
        pytest.param("XLON", "promoted", 1, True, id="promoted-since"),
        pytest.param("XLON", "promoted", -1, False, id="promoted-before-the-retrain"),
        pytest.param("XLON", "rejected", 1, False, id="rejected-since"),
        pytest.param("XJSE", "promoted", 1, False, id="another-market-promoted"),
    ],
)
def test_only_a_promotion_in_this_market_since_the_retrain_reopens_the_trigger(
    db_engine: Engine, exchange: str, decision: str, hours: int, reopens: bool
) -> None:
    """A drift retrain fires once per drift episode per champion.

    The drift has been retrained for, and one training decision is recorded around that retrain.
    Dagster starts the retrain at the current time, so the decision is placed relative to now.
    """
    with Session(db_engine) as session:
        _persisting_drift(session)
        when = dt.datetime.now(dt.UTC) + dt.timedelta(hours=hours)
        session.add(
            ModelRun(run_type="train", exchange=exchange, decision=decision, created_at=when)
        )
        session.commit()
    result = _evaluate((f"drift-retrain-XLON-{FIRST}", "PIPELINE_SUCCESS"))
    requested = [r.tags["exchange"] for r in result.run_requests or []]
    assert requested == (["XLON"] if reopens else [])


def test_a_failed_drift_retrain_does_not_use_up_the_episode(db_engine: Engine) -> None:
    """The sensor refits a market once per drift episode, and a crashed run refitted nothing."""
    with Session(db_engine) as session:
        _persisting_drift(session)
        session.commit()
    result = _evaluate((f"drift-retrain-XLON-{FIRST}", "PIPELINE_FAILURE"))
    assert [r.tags["exchange"] for r in result.run_requests or []] == ["XLON"]
