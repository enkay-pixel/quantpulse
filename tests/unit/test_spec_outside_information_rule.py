"""Spec tests for docs/specs/outside-information.md: the decision rule's arithmetic (P15, P16, E5).

`pooled` and `label` are checked against the rule as the spec words it, restated in
`outside_information_world.reference_pooled` and `reference_label`. Contrasts are multiples of
1/1024, so sums and means are exact and a difference means a different rule, not rounding.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
import statistics

import pandas as pd
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from outside_information_world import (
    HELP,
    HURT,
    NAN,
    POOLED_FIELDS,
    UNRESOLVED,
    block_network,
    reference_label,
    reference_pooled,
    same_value,
    study,
)

from quantpulse.data.calendar import EXCHANGES
from quantpulse.ml.metrics import newey_west_se

MARKETS = tuple(EXCHANGES)
FIRST = dt.date(2021, 1, 4)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    block_network(monkeypatch)


def frame(rows: list[tuple[str, dt.date, float]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["market", "origin_date", "contrast"])


def assert_pooled_is_the_rule(contrasts: pd.DataFrame, market_ses: dict[str, float]) -> None:
    got = study().pooled(contrasts.copy(), dict(market_ses))
    want = reference_pooled(contrasts, market_ses)
    series = got.series
    assert isinstance(series.index, pd.PeriodIndex), "months are pd.Period, freq M"
    assert list(series.index) == list(want.series.index), "one point per month with an origin"
    assert all(same_value(float(g), float(w)) for g, w in zip(series, want.series, strict=True)), (
        f"monthly series: got {list(series)}, the rule gives {list(want.series)}"
    )
    wrong = {
        name: (getattr(got, name), getattr(want, name))
        for name in POOLED_FIELDS
        if not same_value(getattr(got, name), getattr(want, name))
    }
    assert not wrong, f"fields differing from the rule (got, rule): {wrong}"


@st.composite
def contrast_sets(draw: st.DrawFn) -> tuple[pd.DataFrame, dict[str, float]]:
    """Up to seven markets, each with origins 14 to 45 days apart (so a month can hold none, one or
    two), from different starting months; market standard errors as the study would pass them,
    sometimes 0, and sometimes an entry for a market with no origins."""
    markets = draw(st.lists(st.sampled_from(MARKETS), min_size=1, max_size=7, unique=True))
    rows = []
    ses: dict[str, float] = {}
    for market in markets:
        day = FIRST + dt.timedelta(days=draw(st.integers(0, 120)))
        n = draw(st.integers(0, 30))
        for _ in range(n):
            rows.append((market, day, draw(st.integers(-64, 64)) / 1024))
            day += dt.timedelta(days=draw(st.integers(14, 45)))
        if n:
            ses[market] = draw(st.sampled_from([0.0, 1 / 1024, 3 / 1024, 5 / 512, 1 / 64]))
        elif draw(st.booleans()):
            ses[market] = NAN
    return frame(rows), ses


def months(n: int, start: dt.date = FIRST) -> list[dt.date]:
    """One origin date in each of n consecutive months."""
    return [(pd.Timestamp(start) + pd.DateOffset(months=k)).date() for k in range(n)]


ONE_MARKET_ONE_ORIGIN = (frame([("XJSE", FIRST, 3 / 1024)]), {"XJSE": 1 / 1024})
EMPTY: tuple[pd.DataFrame, dict[str, float]] = (frame([]), {})
ALL_ZERO = (
    frame([(m, d, 0.0) for m in ("XNYS", "XLON") for d in months(14)]),
    {"XNYS": 0.0, "XLON": 0.0},
)
TWO_IN_A_MONTH = (
    frame(
        [
            ("XNYS", dt.date(2022, 3, 1), 4 / 1024),
            ("XNYS", dt.date(2022, 3, 30), -2 / 1024),
            ("XJSE", dt.date(2022, 3, 15), 8 / 1024),
            ("XJSE", dt.date(2022, 5, 2), 1 / 1024),
            ("XLON", dt.date(2022, 4, 20), -16 / 1024),
        ]
    ),
    {"XNYS": 3 / 1024, "XJSE": 1 / 1024, "XLON": 1 / 64, "XPAR": NAN},
)
UNKNOWN_ERROR = (
    frame([(m, d, 1 / 1024) for m in ("XNYS", "XETR") for d in months(3)]),
    {"XNYS": NAN, "XETR": 1 / 1024},
)
# Two markets that vary and one that is constant, over the same 14 months: of the three pairs
# that share 12 or more months, only the two varying markets' pair counts towards cross_corr.
VARYING = {
    "XNYS": [3, -1, 4, 1, -5, 9, -2, 6, -5, 3, 5, -8, 9, -7],
    "XJSE": [2, 7, -1, 8, -2, 8, 1, -8, 2, 8, -4, 5, 9, 0],
}
ONE_CONSTANT = (
    frame(
        [
            (m, d, v / 1024)
            for m, values in VARYING.items()
            for d, v in zip(months(14), values, strict=True)
        ]
        + [("XLON", d, 5 / 1024) for d in months(14)]
    ),
    {"XNYS": 3 / 1024, "XJSE": 1 / 1024, "XLON": 1 / 64},
)


@settings(max_examples=150)
@given(contrast_sets())
@example(EMPTY)
@example(ONE_MARKET_ONE_ORIGIN)
@example(ALL_ZERO)
@example(TWO_IN_A_MONTH)
@example(UNKNOWN_ERROR)
@example(ONE_CONSTANT)
def test_p15_pooled_follows_the_decision_rule(case: tuple[pd.DataFrame, dict[str, float]]) -> None:
    """P15: "`pooled(contrasts, market_ses)` returns the decision rule's monthly series, `D`,
    `se_months`, `se_independent`, `SE_D`, `t_D`, `cross_corr` and halves, as defined there.\""""
    assert_pooled_is_the_rule(*case)


@settings(max_examples=100)
@given(contrast_sets())
def test_p15_se_d_is_never_below_se_independent(
    case: tuple[pd.DataFrame, dict[str, float]],
) -> None:
    """P15: "`SE_D` is never below `se_independent`.\""""
    got = study().pooled(*case)
    if not math.isnan(got.std_error):
        assert got.std_error >= got.se_independent
        assert got.std_error >= got.se_months


