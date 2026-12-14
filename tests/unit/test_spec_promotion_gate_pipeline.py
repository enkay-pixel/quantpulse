"""Spec tests for the promotion gate on the production path: P11, P12, P13 and P14.

Written from docs/specs/promotion-gate.md alone. Each test runs the real
`train_evaluate_promote` once for every market in EXCHANGES, with and without a champion.
Only the points the spec's Interface lists are stubbed (the dataset, tuning, training, the
registry and the session). `decide_promotion`, `score_holdout` and
`standing_competitor_metrics` are recorders: they note their arguments and call through to the
real function, so the code between those points runs as in production.
"""

from __future__ import annotations

import copy
import inspect
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quantpulse.ml.pipeline as pipeline
from quantpulse.data.calendar import EXCHANGES
from quantpulse.features.engineering import FEATURE_COLUMNS, LABEL_COLUMN
from quantpulse.ml.promotion import PromotionPolicy

#: The spec's defaults (Terms and P14), written out here so no test reads them from the code.
SPEC_DEFAULTS: dict[str, float] = {
    "min_ic_improvement": 0.006,
    "max_drawdown_floor": -0.35,
    "min_ic": 0.0,
    "max_sharpe_regression": 0.50,
    "min_first_sharpe": 0.0,
}

ROW = ["date", "ticker"]
N_DAYS, N_TICKERS, HOLDOUT_DAYS = 80, 20, 30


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


