"""Spec tests for docs/specs/outside-information.md: the study itself (P10-P14, P16, P17, P19, P20).

`outside_information` runs on synthetic markets with its fits replaced by the recorder the spec's
"Seams for the tests" describe (`outside_information_world.FitRecorder`). The stand-in model's
scores are fixed functions of the rows it is asked about, so the expected cells and summary follow
from the spec's rules alone (`expected_cells`, `expected_summary`), never from a run of the study.

The shared world has three markets: XNYS and XJSE with 325 sessions (four origins each) and XLON
with 150, too few for `rolling_origins`, so a market with no origins.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import itertools
import math
from collections import Counter
from collections.abc import Iterator
from typing import Any

import numpy as np
import pandas as pd
import pytest
from outside_information_world import (
    ARMS,
    AS_OF_TEXT,
    ATTENTION_COLUMNS,
    EXPOSURE_COLUMNS,
    GROUP_COLUMNS,
    HELP,
    MEASURES,
    SEEDS,
    STEP,
    UNRESOLVED,
    Fit,
    FitRecorder,
    Plan,
    Run,
    World,
    as_dates,
    assert_cells_hold,
    assert_summary_matches,
    block_network,
    default_rule,
    developer_outside_features,
    expected_cells,
    expected_origins,
    expected_summary,
    failed_control,
    holdout_only_rule,
    labelled_frame,
    make_world,
    market_bars,
    offline_study,
    reference_outside_features,
    run_study,
    same_value,
    split_markets,
    study,
    summary_by_key,
)

from quantpulse.data.calendar import EXCHANGES
from quantpulse.features.engineering import LABEL_COLUMN, feature_columns_for
from quantpulse.ml.fixed_defaults import fixed_default
from quantpulse.ml.metrics import newey_west_se
from quantpulse.ml.training import TrainConfig
from quantpulse.ml.tuning_budget import rolling_origins

CODES = ("XNYS", "XJSE", "XLON")
PLANS: dict[str, Plan] = {
    "default": default_rule,
    "e6_attention": failed_control("attention"),
    "e6_exposures": failed_control("exposures"),
    "holdout_only": holdout_only_rule,
    "split": split_markets("XNYS"),
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    block_network(monkeypatch)


@functools.cache
def world() -> World:
    return make_world({"XNYS": 325, "XJSE": 325, "XLON": 150}, seed=3)


_TRUTH: dict[tuple[int, str], pd.DataFrame] = {}


def shared_truth(w: World, code: str) -> pd.DataFrame:
    """The study's own outside features, computed once per world and market."""
    key = (id(w), code)
    if key not in _TRUTH:
        _TRUTH[key] = developer_outside_features(w, code)
    return _TRUTH[key]


_SCENARIOS: dict[str, tuple[Run, pd.DataFrame, dict[Any, dict[str, Any]]]] = {}


def scenario(name: str) -> tuple[Run, pd.DataFrame, dict[Any, dict[str, Any]]]:
    """The study's run of the shared world under a plan, and what the rule says it must give."""
    if name not in _SCENARIOS:
        plan = PLANS[name]
        run = run_study(world(), CODES, SEEDS, plan, truth=shared_truth)
        cells = expected_cells(world(), CODES, SEEDS, plan, truth=shared_truth)
        _SCENARIOS[name] = (run, cells, expected_summary(cells, CODES))
    return _SCENARIOS[name]


@pytest.fixture(autouse=True, scope="module")
def _shared_runs_last_one_session() -> Iterator[None]:
    """Mutation testing reruns these tests in forks of the process that ran them clean. A run kept
    from that session would hide every change to the code it ran, so each session starts with
    none."""
    for clear in (_SCENARIOS.clear, _TRUTH.clear, world.cache_clear):
        clear()
    yield
    for clear in (_SCENARIOS.clear, _TRUTH.clear, world.cache_clear):
        clear()


