"""Spec tests for transaction taxes on the scoring paths: P15 and P16.

Written from docs/specs/transaction-taxes.md alone. Each test runs the real production function
for every market in EXCHANGES. As the spec's Interface says, the stubs are the promotion gate's:
the dataset, tuning, training, the registry and the session. `score_holdout` and
`standing_competitor_metrics` are recorders: they note the arguments each call bound, with
defaults filled in, and call through to the real function.
"""

from __future__ import annotations

import copy
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quantpulse.ml.baselines as baselines
import quantpulse.ml.pipeline as pipeline
import quantpulse.ml.shadow as shadow
from quantpulse.data.calendar import EXCHANGES
from quantpulse.features.engineering import FEATURE_COLUMNS, LABEL_COLUMN

ROW = ["date", "ticker"]
N_DAYS, N_TICKERS, HOLDOUT_DAYS = 80, 20, 30
MARKETS = sorted(EXCHANGES)


def _panel() -> pd.DataFrame:
    """A panel with every feature column, the label, and the (date, ticker) grain."""
    rng = np.random.default_rng(5)
    rows = N_DAYS * N_TICKERS
    data: dict[str, Any] = {c: rng.normal(size=rows) for c in FEATURE_COLUMNS}
    data[LABEL_COLUMN] = rng.normal(scale=0.02, size=rows)
    data["ticker"] = [f"T{i % N_TICKERS}" for i in range(rows)]
    data["date"] = pd.to_datetime("2026-01-05") + pd.to_timedelta(
        np.arange(rows) // N_TICKERS, unit="D"
    )
    return pd.DataFrame(data)


def _holdout(panel: pd.DataFrame, seed: int) -> pd.DataFrame:
    """The panel's last days with a `pred` column, as a trained model would return them."""
    dates = sorted(panel["date"].unique())
    holdout = panel[panel["date"].isin(dates[-HOLDOUT_DAYS:])].reset_index(drop=True)
    holdout["pred"] = np.random.default_rng(seed).normal(size=len(holdout))
    return holdout


class _Model:
    """A model the stubs hand around."""

    def __init__(self, name: str) -> None:
        self.name = name

    def predict(self, frame: pd.DataFrame) -> np.ndarray:
        return np.random.default_rng(17).normal(size=len(frame))

    def __repr__(self) -> str:
        return f"<{self.name}>"


class _Version:
    def __init__(self, version: str) -> None:
        self.version = version
        self.run_id = f"run{version}"


class _Scalars:
    def first(self) -> None:
        return None


class _Session:
    """Just enough of a Session: finds no earlier row and records what is added."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    def scalars(self, _query: object) -> _Scalars:
        return _Scalars()

    def add(self, row: Any) -> None:
        self.added.append(row)


@dataclass
class Call:
    """One recorded call: every argument it bound, defaults included, and its frame."""

    arguments: dict[str, Any]
    frame: pd.DataFrame


@dataclass
class Calls:
    scored: list[Call] = field(default_factory=list)  # every score_holdout call
    competitor: list[Call] = field(default_factory=list)  # standing_competitor_metrics


Note = Callable[[dict[str, Any]], None]


def _recorder(real: Callable[..., Any], note: Note) -> Callable[..., Any]:
    """Wrap `real`: bind its arguments by parameter name with defaults, copy them, note them,
    then call it."""
    signature = inspect.signature(real)

    def record(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        note(copy.deepcopy(dict(bound.arguments)))
        return real(*args, **kwargs)

    return record


def _record_into(into: list[Call]) -> Note:
    def note(arguments: dict[str, Any]) -> None:
        into.append(Call(arguments, arguments["holdout"]))

    return note


def _record_scoring(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    monkeypatch.setattr(
        pipeline, "score_holdout", _recorder(pipeline.score_holdout, _record_into(calls.scored))
    )
    monkeypatch.setattr(
        pipeline,
        "standing_competitor_metrics",
        _recorder(pipeline.standing_competitor_metrics, _record_into(calls.competitor)),
    )


def _carries(frame: pd.DataFrame, holdout: pd.DataFrame) -> bool:
    """Whether `frame` holds the holdout's own predictions, row for row by (date, ticker)."""
    expected = holdout.set_index(ROW)["pred"].reindex(pd.MultiIndex.from_frame(frame[ROW]))
    return bool(np.array_equal(frame["pred"].to_numpy(), expected.to_numpy()))


def _assert_every_call_passes(calls: list[Call], code: str, prop: str, name: str) -> None:
    assert calls, f"{prop}: {name} was never called for {code}"
    for n, call in enumerate(calls):
        passed = call.arguments.get("exchange", "<no exchange argument>")
        assert passed == code, f"{prop}: {code}'s {name} call {n} scored with exchange={passed!r}"


# --- P15: train_evaluate_promote -----------------------------------------------------------------


@dataclass
class GateRun:
    code: str
    has_champion: bool
    candidate: pd.DataFrame  # the candidate's holdout, as training returned it
    champion: pd.DataFrame  # the same rows as the champion predicts them
    calls: Calls