@settings(max_examples=60)
@given(
    k=st.integers(1, 7),
    values=st.lists(st.integers(-64, 64).map(lambda v: v / 1024), min_size=1, max_size=30),
    se=st.sampled_from([1 / 1024, 3 / 1024, 1 / 64]),
)
def test_p15_identical_markets_pool_to_their_own_error(
    k: int, values: list[float], se: float
) -> None:
    """P15: "When every market has one origin in each of the same months and identical contrasts,
    `se_months` equals each market's own standard error. If those months number at least 12 and
    the contrasts vary from month to month, `cross_corr` is 1.0.\""""
    dates = months(len(values))
    markets = MARKETS[:k]
    got = study().pooled(
        frame([(m, d, v) for m in markets for d, v in zip(dates, values, strict=True)]),
        dict.fromkeys(markets, se),
    )
    own = newey_west_se(values, max_lag=3)
    assert got.se_months == pytest.approx(own, rel=1e-9, abs=1e-15)
    assert got.mean == pytest.approx(sum(values) / len(values), rel=1e-12, abs=1e-15)
    if k >= 2 and len(values) >= 12 and len(set(values)) > 1:
        assert got.cross_corr == pytest.approx(1.0, rel=1e-12)
    else:
        assert math.isnan(got.cross_corr), "no pair qualifies, so cross_corr is missing"


def test_p15_a_pair_with_one_constant_market_is_left_out() -> None:
    """P15 and the decision rule's `cross_corr`: "A pair is left out when it shares fewer than 12
    months or when either market's values are constant over those months. With no pair left, it is
    missing." Here a constant market shares 14 months with each of two varying ones."""
    got = study().pooled(*ONE_CONSTANT)
    want = statistics.correlation(VARYING["XNYS"], VARYING["XJSE"])
    assert got.cross_corr == pytest.approx(want, rel=1e-9), "only the varying pair counts"
    contrasts, ses = ONE_CONSTANT
    alone = contrasts[contrasts["market"] != "XJSE"]
    got = study().pooled(alone, {m: s for m, s in ses.items() if m != "XJSE"})
    assert math.isnan(got.cross_corr), "the one pair has a constant market, so none is left"