def fits_by_cell(run: Run) -> dict[tuple[str, dt.date, int], dict[str, Fit]]:
    """Each fit filed under its cell (market, origin date, seed) and arm.

    The origin date is the first date the fit scored forward, which P11 makes the origin date. A
    panel with no exposure value makes the exposures arm and its placebo alike (there is nothing to
    shuffle), so those two are told apart by elimination.
    """
    grouped: dict[tuple[str, dt.date, int], list[Fit]] = {}
    for fit in run.recorder.fits:
        forward = fit.rows("forward")
        assert len(forward), "P10: every fit scores its forward window"
        grouped.setdefault((fit.market, min(forward["date"]), fit.seed), []).append(fit)
    out: dict[tuple[str, dt.date, int], dict[str, Fit]] = {}
    for cell, fits in grouped.items():
        arms: dict[str, Fit] = {}
        alike = [f for f in fits if f.kind == "base" and f.arm() != "base"]
        for fit in [f for f in fits if not (f.kind == "base" and f.arm() != "base")]:
            assert fit.arm() not in arms, f"P10: two {fit.arm()} fits in {cell}"
            arms[fit.arm()] = fit
        for fit in alike:
            group = fit.arm().removesuffix("_placebo")
            arm = group if group not in arms else f"{group}_placebo"
            assert arm not in arms, f"P10: two {arm} fits in {cell}"
            arms[arm] = fit
        out[cell] = arms
    return out


def rows_and_labels(fit: Fit) -> list[tuple[str, dt.date, float]]:
    frame = fit.frame
    return sorted(
        zip(
            frame["ticker"], as_dates(frame["date"]), frame[LABEL_COLUMN].astype(float), strict=True
        )
    )


def forward_rows(fit: Fit) -> list[tuple[str, dt.date]]:
    rows = fit.rows("forward")
    return sorted(zip(rows["ticker"], rows["date"], strict=True))


def sorted_frame(fit: Fit, columns: list[str]) -> pd.DataFrame:
    frame = fit.frame.assign(date=as_dates(fit.frame["date"]))
    return frame.sort_values(["ticker", "date"])[["ticker", "date", *columns]].reset_index(
        drop=True
    )


# ---------------------------------------------------------------- P10: the arms of a cell
def test_p10_the_arms() -> None:
    """P10 and the Interface: `ARMS = ("base", "attention", "attention_placebo", "exposures",
    "exposures_placebo")`, and every arm of a cell is fitted (Terms: "Cell")."""
    assert tuple(study().ARMS) == ARMS
    run, cells, _ = scenario("default")
    by_cell = fits_by_cell(run)
    want = {
        (r.market, r.origin_date, r.seed)
        for r in cells[["market", "origin_date", "seed"]].itertuples()
    }
    assert set(by_cell) == want, "one cell per market, origin and seed"
    for cell, arms in by_cell.items():
        assert set(arms) == set(ARMS), f"{cell}: arms fitted {sorted(arms)}"


def test_p10_arms_share_rows_labels_parameters_and_seed() -> None:
    """P10: "Within a cell, every arm trains on the same rows, labels, parameters and seed ...
    They differ only in the added columns. `base` uses exactly `feature_columns_for(code)`." The
    Design's fit: `fixed_default(ceiling)` with the market's learning-rate ceiling, and the
    pipeline's defaults with seeds 42 and 7."""
    run, _, _ = scenario("default")
    for (code, origin, seed), arms in fits_by_cell(run).items():
        base = arms["base"]
        assert base.feature_cols == list(feature_columns_for(code)), (code, origin)
        assert base.params == fixed_default(EXCHANGES[code].learning_rate_ceiling)
        assert base.cfg == dataclasses.replace(TrainConfig(), seed=seed)
        for arm, fit in arms.items():
            where = f"{code} {origin} seed {seed} {arm}"
            assert rows_and_labels(fit) == rows_and_labels(base), f"{where}: rows or labels"
            assert fit.params == base.params, f"{where}: parameters"
            assert fit.cfg == base.cfg, f"{where}: cfg and seed"
            added = [] if arm == "base" else list(GROUP_COLUMNS[arm.removesuffix("_placebo")])
            assert len(fit.feature_cols) == len(set(fit.feature_cols)), where
            assert set(fit.feature_cols) == set(base.feature_cols) | set(added), where
            pd.testing.assert_frame_equal(
                sorted_frame(fit, base.feature_cols),
                sorted_frame(base, base.feature_cols),
                obj=f"{where}: base columns",
            )