MARKET_RUNS = [(code, has) for code in MARKETS for has in (False, True)]


@pytest.fixture(
    params=MARKET_RUNS,
    ids=[f"{code}-{'champion' if has else 'no-champion'}" for code, has in MARKET_RUNS],
)
def gate_run(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> GateRun:
    code, has_champion = request.param
    panel = _panel()
    candidate = _holdout(panel, seed=13)
    champion_view = _holdout(panel, seed=29)
    champion_preds = champion_view.set_index(ROW)["pred"]
    rec = GateRun(code, has_champion, candidate.copy(), champion_view, Calls())

    # Stubs: the points the spec says may be replaced, and nothing else.
    monkeypatch.setattr(pipeline, "build_dataset", lambda *a, **k: panel.copy())
    monkeypatch.setattr(
        pipeline, "tune_hyperparameters", lambda *a, **k: {"objective": "regression"}
    )
    monkeypatch.setattr(
        pipeline, "train_final_model", lambda *a, **k: (_Model("candidate"), candidate.copy())
    )

    def predict_with(_model: object, frame: pd.DataFrame) -> np.ndarray:
        return champion_preds.reindex(pd.MultiIndex.from_frame(frame[ROW])).to_numpy()

    champion = (_Model("champion"), _Version("3")) if has_champion else None
    monkeypatch.setattr(pipeline.registry, "log_candidate", lambda *a, **k: _Version("9"))
    monkeypatch.setattr(pipeline.registry, "load_champion", lambda *a, **k: champion)
    monkeypatch.setattr(pipeline.registry, "predict_with", predict_with)
    monkeypatch.setattr(pipeline.registry, "training_span", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.registry, "promote", lambda *a, **k: None)
    _record_scoring(monkeypatch, rec.calls)

    pipeline.train_evaluate_promote(object(), _Session(), exchange=code)  # type: ignore[arg-type]
    return rec


def test_p15_every_scoring_call_in_a_retrain_passes_the_market(gate_run: GateRun) -> None:
    """P15. "In `train_evaluate_promote` for market `X`, every `score_holdout` and
    `standing_competitor_metrics` call passes `exchange=X`. That covers the candidate, the
    re-scored champion and the momentum baseline, with or without a champion, for every market in
    `EXCHANGES`.\""""
    calls, code = gate_run.calls, gate_run.code
    assert any(_carries(c.frame, gate_run.candidate) for c in calls.scored), (
        f"P15: {code}'s candidate was never scored"
    )
    if gate_run.has_champion:
        assert any(_carries(c.frame, gate_run.champion) for c in calls.scored), (
            f"P15: {code} has a champion, but it was never re-scored"
        )
    _assert_every_call_passes(calls.scored, code, "P15", "score_holdout")
    _assert_every_call_passes(calls.competitor, code, "P15", "standing_competitor_metrics")


# --- P16: the shadow run and the baseline report -------------------------------------------------


@pytest.mark.parametrize("code", MARKETS)
def test_p16_the_shadow_run_scores_in_its_market(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """P16. "`shadow.record_shadow(engine, session, X)` and
    `baselines.compare_baselines(engine, exchange=X)` score with `exchange=X`.\""""
    panel = _panel()
    holdout = _holdout(panel, seed=13)
    calls = Calls()
    monkeypatch.setattr(pipeline, "build_dataset", lambda *a, **k: panel.copy())
    monkeypatch.setattr(shadow, "train_final_model", lambda *a, **k: (None, holdout.copy()))
    _record_scoring(monkeypatch, calls)
    session = _Session()

    shadow.record_shadow(object(), session, code)  # type: ignore[arg-type]

    assert session.added, f"P16: {code}'s shadow run recorded nothing"
    assert any(_carries(c.frame, holdout) for c in calls.scored), (
        f"P16: {code}'s shadow holdout was never scored"
    )
    _assert_every_call_passes(calls.scored, code, "P16", "score_holdout")


@pytest.mark.parametrize(
    ("code", "has_champion"),
    MARKET_RUNS,
    ids=[f"{code}-{'champion' if has else 'no-champion'}" for code, has in MARKET_RUNS],
)
def test_p16_the_baseline_report_scores_in_its_market(
    monkeypatch: pytest.MonkeyPatch, code: str, has_champion: bool
) -> None:
    """P16. "`shadow.record_shadow(engine, session, X)` and
    `baselines.compare_baselines(engine, exchange=X)` score with `exchange=X`.\""""
    panel = _panel()
    calls = Calls()
    monkeypatch.setattr(pipeline, "build_dataset", lambda *a, **k: panel.copy())
    champion = (_Model("champion"), _Version("3")) if has_champion else None
    monkeypatch.setattr(baselines.registry, "load_champion", lambda *a, **k: champion)
    _record_scoring(monkeypatch, calls)

    report = baselines.compare_baselines(object(), exchange=code)

    assert not report.empty, f"P16: {code}'s baseline report is empty"
    _assert_every_call_passes(calls.scored, code, "P16", "score_holdout")