def series_with(mean: float, se: float, n: int) -> list[float]:
    """n monthly values with the given mean and Newey-West error (lag 3), and the same mean in each
    half, built by scaling a fixed zero-mean pattern."""
    half = [((-1) ** k) * (1 + k % 3) for k in range(n // 2)]
    half = [v - sum(half) / len(half) for v in half]
    pattern = half + list(reversed(half))
    scale = se / newey_west_se(pattern, max_lag=3)
    values = [mean + scale * p for p in pattern]
    assert newey_west_se(values, max_lag=3) == pytest.approx(se, rel=1e-12)
    assert sum(values[: n // 2]) / (n // 2) == pytest.approx(mean, rel=1e-12)
    return values


def test_p15_example_e5_correlated_months() -> None:
    """E5: "Seven markets each have one origin in each of the same months, mean 0.004 and standard
    error 0.003. So `D = 0.004` and `se_independent = 0.003 / sqrt 7 = 0.00113`. If the monthly
    series gives `se_months = 0.0016`, then `SE_D = 0.0016` and `t_D = 2.5`. With both halves above
    0 the label is "shown to help", and the smallest resolvable effect is 0.0032."

    The markets' contrasts are equal here, so the monthly series is theirs and gives 0.0016; each
    market's own error is passed as 0.003, as E5 states it.
    """
    values = series_with(0.004, 0.0016, 24)
    got = study().pooled(
        frame([(m, d, v) for m in MARKETS for d, v in zip(months(24), values, strict=True)]),
        dict.fromkeys(MARKETS, 0.003),
    )
    assert got.mean == pytest.approx(0.004, rel=1e-12)
    assert round(got.se_independent, 5) == 0.00113
    assert got.se_independent == pytest.approx(0.003 / math.sqrt(7), rel=1e-12)
    assert got.se_months == pytest.approx(0.0016, rel=1e-12)
    assert got.std_error == pytest.approx(0.0016, rel=1e-12)
    assert got.t == pytest.approx(2.5, rel=1e-12)
    assert got.first_half > 0 and got.second_half > 0
    assert study().label(got.t, got.first_half, got.second_half) == HELP
    assert 2 * got.std_error == pytest.approx(0.0032, rel=1e-12)


def test_p15_example_e5_identical_markets() -> None:
    """E5: "If every market has one origin in each of the same months (at least 12) and identical
    contrasts that vary from month to month, the pooled series is each market's own, so
    `se_months = 0.003`, `cross_corr = 1.0` and `t_D = 1.33`: "not resolved". Assuming
    independence would have reported `t_D = 3.53`.\""""
    values = series_with(0.004, 0.003, 12)
    got = study().pooled(
        frame([(m, d, v) for m in MARKETS for d, v in zip(months(12), values, strict=True)]),
        dict.fromkeys(MARKETS, 0.003),
    )
    assert list(got.series) == pytest.approx(values, rel=1e-12)
    assert got.se_months == pytest.approx(0.003, rel=1e-12)
    assert got.cross_corr == pytest.approx(1.0, rel=1e-12)
    assert round(got.t, 2) == 1.33
    assert study().label(got.t, got.first_half, got.second_half) == UNRESOLVED
    assert round(got.mean / got.se_independent, 2) == 3.53


@pytest.mark.parametrize(
    ("t", "first", "second", "expected"),
    [
        (2.0, 0.01, 0.02, HELP),
        (2.0, 0.0, 0.02, UNRESOLVED),
        (2.0, 0.01, 0.0, UNRESOLVED),
        (1.99, 0.01, 0.02, UNRESOLVED),
        (-2.0, -0.01, -0.02, HURT),
        (-2.0, -0.01, 0.0, UNRESOLVED),
        (-1.99, -0.01, -0.02, UNRESOLVED),
        (5.0, 0.01, -0.02, UNRESOLVED),
        (-5.0, 0.01, -0.02, UNRESOLVED),
        (NAN, 0.01, 0.02, UNRESOLVED),
        (2.5, NAN, 0.02, UNRESOLVED),
        (-2.5, -0.01, NAN, UNRESOLVED),
        (0.0, 0.0, 0.0, UNRESOLVED),
    ],
)
def test_p16_label_cases(t: float, first: float, second: float, expected: str) -> None:
    """P16: "`label(t, first_half, second_half)` returns exactly the labels of the decision rule.
    `t` of 2.0 with both halves positive is "shown to help". `t` of 2.0 with a half at 0 is "not
    resolved", as is `t` of 1.99. A `t` or half that is NaN gives "not resolved".\""""
    assert study().label(t, first, second) == expected


@settings(max_examples=300)
@given(
    t=st.one_of(st.just(NAN), st.floats(-6, 6), st.sampled_from([2.0, -2.0, 1.99, -1.99])),
    first=st.one_of(st.just(NAN), st.just(0.0), st.floats(-1, 1)),
    second=st.one_of(st.just(NAN), st.just(0.0), st.floats(-1, 1)),
)
def test_p16_label_is_the_rule(t: float, first: float, second: float) -> None:
    """P16: "returns exactly the labels of the decision rule": shown to help when `t_D >= 2.0` and
    both halves are above 0; shown to hurt when `t_D <= -2.0` and both halves are below 0; not
    resolved otherwise."""
    assert study().label(t, first, second) == reference_label(t, first, second)


def test_p16_zero_error_gives_a_missing_t() -> None:
    """P16: "A `Contrast` whose `std_error` is 0 has a NaN `t` and is "not resolved"", and the
    rule's step 5: "A `t` is missing, never infinite, when its standard error is 0 or missing".
    Pooled, every contrast 0 and every market's error 0 give `SE_D` 0 and a missing `t_D`."""
    got = study().pooled(*ALL_ZERO)
    assert got.std_error == 0.0
    assert math.isnan(got.t)
    assert study().label(got.t, got.first_half, got.second_half) == UNRESOLVED
    got = study().pooled(*UNKNOWN_ERROR)
    assert math.isnan(got.std_error), "SE_D is missing when either error is missing"
    assert math.isnan(got.t)


def test_p15_pooled_and_contrast_carry_the_interface_fields() -> None:
    """P15 and the Interface: `Pooled` holds series, mean, se_months, se_independent, std_error,
    t, cross_corr and the halves."""
    names = {f.name for f in dataclasses.fields(study().Pooled)}
    assert names == {"series", *POOLED_FIELDS}