def test_p10_arms_score_the_same_forward_rows() -> None:
    """P10: every arm of a cell "scores the same forward rows": the rows of the forward window,
    "the first 21 labelled dates on or after the origin date"."""
    run, _, _ = scenario("default")
    windows = {(o.market, o.date): o.window for c in CODES for o in expected_origins(world(), c)}
    full = {c: labelled_frame(market_bars(world(), c)) for c in ("XNYS", "XJSE")}
    for (code, origin, seed), arms in fits_by_cell(run).items():
        frame = full[code]
        window = frame[frame["date"].isin(windows[(code, origin)])]
        want = sorted(zip(window["ticker"], window["date"], strict=True))
        for arm, fit in arms.items():
            assert forward_rows(fit) == want, f"{code} {origin} seed {seed} {arm}"


def blocks_by_date(fit: Fit, columns: tuple[str, ...]) -> dict[dt.date, Counter[tuple[Any, ...]]]:
    frame = sorted_frame(fit, list(columns))
    out: dict[dt.date, Counter[tuple[Any, ...]]] = {}
    for row in frame.itertuples(index=False):
        values = tuple(None if pd.isna(v) else round(float(v), 12) for v in row[2:])
        out.setdefault(row[1], Counter())[values] += 1
    return out


def test_p10_placebo_is_the_group_shuffled_within_dates() -> None:
    """P10 and the Terms: "`attention_placebo` and `exposures_placebo` add the same columns,
    shuffled (P8)": per date, the placebo's blocks of values are the group arm's, moved between
    rows."""
    run, _, _ = scenario("default")
    moved = Counter[str]()
    for cell, arms in fits_by_cell(run).items():
        for group, columns in GROUP_COLUMNS.items():
            real, placebo = arms[group], arms[f"{group}_placebo"]
            assert blocks_by_date(placebo, columns) == blocks_by_date(real, columns), (cell, group)
            a = sorted_frame(real, list(columns))[list(columns)].to_numpy(dtype=float)
            b = sorted_frame(placebo, list(columns))[list(columns)].to_numpy(dtype=float)
            if not np.array_equal(a, b, equal_nan=True):
                moved[group] += 1
    assert moved["attention"] > 0, "the attention placebo was never shuffled"


def test_p10_group_columns_are_the_outside_features() -> None:
    """P10 with the Design's "Outside inputs once per market": a group arm's added columns are
    attention and exposures computed from the data cut at `as_of`, ranked within the market, and
    joined to the panel's rows on `(ticker, date)`. Checked on XNYS against the rule."""
    run, _, _ = scenario("default")
    reference = reference_outside_features(world(), "XNYS").set_index(["ticker", "date"])
    checked = 0
    for (code, _origin, _seed), arms in fits_by_cell(run).items():
        if code != "XNYS":
            continue
        for group, columns in GROUP_COLUMNS.items():
            frame = sorted_frame(arms[group], list(columns))
            keys = pd.MultiIndex.from_arrays([frame["ticker"], frame["date"]])
            want = reference.reindex(keys)[list(columns)].to_numpy(dtype=float)
            np.testing.assert_allclose(
                frame[list(columns)].to_numpy(dtype=float), want, rtol=0, atol=1e-12
            )
            checked += int(np.isfinite(want).sum())
    assert checked > 0


def test_p10_cells_hold_each_arms_forward_and_holdout_ic() -> None:
    """P10 and the Terms: each fit's forward IC (the mean per-date Spearman correlation over its
    forward window) and holdout IC (the same over the holdout `train_final_model` set aside), one
    row per market, origin, seed and arm."""
    run, cells, _ = scenario("default")
    assert_cells_hold(run.cells, cells, "P10")