class _Model:
    """A model the stubs hand around; nothing predicts with it except through the registry."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"<{self.name}>"


class _Version:
    def __init__(self, version: str) -> None:
        self.version = version
        self.run_id = f"run{version}"


class _Session:
    def add(self, _obj: object) -> None:
        return None


@dataclass
class Scored:
    """One scoring call: the frame it was given (copied), its width and its result."""

    frame: pd.DataFrame
    width: float
    result: dict[str, float]


@dataclass
class GateCall:
    candidate: Any
    champion: Any
    policy: Any
    baseline: Any


@dataclass
class Run:
    code: str
    has_champion: bool
    champion_model: _Model
    holdout: pd.DataFrame  # the candidate's holdout, as training returned it
    champion_preds: pd.Series  # what the champion predicts, by (date, ticker)
    scored: list[Scored] = field(default_factory=list)  # every score_holdout call
    competitor: list[Scored] = field(default_factory=list)  # standing_competitor_metrics
    gates: list[GateCall] = field(default_factory=list)  # decide_promotion
    predicted_with: list[object] = field(default_factory=list)  # registry.predict_with

    @property
    def candidate_preds(self) -> pd.Series:
        return self.holdout.set_index(ROW)["pred"]


Note = Callable[[dict[str, Any], Any], None]


def _recorder(real: Callable[..., Any], note: Note) -> Callable[..., Any]:
    """Wrap `real`: copy its arguments by parameter name, call it, then note both."""
    signature = inspect.signature(real)

    def record(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        arguments = copy.deepcopy(dict(bound.arguments))
        result = real(*args, **kwargs)
        note(arguments, result)
        return result

    return record


MARKET_RUNS = [(code, has) for code in sorted(EXCHANGES) for has in (False, True)]


@pytest.fixture(
    params=MARKET_RUNS,
    ids=[f"{code}-{'champion' if has else 'no-champion'}" for code, has in MARKET_RUNS],
)
def run(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Run:
    code, has_champion = request.param
    panel = _panel()
    dates = sorted(panel["date"].unique())
    holdout = panel[panel["date"].isin(dates[-HOLDOUT_DAYS:])].reset_index(drop=True)
    rng = np.random.default_rng(13)
    holdout["pred"] = rng.normal(size=len(holdout))
    champion_preds = pd.Series(
        rng.normal(size=len(holdout)), index=pd.MultiIndex.from_frame(holdout[ROW])
    )
    rec = Run(code, has_champion, _Model("champion"), holdout.copy(), champion_preds)

    # Stubs: the points the spec says may be replaced, and nothing else.
    monkeypatch.setattr(pipeline, "build_dataset", lambda *a, **k: panel.copy())
    monkeypatch.setattr(
        pipeline, "tune_hyperparameters", lambda *a, **k: {"objective": "regression"}
    )
    monkeypatch.setattr(
        pipeline, "train_final_model", lambda *a, **k: (_Model("candidate"), holdout.copy())
    )

    def predict_with(model: object, frame: pd.DataFrame) -> np.ndarray:
        rec.predicted_with.append(model)
        return champion_preds.reindex(pd.MultiIndex.from_frame(frame[ROW])).to_numpy()

    champion = (rec.champion_model, _Version("3")) if has_champion else None
    monkeypatch.setattr(pipeline.registry, "log_candidate", lambda *a, **k: _Version("9"))
    monkeypatch.setattr(pipeline.registry, "load_champion", lambda *a, **k: champion)
    monkeypatch.setattr(pipeline.registry, "predict_with", predict_with)
    monkeypatch.setattr(pipeline.registry, "training_span", lambda *a, **k: None)
    monkeypatch.setattr(pipeline.registry, "promote", lambda *a, **k: None)

    # Recorders, calling through to the real functions.
    def scored(into: list[Scored]) -> Note:
        def note(args: dict[str, Any], result: Any) -> None:
            into.append(Scored(args["holdout"], args["width"], dict(result)))

        return note

    def gate(args: dict[str, Any], _decision: Any) -> None:
        rec.gates.append(
            GateCall(args["candidate"], args["champion"], args["policy"], args["baseline"])
        )

    monkeypatch.setattr(
        pipeline, "score_holdout", _recorder(pipeline.score_holdout, scored(rec.scored))
    )
    monkeypatch.setattr(
        pipeline,
        "standing_competitor_metrics",
        _recorder(pipeline.standing_competitor_metrics, scored(rec.competitor)),
    )
    monkeypatch.setattr(pipeline, "decide_promotion", _recorder(pipeline.decide_promotion, gate))

    pipeline.train_evaluate_promote(object(), _Session(), exchange=code)  # type: ignore[arg-type]
    assert rec.gates, f"{code}: the gate never ran"
    return rec


def _policy(gate: GateCall) -> PromotionPolicy:
    """The policy the gate applied: None means the defaults (Interface)."""
    return gate.policy if gate.policy is not None else PromotionPolicy()


def _carries(frame: pd.DataFrame, preds: pd.Series) -> bool:
    """Whether every row of `frame` holds the predictions in `preds` for its (date, ticker)."""
    expected = preds.reindex(pd.MultiIndex.from_frame(frame[ROW])).to_numpy()
    return bool(np.array_equal(frame["pred"].to_numpy(), expected))


def _same_metrics(a: Any, b: Any) -> bool:
    """Equal metric dicts, counting NaN as equal to NaN."""
    if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys():
        return False
    return all(
        a[k] == b[k] or (isinstance(a[k], float) and math.isnan(a[k]) and math.isnan(b[k]))
        for k in a
    )


def _row_difference(frame: pd.DataFrame, holdout: pd.DataFrame) -> str | None:
    """Why `frame` does not hold exactly the holdout's rows apart from `pred`, or None."""
    if len(frame) != len(holdout) or frame.duplicated(ROW).any():
        duplicates = int(frame.duplicated(ROW).sum())
        return f"{len(frame)} rows ({duplicates} duplicated), the holdout has {len(holdout)}"
    keys = set(frame[ROW].itertuples(index=False, name=None))
    if keys != set(holdout[ROW].itertuples(index=False, name=None)):
        return "a different set of (date, ticker) pairs"
    try:
        pd.testing.assert_frame_equal(
            frame.drop(columns=["pred"]).set_index(ROW).sort_index(),
            holdout.drop(columns=["pred"]).set_index(ROW).sort_index(),
            check_like=True,
        )
    except AssertionError as error:
        return str(error)
    return None


# --- P11 ------------------------------------------------------------------------------------


def test_p11_the_gate_uses_the_markets_own_ic_margin(run: Run) -> None:
    margin = EXCHANGES[run.code].ic_promotion_margin
    for gate in run.gates:
        actual = _policy(gate).min_ic_improvement
        assert actual == margin, (
            f"P11: {run.code}'s gate used margin {actual!r}, its Exchange says {margin!r}"
        )