# ---------------------------------------------------------------- P11: origins and windows
def test_p11_origins_and_windows() -> None:
    """P11: "Origins are `rolling_origins(len(dates), cfg, 21, n)` with `n` at least the number of
    dates, over the market's labelled dates cut at `as_of`. Each forward window is the first 21
    labelled dates on or after its origin date. Consecutive windows share no date, and an origin
    with a short window is dropped.\""""
    assert study().STEP_SESSIONS == STEP == 21
    run, _, _ = scenario("default")
    by_cell = fits_by_cell(run)
    for code in CODES:
        origins = expected_origins(world(), code)
        got = sorted({origin for (c, origin, _) in by_cell if c == code})
        assert got == [o.date for o in origins], code
        for o in origins:
            for seed in SEEDS:
                for arm, fit in by_cell[(code, o.date, seed)].items():
                    dates = sorted({d for _, d in forward_rows(fit)})
                    assert dates == list(o.window), f"{code} {o.date} {arm}"
        windows = [
            {d for _, d in forward_rows(by_cell[(code, o.date, SEEDS[0])]["base"])} for o in origins
        ]
        assert all(not (a & b) for a, b in itertools.pairwise(windows)), code
    assert len(expected_origins(world(), "XNYS")) == 4


def test_p11_every_origin_is_kept_on_a_long_history() -> None:
    """P11: `n` "at least the number of dates", so every origin `rolling_origins` lays is kept: 28
    on four years of one market, where a default count would keep fewer."""
    long_world = make_world({"XJSE": 984}, n_stocks=4, seed=5)
    origins = expected_origins(long_world, "XJSE")
    assert len(origins) == 28, "the case is set up wrong"
    run = run_study(long_world, ("XJSE",), (42,))
    got = sorted({origin for (_, origin, _) in fits_by_cell(run)})
    assert got == [o.date for o in origins]


def test_p11_market_with_too_few_dates_has_no_origins() -> None:
    """P11: "A market whose dates are too few for `rolling_origins` (it raises `ValueError`) is a
    market with no origins: the run goes on without it." And the decision rule's step 1: such a
    market "has a missing mean, error and `t`, is "not resolved", and is left out of everything
    pooled"."""
    dates = labelled_frame(market_bars(world(), "XLON"))["date"].nunique()
    with pytest.raises(ValueError):
        rolling_origins(dates, TrainConfig(), STEP, dates)
    run, _, expected = scenario("default")
    assert not any(fit.market == "XLON" for fit in run.recorder.fits)
    assert {f.market for f in run.recorder.fits} == {"XNYS", "XJSE"}, "the run went on"
    for measure in MEASURES:
        row = summary_by_key(run.summary)[("XLON", "attention", "group", measure)]
        assert row.n_origins == 0
        assert math.isnan(row.mean) and math.isnan(row.std_error) and math.isnan(row.t)
        assert row.label == UNRESOLVED
    assert expected[("pooled", "attention", "group", "forward_ic")]["n_origins"] == 8

    alone = run_study(world(), ("XLON",), SEEDS, truth=shared_truth)
    assert len(alone.cells) == 0 and alone.recorder.fits == []
    empty = expected_cells(world(), ("XLON",), SEEDS, truth=shared_truth)
    assert_summary_matches(alone.summary, expected_summary(empty, ("XLON",)), "P11")