# --- P12 ------------------------------------------------------------------------------------


def test_p12_every_scoring_call_uses_the_markets_width(run: Run) -> None:
    width = EXCHANGES[run.code].quantile_width
    assert run.scored, "P12: score_holdout was never called"
    assert run.competitor, "P12: standing_competitor_metrics was never called"
    for name, calls in (
        ("score_holdout", run.scored),
        ("standing_competitor_metrics", run.competitor),
    ):
        for n, call in enumerate(calls):
            assert call.width == width, (
                f"P12: {run.code}'s {name} call {n} used width {call.width!r}, "
                f"its Exchange says {width!r}"
            )


def test_p12_every_scored_frame_holds_exactly_the_candidates_holdout_rows(run: Run) -> None:
    for name, calls in (
        ("score_holdout", run.scored),
        ("standing_competitor_metrics", run.competitor),
    ):
        for n, call in enumerate(calls):
            difference = _row_difference(call.frame, run.holdout)
            assert difference is None, (
                f"P12: {run.code}'s {name} call {n} scored rows other than the candidate's "
                f"holdout: {difference}"
            )


def test_p12_the_champion_is_scored_when_and_only_when_the_market_has_one(run: Run) -> None:
    on_champion_preds = [s for s in run.scored if _carries(s.frame, run.champion_preds)]
    others = [m for m in run.predicted_with if m is not run.champion_model]
    assert not others, f"P12: registry.predict_with was given {others}, not the loaded champion"
    if run.has_champion:
        assert on_champion_preds, (
            f"P12: {run.code} has a champion, but no frame scored carried its predictions"
        )
    else:
        assert not on_champion_preds, f"P12: {run.code} has no champion, but one was scored"


def test_p12_the_gate_receives_the_scores_the_run_computed(run: Run) -> None:
    on_candidate = [s.result for s in run.scored if _carries(s.frame, run.candidate_preds)]
    on_champion = [s.result for s in run.scored if _carries(s.frame, run.champion_preds)]
    competitor = [s.result for s in run.competitor]
    assert on_candidate, "P12: the candidate's holdout was never scored"
    # The fixture's three predictions score differently, so each result can be told apart.
    distinct = [on_candidate[0], *on_champion[:1], *competitor[:1]]
    assert not any(
        _same_metrics(a, b) for i, a in enumerate(distinct) for b in distinct[i + 1 :]
    ), "fixture: two of the scores coincide, so the test cannot tell them apart"

    for gate in run.gates:
        assert any(_same_metrics(gate.candidate, r) for r in on_candidate), (
            f"P12: {run.code}'s gate got candidate {gate.candidate}, not the candidate's "
            f"score_holdout result {on_candidate}"
        )
        if run.has_champion:
            assert any(_same_metrics(gate.champion, r) for r in on_champion), (
                f"P12: {run.code}'s gate got champion {gate.champion}, not the champion's "
                f"re-score {on_champion}"
            )
        else:
            assert gate.champion is None, (
                f"P12: {run.code} has no champion, but the gate got champion {gate.champion}"
            )
        assert any(_same_metrics(gate.baseline, r) for r in competitor), (
            f"P12: {run.code}'s gate got baseline {gate.baseline}, not "
            f"standing_competitor_metrics' result {competitor}"
        )


# --- P13 ------------------------------------------------------------------------------------


def test_p13_the_gate_always_receives_a_baseline(run: Run) -> None:
    for gate in run.gates:
        assert gate.baseline is not None, f"P13: {run.code}'s gate ran without a baseline"


# --- P14 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [n for n in SPEC_DEFAULTS if n != "min_ic_improvement"])
def test_p14_the_production_policy_keeps_the_spec_defaults(run: Run, name: str) -> None:
    for gate in run.gates:
        actual = getattr(_policy(gate), name)
        assert actual == SPEC_DEFAULTS[name], (
            f"P14: {run.code}'s gate used {name} {actual!r}, the spec says {SPEC_DEFAULTS[name]!r}"
        )