@pytest.mark.parametrize(("error", "at"), [(ValueError, 6), (ValueError, 40), (RuntimeError, 40)])
def test_p11_an_error_from_a_fit_stops_the_run(error: type[Exception], at: int) -> None:
    """P11: "Any other error stops the run, including a `ValueError` from a fit or anything after
    `rolling_origins`." One fit raises, once: in the middle of the first market, or at the first
    fit of the second. The run raises it, fits nothing more, and reports only finished markets."""
    assert all(len(expected_origins(world(), c)) == 4 for c in ("XNYS", "XJSE")), "set up wrong"
    raised: list[bool] = []

    def fail(fit: Fit, done: list[Fit]) -> BaseException | None:
        if len(done) == at and not raised:
            raised.append(True)
            return error("a fit failed")
        return None

    recorder = FitRecorder(world(), fail=fail, truth=shared_truth)
    reported: list[str] = []
    w = world()
    with offline_study(recorder), pytest.raises(error, match="a fit failed"):
        study().outside_information(
            AS_OF_TEXT,
            w.bars.copy(),
            w.page_views.copy(),
            w.factor_bars.copy(),
            exchanges=("XNYS", "XJSE"),
            seeds=SEEDS,
            on_market=lambda code, cells: reported.append(code),
        )
    assert raised, "the failing fit was never reached"
    assert len(recorder.fits) == at, "the run went on after the failed fit"
    first = recorder.fits[0].market
    assert {f.market for f in recorder.fits} == {first}
    assert reported == ([first] if at == 4 * len(SEEDS) * len(ARMS) else [])


# ---------------------------------------------------------------- P12: the panel at an origin
def test_p12_panel_is_built_from_bars_before_the_origin() -> None:
    """P12: "An origin's panel is built from bars dated before its origin date, so no row of it,
    label included, depends on a bar dated on or after the origin date." Every fit's rows, labels
    and base features are those production builds from the bars before the origin date."""
    run, _, _ = scenario("default")
    panels = {(o.market, o.date): o.panel for c in CODES for o in expected_origins(world(), c)}
    for (code, origin, seed), arms in fits_by_cell(run).items():
        panel = panels[(code, origin)]
        today = labelled_frame(market_bars(world(), code))
        cut = today[today["date"] < origin]
        assert len(cut) > len(panel), "the check can fail: today's frame cut holds more rows"
        want = sorted(
            zip(panel["ticker"], panel["date"], panel[LABEL_COLUMN].astype(float), strict=True)
        )
        base_cols = feature_columns_for(code)
        expected = panel.sort_values(["ticker", "date"])[["ticker", "date", *base_cols]]
        for arm, fit in arms.items():
            assert rows_and_labels(fit) == want, f"{code} {origin} seed {seed} {arm}"
            got = sorted_frame(fit, base_cols)
            np.testing.assert_allclose(
                got[base_cols].to_numpy(dtype=float),
                expected[base_cols].to_numpy(dtype=float),
                rtol=0,
                atol=1e-12,
                err_msg=f"{code} {origin} {arm}",
            )


# ---------------------------------------------------------------- P13: rows after as_of
def after_as_of_changed(w: World) -> World:
    """The same world with every kind of row dated after as_of changed, added or removed."""
    rng = np.random.default_rng(99)
    late = w.bars["date"] > dt.date(2026, 12, 11)
    bars = w.bars.copy()
    bars.loc[late, "close"] = bars.loc[late, "close"] * rng.uniform(0.5, 2.0, int(late.sum()))
    bars = bars[~(late & (rng.random(len(bars)) < 0.3))]
    extra = bars[bars["date"] > dt.date(2026, 12, 11)].head(3).assign(ticker="XJSE99")
    bars = pd.concat([bars, extra], ignore_index=True)

    views = w.page_views.copy()
    later = views["date"] > dt.date(2026, 12, 11)
    views.loc[later, "views"] = 10**6
    views.loc[later & (views["ticker"] == "XJSE1"), "article"] = "Renamed later"
    views = views[~(later & (views["ticker"] == "XJSE2"))]

    factors = w.factor_bars.copy()
    late_f = factors["date"] > dt.date(2026, 12, 11)
    factors.loc[late_f, "close"] = factors.loc[late_f, "close"] * 3.0
    factors = factors[~(late_f & (factors["ticker"] == "GLD"))]
    return dataclasses.replace(w, bars=bars, page_views=views, factor_bars=factors)


def unchanged(after: Any, before: Any) -> bool:
    if isinstance(before, (float, np.floating)) and isinstance(after, (float, np.floating)):
        if math.isnan(before) or math.isnan(after):
            return math.isnan(before) and math.isnan(after)
        return math.isclose(after, before, rel_tol=1e-12, abs_tol=1e-15)
    return bool(after == before)


def test_p13_rows_after_as_of_change_nothing() -> None:
    """P13: "Adding, changing or removing any price, page-view or factor row dated after `as_of` in
    the frames passed to `outside_information` leaves both of its outputs (cells and summary)
    unchanged.\""""
    plain = make_world({"XJSE": 325}, n_stocks=4, after=15, seed=21)
    changed = after_as_of_changed(plain)
    assert len(changed.bars) != len(plain.bars), "set up wrong: bars after as_of unchanged"
    first = run_study(plain, ("XJSE",), (42,))
    second = run_study(changed, ("XJSE",), (42,))
    assert len(first.cells) > 0
    pd.testing.assert_frame_equal(
        second.cells.reset_index(drop=True),
        first.cells.reset_index(drop=True),
        check_exact=False,
        rtol=1e-12,
    )
    before, after = summary_by_key(first.summary), summary_by_key(second.summary)
    assert set(before) == set(after)
    for key, row in before.items():
        for name in (f.name for f in dataclasses.fields(row)):
            assert unchanged(getattr(after[key], name), getattr(row, name)), (key, name)


# ---------------------------------------------------------------- P14, P17: the summary
def test_p14_seeds_are_averaged_within_an_origin() -> None:
    """P14: "Seeds are averaged within an origin before any standard error is taken. Per-market
    standard errors are `newey_west_se(contrasts, max_lag=3)`.\""""
    assert study().MAX_LAG == 3
    run, cells, expected = scenario("default")
    # The check can fail: one contrast per fit, not per origin, gives other errors.
    nyse = cells[cells["market"] == "XNYS"].pivot_table(
        index=["origin_date", "seed"], columns="arm", values="forward_ic"
    )
    per_fit = list(nyse["attention"] - nyse["base"])
    assert not same_value(
        newey_west_se(per_fit, max_lag=3),
        expected[("XNYS", "attention", "group", "forward_ic")]["std_error"],
    )
    assert_summary_matches(run.summary, expected, "P14")


def test_p17_summary_has_one_row_per_scope_group_role_and_measure() -> None:
    """P17: "The summary has one row per scope, group, role (`"group"` or `"placebo"`) and
    measure." With no control failing, every row is against `base`."""
    run, _, expected = scenario("default")
    got = summary_by_key(run.summary)
    scopes = {"pooled", *CODES}
    assert set(got) == {
        (s, g, r, m)
        for s in scopes
        for g in GROUP_COLUMNS
        for r in ("group", "placebo")
        for m in MEASURES
    }
    assert all(row.against == "base" for row in got.values())
    assert all(row.exploratory == (row.scope != "pooled") for row in got.values())
    assert expected[("pooled", "attention", "placebo", "forward_ic")]["label"] != HELP


@pytest.mark.parametrize("group", ["attention", "exposures"])
def test_p17_example_e6_a_failed_control_switches_its_group(group: str) -> None:
    """E6 / P17: "When a group's pooled forward-IC `role = "placebo"` row is labelled "shown to
    help", every `role = "group"` row of that group (every scope, both measures) is computed
    against the placebo and says so (`against = "placebo"`) ... `role = "placebo"` rows are always
    against `base`." The other group is untouched."""
    run, _, expected = scenario(f"e6_{group}")
    assert expected[("pooled", group, "placebo", "forward_ic")]["label"] == HELP, "set up wrong"
    other = next(g for g in GROUP_COLUMNS if g != group)
    assert expected[("pooled", other, "placebo", "forward_ic")]["label"] != HELP, "set up wrong"
    got = summary_by_key(run.summary)
    for (scope, g, role, measure), row in got.items():
        switched = g == group and role == "group"
        assert row.against == ("placebo" if switched else "base"), (scope, g, role, measure)
    assert_summary_matches(run.summary, expected, "P17")


def test_p17_a_holdout_control_does_not_switch() -> None:
    """P17: "No other row triggers the switch." The attention placebo is shown to help on the
    holdout and not forward: its group's rows stay against `base`."""
    run, _, expected = scenario("holdout_only")
    assert expected[("pooled", "attention", "placebo", "holdout_ic")]["label"] == HELP
    assert expected[("pooled", "attention", "placebo", "forward_ic")]["label"] != HELP
    assert all(row.against == "base" for row in run.summary)
    assert_summary_matches(run.summary, expected, "P17")


def test_p17_a_market_control_does_not_switch() -> None:
    """P17: "per-market rows never change a pooled row." The attention placebo is shown to help in
    one market, forward, and not pooled: no row switches."""
    run, _, expected = scenario("split")
    assert expected[("XNYS", "attention", "placebo", "forward_ic")]["label"] == HELP
    assert expected[("pooled", "attention", "placebo", "forward_ic")]["label"] != HELP
    assert all(row.against == "base" for row in run.summary)
    assert_summary_matches(run.summary, expected, "P17")


def test_p17_default_summary_is_the_rule() -> None:
    """P17 with the decision rule: every field of every row, per market and pooled, as the rule
    defines it, when no control fails."""
    run, _, expected = scenario("default")
    assert_summary_matches(run.summary, expected, "P17")


# ---------------------------------------------------------------- P16: a zero error
def test_p16_zero_error_rows_have_a_missing_t() -> None:
    """P16: "A `Contrast` whose `std_error` is 0 has a NaN `t` and is "not resolved"." The rule's
    own example: "a group whose columns are all missing in a market, so every contrast is 0".
    Flat factor prices make every exposure missing (P7), so the exposures arms score as base."""
    plain = make_world({"XJSE": 325}, n_stocks=4, seed=8)
    flat = plain.factor_bars.assign(close=plain.factor_bars["ticker"].map(lambda t: 10.0 + len(t)))
    w = dataclasses.replace(plain, factor_bars=flat)
    reference = reference_outside_features(w, "XJSE")
    assert reference[list(EXPOSURE_COLUMNS)].isna().all().all(), "set up wrong"
    run = run_study(w, ("XJSE",), (42,))
    expected = expected_summary(expected_cells(w, ("XJSE",), (42,)), ("XJSE",))
    rows = [r for r in run.summary if r.group == "exposures"]
    assert len(rows) == 8
    for row in rows:
        assert row.std_error == 0.0, (row.scope, row.role, row.measure)
        assert math.isnan(row.t), (row.scope, row.role, row.measure)
        assert row.label == UNRESOLVED
    assert_summary_matches(run.summary, expected, "P16")


# ---------------------------------------------------------------- P19, P20
def test_p19_on_market_reports_each_market_as_it_finishes() -> None:
    """P19 and the Interface: "`on_market(code, cells)` is called once per market, with that
    market's cells, as soon as the market is finished and before the next one starts.\""""
    run, cells, _ = scenario("default")
    segment: list[str] = []
    reported: list[str] = []
    for kind, code in run.recorder.events:
        if kind == "fit":
            segment.append(code)
            continue
        assert set(segment) <= {code}, f"on_market({code!r}) came after fits of {set(segment)}"
        reported.append(code)
        segment = []
    assert segment == [], "fits ran after the last market was reported"
    assert sorted(reported) == sorted(CODES), "on_market is called once per market"
    for code, part in run.finished:
        want = cells[cells["market"] == code]
        if want.empty:
            assert len(part) == 0, f"{code} has no origins, so no cells"
        else:
            assert_cells_hold(part, want, f"P19 ({code})")


def test_p20_the_study_reads_no_database_or_network() -> None:
    """P20: "Factor bars, prices and page views come through the seams the Interface names." With
    every database and network route refused, the run completes on the frames it is passed."""
    run, _, _ = scenario("default")
    assert run.refusals.calls == []
    assert len(run.recorder.fits) == 2 * 4 * len(SEEDS) * len(ARMS)
    assert set(ATTENTION_COLUMNS) | set(EXPOSURE_COLUMNS) <= {
        c for f in run.recorder.fits for c in f.feature_cols
    }
