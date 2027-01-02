"""Spec tests: features and labels on the trading calendar (docs/specs/trading-calendar.md).

One or more tests per property P1 to P16, each quoting the property it checks. P17 and P18 need a
database and are in `tests/integration/test_spec_trading_calendar_db.py`. The made-up markets and
the plain reference version of the spec's Terms are in `tests/trading_calendar_world.py`; the
tests with numbers worked out by hand do not use that reference.
"""

import datetime as dt
import math
import statistics
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from quantpulse.data.calendar import EXCHANGES, get_exchange, trading_days
from quantpulse.features.engineering import (
    FEATURE_COLUMNS,
    FEATURE_VERSION,
    compute_features,
    feature_columns_for,
    make_forward_returns,
)
from trading_calendar_world import (
    FEATURES,
    RANKS,
    RATIOS,
    RETURNS,
    SPREADS,
    UNRANKED,
    VOLUME_Z,
    WARM_UP,
    ClosedBar,
    Market,
    Stock,
    as_day,
    assert_labels,
    assert_same_features,
    assert_same_keys,
    assert_values,
    keys_of,
    markets,
    reference_features,
    reference_labels,
)

LABEL_COLUMNS = ["ticker", "date", "fwd_ret"]

# ---- named markets, run on every property they bear on
#: Two days missing in the middle, and a new listing with a day missing right after its first.
GAPS = Market(
    "XNYS",
    (Stock("AAA"), Stock("GAP", missing=frozenset({70, 71}), seed=1)),
    days=140,
)
NEW_LISTING = Market(
    "XETR",
    (Stock("AAA"), Stock("NEW", first=20, missing=frozenset({21}), seed=2)),
    days=120,
)
#: Closes and volumes that leave rounding behind once they are out of the window.
QUIET_AFTER_A_JUMP = Market(
    "XLON",
    (
        Stock("SPIKE", "spike", "nearly_constant_after_zero"),
        Stock("STEP", "step", "constant_after_zero", seed=1),
        Stock("THEN_FLAT", "spike_then_flat", "zeros", seed=2),
        Stock("FLAT", "flat", "constant", missing=frozenset({80}), seed=3),
    ),
    days=130,
)
#: E2's case: every stock has a bar, with volume 0, on a day the exchange was closed.
CLOSED_DAY = Market(
    "XPAR",
    (Stock("AAA"), Stock("BBB", seed=1)),
    days=130,
    start=dt.date(2019, 8, 1),
    closed=(ClosedBar(dt.date(2019, 12, 25)),),
)
#: A day the calendar library counts and `Exchange.closures` does not, with moved closes.
CLOSURE = Market(
    "XJSE",
    (Stock("AAA"), Stock("BBB", missing=frozenset({100}), seed=1)),
    days=130,
    start=dt.date(2023, 7, 3),
    closed=(ClosedBar(dt.date(2023, 12, 15), change=1.04, volume=2_000_000),),
)
#: A stock whose first bar of all is on a Saturday, three weeks before it trades.
FIRST_BAR_ON_A_WEEKEND = Market(
    "XAMS",
    (Stock("AAA"), Stock("BBB", seed=1), Stock("NEW", first=66, seed=2)),
    days=110,
    start=dt.date(2024, 1, 2),
    closed=(ClosedBar(dt.date(2024, 3, 16), "NEW", 0.95, 5),),
)
#: Days on which no stock of the market has a bar, though the exchange's calendar has them.
WHOLE_MARKET_ABSENT = Market(
    "XSWX",
    (Stock("AAA"), Stock("BBB", seed=1, missing=frozenset({90}))),
    days=140,
    absent=frozenset({75, 76, 110}),
)
#: No `exchange` column: Saturdays and holidays with a bar are sessions like any other.
NO_EXCHANGE = Market(
    None,
    (Stock("AAA"), Stock("BBB", seed=1, missing=frozenset({80}))),
    days=120,
    closed=(ClosedBar(dt.date(2024, 5, 4), change=1.04), ClosedBar(dt.date(2024, 3, 29), "AAA")),
)
NAMED = (
    GAPS,
    NEW_LISTING,
    QUIET_AFTER_A_JUMP,
    CLOSED_DAY,
    CLOSURE,
    FIRST_BAR_ON_A_WEEKEND,
    WHOLE_MARKET_ABSENT,
    NO_EXCHANGE,
)


def named_markets(test: Callable[..., None]) -> Callable[..., None]:
    """Run a property test on every named market, besides the drawn ones."""
    for market in NAMED:
        test = example(market=market)(test)
    return test


# ---- how many markets each property draws
#: A feature test computes a whole frame twice an example, so it draws fewer than Hypothesis's 100.
FRAMES = settings(max_examples=30)
LABELS = settings(max_examples=60)
#: Labels need no warm-up, so their markets may be a few days long.
short_markets = markets(days=(2, 70))
horizons = st.one_of(st.sampled_from([1, 5, 21, 63]), st.integers(1, 80))


def growing(rates: dict[str, float], days: int, code: str | None = "XNYS") -> pd.DataFrame:
    """Stocks whose close grows by a fixed rate every session, so that a return over `n` sessions
    is `(1 + rate) ** n - 1` wherever it is measured, and a longer stretch shows."""
    calendar = trading_days(dt.date(2024, 1, 2), dt.date(2024, 12, 31), code or "XNYS")[:days]
    assert len(calendar) == days
    frames = [
        pd.DataFrame(
            {
                "ticker": name,
                "date": calendar,
                "close": 100.0 * (1 + rate) ** np.arange(days),
                "volume": 1_000 + np.arange(days) * 10,
            }
        )
        for name, rate in rates.items()
    ]
    bars = pd.concat(frames, ignore_index=True)
    return bars if code is None else bars.assign(exchange=code)


def without(bars: pd.DataFrame, ticker: str, *days: dt.date) -> pd.DataFrame:
    """The frame less one ticker's bars on these days."""
    gone = (bars["ticker"] == ticker) & bars["date"].isin(days)
    assert gone.sum() == len(days), "every day to remove had a bar"
    return bars[~gone].reset_index(drop=True)


def row_of(features: pd.DataFrame, ticker: str, day: dt.date) -> "pd.Series[Any]":
    found = features[(features["ticker"] == ticker) & (features["date"] == day)]
    assert len(found) == 1, f"{len(found)} rows for {ticker} on {day}"
    return found.iloc[0]


def dates_of(frame: pd.DataFrame, ticker: str) -> list[dt.date]:
    return [day for name, day in keys_of(frame) if name == ticker]


# ---- E1: IAG.L, 2024-12-16 and 2024-12-17
E1_CLOSES = {
    dt.date(2024, 11, 15): 241.8020,
    dt.date(2024, 11, 18): 244.5009,
    dt.date(2024, 11, 19): 239.6029,
    dt.date(2024, 12, 11): 287.8833,
    dt.date(2024, 12, 13): 293.0812,
    dt.date(2024, 12, 18): 302.6773,
    dt.date(2024, 12, 20): 305.6761,
}
E1_GAP = (dt.date(2024, 12, 16), dt.date(2024, 12, 17))


def e1_bars() -> pd.DataFrame:
    """London from August 2024 to May 2025: IAG.L with the spec's closes and its two-day gap,
    made-up closes on the other days, and a second stock that traded on every session."""
    calendar = trading_days(dt.date(2024, 8, 1), dt.date(2025, 5, 30), "XLON")
    rng = np.random.default_rng(16)
    rows = []
    for ticker, level in (("IAG.L", 270.0), ("TSCO.L", 360.0)):
        for day, noise in zip(calendar, rng.normal(0.0, 0.01, len(calendar)), strict=True):
            close = level * (1 + noise)
            if ticker == "IAG.L":
                close = E1_CLOSES.get(day, close)
            rows.append((ticker, day, close, 1_000_000))
    bars = pd.DataFrame(rows, columns=["ticker", "date", "close", "volume"]).assign(exchange="XLON")
    return without(bars, "IAG.L", *E1_GAP)


# ---- P1
@FRAMES
@given(market=markets())
@named_markets
def test_p1_returns_span_exactly_their_sessions(market: Market) -> None:
    """P1: "`ret_1`, `ret_5`, `ret_21` and `mom_63` at `k` are the returns over 1, 5, 21 and 63
    sessions." """
    bars = market.bars()
    assert_values(compute_features(bars), reference_features(bars), tuple(RETURNS))


def test_p1_a_gap_does_not_stretch_a_return() -> None:
    """P1, by hand: the close grows by 1% every session, so a return over n sessions is
    1.01^n - 1 before, across and after a missing day."""
    bars = growing({"AAA": 0.002, "GAP": 0.01}, days=150)
    calendar = dates_of(bars, "AAA")
    features = compute_features(without(bars, "GAP", calendar[70]))
    mine = features[features["ticker"] == "GAP"]
    assert len(mine) > 60 and mine["date"].max() == calendar[-1]
    for name, sessions in {"ret_1": 1, "ret_5": 5, "ret_21": 21, "mom_63": 63}.items():
        np.testing.assert_allclose(mine[name], 1.01**sessions - 1, rtol=0, atol=1e-9)


def test_p1_e1_ret_5_starts_five_sessions_earlier() -> None:
    """E1: "`ret_5` on 2024-12-20 is 305.6761 / 293.0812 - 1 = 0.0430, from five sessions earlier,
    2024-12-13. Today it is 0.0618, from 2024-12-11"."""
    ret_5 = row_of(compute_features(e1_bars()), "IAG.L", dt.date(2024, 12, 20))["ret_5"]
    assert ret_5 == pytest.approx(305.6761 / 293.0812 - 1, abs=1e-9)
    assert round(ret_5, 4) == 0.0430


# ---- P2
@FRAMES
@given(market=markets())
@named_markets
def test_p2_volatility_is_the_spread_of_the_windows_daily_returns(market: Market) -> None:
    """P2: "`vol_21` and `vol_63` at `k` are the spread of `ret_1` over windows of 21 and 63
    sessions." """
    bars = market.bars()
    assert_values(compute_features(bars), reference_features(bars), tuple(SPREADS))


def test_p2_one_missing_day_removes_two_daily_returns() -> None:
    """P2: "One missing day removes two values of `ret_1`: its own and the next session's." """
    gap, k = 100, 112
    stock = Stock("GAP", missing=frozenset({gap}), seed=4)
    market = Market("XNYS", (Stock("AAA"), stock), days=130)
    row = row_of(compute_features(market.bars()), "GAP", market.calendar()[k])
    close = stock.closes(market.days)
    for name, w, held in (("vol_21", 21, 19), ("vol_63", 63, 61)):
        daily = [
            close[j] / close[j - 1] - 1 for j in range(k - w + 1, k + 1) if j not in (gap, gap + 1)
        ]
        assert len(daily) == held
        assert row[name] == pytest.approx(statistics.stdev(daily), abs=1e-9)


# ---- P3
@FRAMES
@given(market=markets())
@named_markets
def test_p3_the_average_ratio_uses_the_closes_that_exist(market: Market) -> None:
    """P3: "`ma_ratio_21` and `ma_ratio_63` at `k` are `close(k)` divided by the mean close of the
    window, minus 1." """
    bars = market.bars()
    assert_values(compute_features(bars), reference_features(bars), tuple(RATIOS))


def test_p3_a_missing_day_shortens_the_average_and_does_not_reach_further_back() -> None:
    """P3, by hand: with one day missing, the 21-session mean is over 20 closes, not over the 21
    closes that end on the day."""
    gap, k = 100, 112
    stock = Stock("GAP", missing=frozenset({gap}), seed=5)
    market = Market("XLON", (Stock("AAA"), stock), days=130)
    row = row_of(compute_features(market.bars()), "GAP", market.calendar()[k])
    close = stock.closes(market.days)
    for name, w in (("ma_ratio_21", 21), ("ma_ratio_63", 63)):
        held = [close[j] for j in range(k - w + 1, k + 1) if j != gap]
        assert len(held) == w - 1
        assert row[name] == pytest.approx(close[k] / statistics.fmean(held) - 1, abs=1e-9)


# ---- P4
@FRAMES
@given(market=markets())
@named_markets
def test_p4_volume_is_scored_against_its_window(market: Market) -> None:
    """P4: "`volume_z_21` at `k` is `(v(k) - mean) / (spread + 1e-9)`, where `v` is
    `log(1 + volume)` and the mean and spread are of `v` over 21 sessions." The drawn volumes
    include constant ones, all zeros, and constant or nearly constant ones after a zero."""
    bars = market.bars()
    assert_values(compute_features(bars), reference_features(bars), (VOLUME_Z,))


def test_p4_a_volume_of_zero_is_a_value() -> None:
    """P4: "A volume of 0 is a value, not a missing one." The day with volume 0 keeps its row,
    and counts in the mean and spread of the windows that hold it, next to a day that is missing
    and does not."""
    zero, gap = 100, 105
    stock = Stock("GAP", missing=frozenset({gap}), seed=6)
    market = Market("XNYS", (Stock("AAA"), stock), days=130)
    calendar = market.calendar()
    volume = stock.volumes(market.days).astype("float64")
    volume[zero] = 0.0
    bars = market.bars()
    bars.loc[(bars["ticker"] == "GAP") & (bars["date"] == calendar[zero]), "volume"] = 0
    features = compute_features(bars)
    for k, count in ((zero, 21), (112, 20)):
        logs = [math.log1p(volume[j]) for j in range(k - 20, k + 1) if j != gap]
        assert len(logs) == count
        z = (logs[-1] - statistics.fmean(logs)) / (statistics.stdev(logs) + 1e-9)
        assert row_of(features, "GAP", calendar[k])[VOLUME_Z] == pytest.approx(z, abs=1e-6)


# ---- P5
@FRAMES
@given(market=markets(at_least=2))
@named_markets
def test_p5_ranks_are_taken_within_the_market_and_session(market: Market) -> None:
    """P5: "`ret_5_cs_rank`, `ret_21_cs_rank`, `mom_63_cs_rank` and `ma_ratio_21_cs_rank` are the
    percentile rank of the feature among the market's tickers that have it on that session: average
    rank over the count". Half of the drawn markets have two stocks with the same closes."""
    bars = market.bars()
    assert_values(compute_features(bars), reference_features(bars), RANKS)


#: Fixed growth rates put every rank in this order on every session, with TIE1 and TIE2 equal.
ORDER = {"LOW": -0.001, "TIE1": 0.001, "TIE2": 0.001, "TOP": 0.002}


def ranks_on(features: pd.DataFrame, day: dt.date, column: str) -> dict[str, float]:
    held = features[features["date"] == day]
    return dict(zip(held["ticker"], held[column], strict=True))


def test_p5_ties_share_a_rank_and_the_largest_alone_has_one() -> None:
    """P5: "average rank over the count, so ties share a rank and the largest alone has 1.0"."""
    features = compute_features(growing(ORDER, days=90))
    assert len(features) == 4 * (90 - WARM_UP)
    for column in RANKS:
        for _, held in features.groupby("date"):
            got = dict(zip(held["ticker"], held[column], strict=True))
            assert got == pytest.approx(
                {"LOW": 1 / 4, "TIE1": 2.5 / 4, "TIE2": 2.5 / 4, "TOP": 1.0}, abs=1e-9
            ), column


@pytest.mark.parametrize(
    ("back", "ranks"),
    [
        (1, {"ret_5_cs_rank", "ret_21_cs_rank", "mom_63_cs_rank", "ma_ratio_21_cs_rank"}),
        (5, {"ret_21_cs_rank", "mom_63_cs_rank", "ma_ratio_21_cs_rank"}),
        (21, {"ret_5_cs_rank", "mom_63_cs_rank", "ma_ratio_21_cs_rank"}),
        (63, {"ret_5_cs_rank", "ret_21_cs_rank", "ma_ratio_21_cs_rank"}),
    ],
)
def test_p5_a_stock_counts_in_the_ranks_of_the_features_it_has(back: int, ranks: set[str]) -> None:
    """P5: "A ticker counts in the ranks of a feature it has, even if its own row is left out for
    lack of another one." LOW misses the day `back` sessions ago, so its row is left out; the
    others are ranked against it in `ranks`, and among themselves in the rest."""
    bars = growing(ORDER, days=130)
    calendar = dates_of(bars, "TOP")
    k = 110
    features = compute_features(without(bars, "LOW", calendar[k - back]))
    for column in RANKS:
        want = (
            {"TIE1": 2.5 / 4, "TIE2": 2.5 / 4, "TOP": 1.0}
            if column in ranks
            else {"TIE1": 1.5 / 3, "TIE2": 1.5 / 3, "TOP": 1.0}
        )
        assert ranks_on(features, calendar[k], column) == pytest.approx(want, abs=1e-9), column


@pytest.mark.parametrize(("days_missing", "counts"), [(7, True), (8, False)])
def test_p5_the_average_ratio_needs_fourteen_closes_to_be_ranked(
    days_missing: int, counts: bool
) -> None:
    """The Terms' minimum for closes, 14 of 21, seen through the ranks: with 7 days missing LOW
    still has an average and is ranked, with 8 it has none. Its own row is left out either way,
    since its daily returns fall below their minimum first."""
    bars = growing(ORDER, days=130)
    calendar = dates_of(bars, "TOP")
    k = 110
    gone = calendar[k - 6 - days_missing : k - 6]
    features = compute_features(without(bars, "LOW", *gone))
    got = ranks_on(features, calendar[k], "ma_ratio_21_cs_rank")
    n, below = (4, 1) if counts else (3, 0)
    want = {"TIE1": (below + 1.5) / n, "TIE2": (below + 1.5) / n, "TOP": 1.0}
    assert got == pytest.approx(want, abs=1e-9)


@pytest.mark.parametrize("gap_after_listing", [False, True])
def test_p5_a_new_listing_is_ranked_from_its_first_full_window(gap_after_listing: bool) -> None:
    """The Terms: a mean is missing "when the window starts before the ticker could have a full one:
    before its first bar for closes", so "a new listing waits for a full window, as it does today,
    and a day missing soon after its first bar does not lengthen the wait". LOW lists on session 70:
    its first 21-session average is on session 90, though it has 14 closes from session 83."""
    listed = 70
    bars = growing(ORDER, days=130)
    calendar = dates_of(bars, "TOP")
    bars = without(bars, "LOW", *calendar[:listed])
    if gap_after_listing:
        bars = without(bars, "LOW", calendar[listed + 1])
    features = compute_features(bars)
    for k in range(listed, 100):
        n, below = (4, 1) if k >= listed + 20 else (3, 0)
        got = ranks_on(features, calendar[k], "ma_ratio_21_cs_rank")
        want = {"TIE1": (below + 1.5) / n, "TIE2": (below + 1.5) / n, "TOP": 1.0}
        assert got == pytest.approx(want, abs=1e-9), f"session {k}"


# ---- P6
@FRAMES
@given(market=markets())
@named_markets
def test_p6_a_row_exists_exactly_when_every_feature_does(market: Market) -> None:
    """P6: "`compute_features` returns a row for a ticker on a session exactly when all 13 features
    exist there." """
    bars = market.bars()
    assert_same_keys(keys_of(compute_features(bars)), reference_features(bars))


@pytest.mark.parametrize("code", [None, "XNYS"])
@pytest.mark.parametrize("listed", [0, 9])
def test_p6_one_missing_day_leaves_out_its_five_rows_and_no_others(
    listed: int, code: str | None
) -> None:
    """P6: "a ticker's first row is at the earliest 63 sessions after its first bar, and a single
    missing day at `k` leaves out its rows at `k`, `k + 1`, `k + 5`, `k + 21` and `k + 63` and no
    others, if the ticker has no other missing day." One stock for every position the day can
    have, its second session and its last included, beside one that trades on every session."""
    days = 140
    whole = growing({"AAA": 0.001}, days, code)
    calendar = dates_of(whole, "AAA")
    one = whole.iloc[listed:]
    gaps = {f"S{k:03}": k for k in range(listed + 1, days)}
    frames = [one[one["date"] != calendar[k]].assign(ticker=name) for name, k in gaps.items()]
    features = compute_features(pd.concat([whole, *frames], ignore_index=True))
    by_ticker = {name: list(held["date"]) for name, held in features.groupby("ticker")}
    assert by_ticker.pop("AAA") == calendar[WARM_UP:]
    assert by_ticker.keys() == gaps.keys()
    for name, k in gaps.items():
        left_out = {k, k + 1, k + 5, k + 21, k + 63}
        want = [calendar[j] for j in range(listed + WARM_UP, days) if j not in left_out]
        assert by_ticker[name] == want, f"the day missing is session {k}, listed on {listed}"


def test_p6_e1_the_gap_leaves_out_these_rows() -> None:
    """E1: "The gap leaves out the feature rows of 2024-12-18 (`ret_1`), 2024-12-23 and 2024-12-24
    (`ret_5`), 2025-01-17 and 2025-01-20 (`ret_21`), and 2025-03-18 and 2025-03-19 (`mom_63`)." The
    second stock, which traded throughout, keeps every row."""
    bars = e1_bars()
    calendar = dates_of(bars, "TSCO.L")
    features = compute_features(bars)
    assert dates_of(features, "TSCO.L") == calendar[WARM_UP:]
    left_out = set(calendar[WARM_UP:]) - set(dates_of(features, "IAG.L")) - set(E1_GAP)
    assert sorted(left_out) == [
        dt.date(2024, 12, 18),
        dt.date(2024, 12, 23),
        dt.date(2024, 12, 24),
        dt.date(2025, 1, 17),
        dt.date(2025, 1, 20),
        dt.date(2025, 3, 18),
        dt.date(2025, 3, 19),
    ]


def has_last_row(sessions_ago: set[int], days: int = 101) -> bool:
    """Whether a stock that traded on every other session has a row on the last one."""
    whole = growing({"AAA": 0.001, "GAP": 0.002}, days)
    calendar = dates_of(whole, "AAA")
    bars = without(whole, "GAP", *(calendar[days - 1 - back] for back in sorted(sessions_ago)))
    return calendar[-1] in dates_of(compute_features(bars), "GAP")


#: Sessions ago that E3 allows: within the last 20, not 1 or 5.
E3_DAYS = [back for back in range(2, 21) if back != 5]


@given(back=st.lists(st.sampled_from(E3_DAYS), min_size=4, max_size=4, unique=True))
@settings(max_examples=40)
@example(back=[2, 4, 7, 9])
@example(back=[20, 18, 16, 14])
@example(back=[2, 20, 10, 12])
def test_p6_e3_three_missing_days_keep_the_row_and_a_fourth_loses_it(back: list[int]) -> None:
    """E3: "A stock has traded daily for 100 sessions, then misses three separate days, none next to
    another, within the last 20 sessions and not 1, 5 or 21 sessions ago. The 21-session window
    holds 21 - 2 x 3 = 15 daily returns, so `vol_21` exists. With a fourth such day it holds 13,
    fewer than 14, and the row is left out." """
    assume(min(abs(a - b) for a in back for b in back if a != b) > 1)
    assert has_last_row(set(back[:3]))
    assert not has_last_row(set(back))


def test_p6_the_minimum_of_21_sessions_is_fourteen_values() -> None:
    """The Terms: "Its minimum is two thirds of `w`: 14 for 21". Two neighbouring days cost three
    daily returns and two single days two each: 21 - 7 = 14, which is enough."""
    assert has_last_row({2, 3, 7, 10})


def test_p6_the_minimum_of_63_sessions_is_forty_two_values() -> None:
    """The Terms: "14 for 21 and 42 for 63". All missing days are 22 or more sessions ago, so only
    the 63-session window is short: two neighbouring days and nine single ones leave
    63 - 3 - 18 = 42 daily returns, and eleven single ones leave 41."""
    singles = {28, 31, 34, 37, 40, 43, 46, 49, 52}
    assert has_last_row({24, 25} | singles, days=130)
    assert not has_last_row({24, 26} | singles, days=130)


# ---- P7
@LABELS
@given(market=short_markets, horizon=horizons)
@example(market=GAPS, horizon=21)
@example(market=GAPS, horizon=1)
@example(market=NEW_LISTING, horizon=5)
@example(market=CLOSED_DAY, horizon=21)
@example(market=CLOSURE, horizon=21)
@example(market=WHOLE_MARKET_ABSENT, horizon=21)
@example(market=NO_EXCHANGE, horizon=21)
@example(market=QUIET_AFTER_A_JUMP, horizon=63)
def test_p7_a_label_ends_exactly_horizon_sessions_on(market: Market, horizon: int) -> None:
    """P7: "`make_forward_returns(bars, horizon)` gives a ticker on session `k` the value
    `close(k + horizon) / close(k) - 1`, and returns a row exactly when both closes exist." """
    bars = market.bars()
    assert_labels(make_forward_returns(bars, horizon), reference_labels(bars, horizon))


@pytest.mark.parametrize("horizon", [1, 5, 21])
def test_p7_every_stock_on_a_session_ends_on_the_same_date(horizon: int) -> None:
    """P7: "So on any one session every ticker's label ends on the same date. The market's last
    `horizon` sessions have no labels. A ticker that stops trading early has none on the last
    `horizon` sessions up to its last bar." By hand: every close grows by 1% a session."""
    days, gap, stops = 80, 40, 60
    bars = growing({"AAA": 0.01, "GAP": 0.01, "STOP": 0.01}, days)
    calendar = dates_of(bars, "AAA")
    bars = without(bars, "GAP", calendar[gap])
    bars = without(bars, "STOP", *calendar[stops + 1 :])
    labels = make_forward_returns(bars, horizon)
    np.testing.assert_allclose(labels["fwd_ret"], 1.01**horizon - 1, rtol=0, atol=1e-9)
    assert dates_of(labels, "AAA") == calendar[: days - horizon]
    assert dates_of(labels, "STOP") == calendar[: stops + 1 - horizon]
    assert dates_of(labels, "GAP") == [
        calendar[k] for k in range(days - horizon) if k not in (gap, gap - horizon)
    ]


def test_p7_e1_the_label_ends_on_the_market_s_21st_session() -> None:
    """E1: "The 21-session label on 2024-11-19 ends on 2024-12-18: 302.6773 / 239.6029 - 1 =
    0.2632", and "2024-11-15 and 2024-11-18 have no label, because theirs would end on the missing
    days." """
    labels = make_forward_returns(e1_bars(), 21)
    label = row_of(labels, "IAG.L", dt.date(2024, 11, 19))["fwd_ret"]
    assert label == pytest.approx(302.6773 / 239.6029 - 1, abs=1e-9)
    assert round(label, 4) == 0.2632
    labelled = set(dates_of(labels, "IAG.L"))
    assert not labelled & {dt.date(2024, 11, 15), dt.date(2024, 11, 18)}
    assert {dt.date(2024, 11, 14), dt.date(2024, 11, 20)} <= labelled


def test_p7_a_horizon_past_the_end_gives_no_labels() -> None:
    """P7: "The market's last `horizon` sessions have no labels", which may be all of them."""
    bars = growing({"AAA": 0.01, "BBB": 0.02}, days=10)
    assert len(make_forward_returns(bars, 9)) == 2
    for horizon in (10, 11, 63):
        labels = make_forward_returns(bars, horizon)
        assert len(labels) == 0 and list(labels.columns) == LABEL_COLUMNS


# ---- P8
def on_calendar(market: Market) -> pd.DataFrame:
    return replace(market, closed=()).bars()


@FRAMES
@given(market=markets(codes=tuple(EXCHANGES)), horizon=st.integers(1, 30))
@example(market=CLOSED_DAY, horizon=21)
@example(market=CLOSURE, horizon=5)
@example(market=FIRST_BAR_ON_A_WEEKEND, horizon=21)
def test_p8_a_bar_on_a_closed_day_changes_nothing(market: Market, horizon: int) -> None:
    """P8: "A bar on a date that is not a session of its market gives no feature row and no label,
    and changes neither for any other date: the results equal those of the same frame without that
    bar." """
    bars, clean = market.bars(), on_calendar(market)
    closed = {bar.day for bar in market.closed}
    features, labels = compute_features(bars), make_forward_returns(bars, horizon)
    assert not closed & {day for _, day in keys_of(features) + keys_of(labels)}
    assert_same_features(features, compute_features(clean), reference_features(clean))
    other = make_forward_returns(clean, horizon)
    assert_same_keys(keys_of(labels), keys_of(other))
    np.testing.assert_allclose(labels["fwd_ret"], other["fwd_ret"], rtol=0, atol=2e-9)


@pytest.mark.parametrize(
    ("code", "day"),
    [(ex.code, day) for ex in EXCHANGES.values() for day in ex.closures]
    + [("XETR", dt.date(2018, 5, 21)), ("XPAR", dt.date(2019, 12, 25))],
)
def test_p8_every_known_closure_is_no_session(code: str, day: dt.date) -> None:
    """The Terms: sessions are the dates "in `trading_days` for its exchange (which already leaves
    out `Exchange.closures`)", and "What is stored today" names two closed days with a bar for
    every stock. Each of them, with a bar for every stock, gives no row and moves none."""
    start = day - dt.timedelta(days=140)
    market = Market(code, (Stock("AAA"), Stock("BBB", seed=1)), days=120, start=start)
    calendar = market.calendar()
    assert calendar[WARM_UP] < day < calendar[-1]
    bars = replace(market, closed=(ClosedBar(day, change=1.04),)).bars()
    assert (bars["date"] == day).sum() == 2
    features = compute_features(bars)
    assert dates_of(features, "AAA") == dates_of(features, "BBB") == calendar[WARM_UP:]
    assert_values(features, reference_features(market.bars()), FEATURES)
    assert_labels(make_forward_returns(bars, 21), reference_labels(market.bars(), 21))


def test_p8_a_frame_of_closed_days_only_gives_nothing() -> None:
    """P8 at its edge: every bar is on a Saturday or Sunday, so the market has no session."""
    weekend = [
        dt.date(2024, 1, 6) + dt.timedelta(weeks=w, days=d) for w in range(60) for d in (0, 1)
    ]
    bars = pd.DataFrame({"ticker": "AAA", "date": weekend, "close": 50.0, "volume": 10})
    bars["close"] += np.arange(len(bars)) % 7
    for frame, columns in (
        (compute_features(bars.assign(exchange="XETR")), ["ticker", "date", *FEATURES]),
        (make_forward_returns(bars.assign(exchange="XETR"), 1), LABEL_COLUMNS),
    ):
        assert len(frame) == 0 and list(frame.columns) == columns
    assert len(compute_features(bars)) == 120 - WARM_UP, "without an exchange they are sessions"


def test_p8_e2_paris_on_christmas_day() -> None:
    """E2: "There is no row and no label on 2019-12-25. `ret_1` on 2019-12-27 is
    37.4740 / 37.3053 - 1 = 0.0045, from 2019-12-24." Every stock has a bar on 2019-12-25, with
    volume 0 and the close of the day before."""
    before, closed, after = dt.date(2019, 12, 24), dt.date(2019, 12, 25), dt.date(2019, 12, 27)
    calendar = trading_days(dt.date(2019, 8, 1), dt.date(2020, 3, 31), "XPAR")
    assert closed not in calendar and calendar.index(after) == calendar.index(before) + 1
    rng = np.random.default_rng(25)
    rows = []
    for ticker in ("AC.PA", "OR.PA"):
        close = dict(zip(calendar, 37.0 * (1 + rng.normal(0, 0.01, len(calendar))), strict=True))
        close |= {before: 37.3053, after: 37.4740}
        rows += [(ticker, day, value, 1_000_000) for day, value in close.items()]
        rows.append((ticker, closed, 37.3053, 0))
    bars = pd.DataFrame(rows, columns=["ticker", "date", "close", "volume"]).assign(exchange="XPAR")
    features, labels = compute_features(bars), make_forward_returns(bars, 21)
    assert closed not in dates_of(features, "AC.PA") + dates_of(labels, "AC.PA")
    ret_1 = row_of(features, "AC.PA", after)["ret_1"]
    assert ret_1 == pytest.approx(37.4740 / 37.3053 - 1, abs=1e-9)
    assert round(ret_1, 4) == 0.0045


# ---- P9
@FRAMES
@given(
    market=markets(codes=tuple(EXCHANGES), closed=False),
    absent=st.frozensets(st.integers(0, 69), min_size=1, max_size=4),
    horizon=st.integers(1, 30),
)
@example(market=WHOLE_MARKET_ABSENT, absent=frozenset({75, 76, 110}), horizon=21)
def test_p9_a_day_no_stock_traded_is_no_session(
    market: Market, absent: frozenset[int], horizon: int
) -> None:
    """P9: "A calendar day on which no ticker of the market has a bar is not a session. Returns
    count over it as they do over a weekend". So the results are those of the same bars with no
    exchange named, where the sessions are the dates in the frame."""
    bars = replace(market, absent=absent).bars()
    assume(len(bars) > 0)
    unnamed = bars.drop(columns="exchange")
    want = reference_features(unnamed)
    features = compute_features(bars)
    assert_same_keys(keys_of(features), want)
    assert_values(features, want, FEATURES)
    assert_labels(make_forward_returns(bars, horizon), reference_labels(unnamed, horizon))


def test_p9_no_row_is_left_out_for_a_day_no_stock_traded() -> None:
    """P9: "and no row is left out because of it." By hand: two stocks that share every bar, on a
    calendar with three days that neither has."""
    bars = growing({"AAA": 0.01, "BBB": 0.01}, days=150)
    calendar = dates_of(bars, "AAA")
    absent = {80, 81, 100}
    bars = bars[~bars["date"].isin([calendar[k] for k in absent])].reset_index(drop=True)
    sessions = [day for k, day in enumerate(calendar) if k not in absent]
    features, labels = compute_features(bars), make_forward_returns(bars, 21)
    for name in ("AAA", "BBB"):
        assert dates_of(features, name) == sessions[WARM_UP:]
        assert dates_of(labels, name) == sessions[:-21]
    day_after = row_of(features, "AAA", calendar[82])
    assert day_after["ret_1"] == pytest.approx(1.01**3 - 1, abs=1e-9)


# ---- P10
@settings(max_examples=15)
@given(st.data())
def test_p10_each_market_gets_the_rows_it_gets_alone(data: st.DataObject) -> None:
    """P10: "In a frame of several markets, each market's rows equal those it gets in a frame of its
    own, whatever the other markets' calendars, closures or gaps." """
    codes = data.draw(st.permutations(list(EXCHANGES)))[: data.draw(st.integers(2, 3))]
    drawn = [data.draw(markets(codes=(code,), days=(66, 100), tag=code)) for code in codes]
    horizon = data.draw(st.integers(1, 30))
    check_markets_together(drawn, horizon)


def test_p10_markets_with_different_calendars_do_not_mix() -> None:
    """P10 on named markets over the same months: New York open and Johannesburg closed for its
    2023-12-15, London with a gap, and Paris with bars on the day Johannesburg was closed."""
    start, stocks = dt.date(2023, 7, 3), (Stock("A"), Stock("B", seed=1))

    def named(code: str, *members: Stock) -> tuple[Stock, ...]:
        return tuple(replace(s, name=f"{s.name}.{code}") for s in members)

    closure = ClosedBar(dt.date(2023, 12, 15), change=0.95, volume=9)
    gap = Stock("C", missing=frozenset({80, 95}), seed=2)
    drawn = [
        Market("XNYS", named("US", *stocks), 140, start, absent=frozenset({90})),
        Market("XJSE", named("JO", *stocks), 140, start, closed=(closure,)),
        Market("XLON", named("L", *stocks, gap), 140, start),
        Market("XPAR", named("PA", *stocks), 140, start),
    ]
    check_markets_together(drawn, 21)


def check_markets_together(drawn: list[Market], horizon: int) -> None:
    frames = [market.bars() for market in drawn]
    together = pd.concat(frames, ignore_index=True)
    want = reference_features(together)
    alone = pd.concat([compute_features(f) for f in frames], ignore_index=True)
    features = compute_features(together)
    assert_same_features(features, alone, want)
    labels = make_forward_returns(together, horizon)
    apart = pd.concat([make_forward_returns(f, horizon) for f in frames], ignore_index=True)
    assert_same_keys(keys_of(labels), keys_of(apart))
    assert_labels(labels, reference_labels(together, horizon))
    for frame in (features, labels):
        assert keys_of(frame) == sorted(keys_of(frame))


@pytest.mark.parametrize("beside_a_known_market", [False, True])
@pytest.mark.parametrize("days", [3, 80])
def test_p10_an_unknown_exchange_raises_as_get_exchange_does(
    days: int, beside_a_known_market: bool
) -> None:
    """P10: "An unknown exchange code raises the `ValueError` that `get_exchange` raises." """
    with pytest.raises(ValueError) as expected:
        get_exchange("XTSE")
    bars = growing({"AAA": 0.01}, days).assign(exchange="XTSE")
    if beside_a_known_market:
        bars = pd.concat([growing({"BBB": 0.01}, days), bars], ignore_index=True)
    with pytest.raises(ValueError) as features:
        compute_features(bars)
    with pytest.raises(ValueError) as labels:
        make_forward_returns(bars, 1)
    assert str(features.value) == str(labels.value) == str(expected.value)


# ---- P11
def by_row(bars: pd.DataFrame) -> pd.DataFrame:
    """The same bars with no exchange named and only one market in them: with no gap and no closed
    day, counting that market's dates is what counting each stock's stored rows gives."""
    assert len(set(bars["exchange"])) == 1
    return bars.drop(columns="exchange")


@FRAMES
@given(market=markets(codes=tuple(EXCHANGES), gaps=False, closed=False), horizon=st.integers(1, 30))
@example(market=replace(GAPS, stocks=(Stock("AAA"), Stock("BBB", seed=1))), horizon=21)
@example(market=replace(QUIET_AFTER_A_JUMP, stocks=QUIET_AFTER_A_JUMP.stocks[:3]), horizon=5)
def test_p11_nothing_changes_where_there_is_no_gap(market: Market, horizon: int) -> None:
    """P11: "When every ticker has a bar on every session from its first bar to its last, and every
    date is a session, both functions return what they return today: the same rows, with the same
    values within the tolerance." Today both count each stock's stored rows. Restated here: the
    n-th bar back in the stock's own list. This passed on the row-counting code too."""
    bars = market.bars()
    want: dict[tuple[str, dt.date], float] = {}
    first_rows: dict[str, list[dt.date]] = {}
    momentum: dict[tuple[str, dt.date], float] = {}
    for name, held in bars.groupby("ticker"):
        days, close = list(held["date"]), held["close"].to_numpy()
        first_rows[str(name)] = days[WARM_UP:]
        for i in range(len(days) - horizon):
            want[(str(name), days[i])] = close[i + horizon] / close[i] - 1
        for i in range(WARM_UP, len(days)):
            momentum[(str(name), days[i])] = close[i] / close[i - WARM_UP] - 1
    assert_labels(make_forward_returns(bars, horizon), want)
    features = compute_features(bars)
    for name, days in first_rows.items():
        assert dates_of(features, name) == days
    for key, value in zip(keys_of(features), features["mom_63"], strict=True):
        assert abs(value - momentum[key]) <= 1e-9
    assert_values(features, reference_features(by_row(bars)), FEATURES)


# ---- P12
@FRAMES
@given(market=markets(), cut=st.integers(64, 124))
@example(market=GAPS, cut=72)
@example(market=GAPS, cut=139)
@example(market=CLOSED_DAY, cut=105)
@example(market=WHOLE_MARKET_ABSENT, cut=77)
def test_p12_no_feature_depends_on_a_later_bar(market: Market, cut: int) -> None:
    """P12: "Features on session `k` depend on no bar after `s[k]`: cutting the frame after `s[k]`
    leaves every feature row up to `s[k]` as it was." """
    bars = market.bars()
    last = market.calendar()[min(cut, market.days - 1)]
    early = bars[bars["date"] <= last].reset_index(drop=True)
    assume(len(early) > 0)
    whole = compute_features(bars)
    assert_same_features(
        compute_features(early),
        whole[whole["date"] <= last],
        reference_features(bars),
    )


# ---- P13
@FRAMES
@given(market=markets(at_least=2), pick=st.integers(0, 10_000), horizon=st.integers(1, 30))
@example(market=GAPS, pick=100, horizon=21)
@example(market=NEW_LISTING, pick=150, horizon=5)
@example(market=QUIET_AFTER_A_JUMP, pick=32, horizon=21)
def test_p13_one_stock_s_bar_changes_no_other_stock(
    market: Market, pick: int, horizon: int
) -> None:
    """P13: "Removing one bar of one ticker, on a date where another ticker of its market has one,
    changes no label and none of the nine unranked features of any other ticker. Putting it back
    restores every row, so a bar that arrives late repairs the rows it had left out." """
    bars = market.bars()
    shared = bars.index[bars["date"].map(bars["date"].value_counts()) > 1]
    assume(len(shared) > 0)
    late = bars.loc[[shared[pick % len(shared)]]]
    ticker = late["ticker"].iloc[0]
    fewer = bars.drop(index=late.index).reset_index(drop=True)
    want = reference_features(bars)

    def others(frame: pd.DataFrame) -> pd.DataFrame:
        return frame[frame["ticker"] != ticker].reset_index(drop=True)

    before, labels = compute_features(bars), make_forward_returns(bars, horizon)
    after, fewer_labels = compute_features(fewer), make_forward_returns(fewer, horizon)
    assert_same_features(others(after), others(before), want, UNRANKED)
    assert_same_keys(keys_of(others(fewer_labels)), keys_of(others(labels)))
    np.testing.assert_allclose(
        others(fewer_labels)["fwd_ret"], others(labels)["fwd_ret"], rtol=0, atol=2e-9
    )
    restored = pd.concat([fewer, late], ignore_index=True)
    assert_same_features(compute_features(restored), before, want)
    assert_labels(make_forward_returns(restored, horizon), reference_labels(bars, horizon))


# ---- P14
@FRAMES
@given(market=markets(), seed=st.integers(0, 1000), horizon=st.integers(1, 30))
@example(market=GAPS, seed=0, horizon=21)
@example(market=CLOSED_DAY, seed=1, horizon=21)
@example(market=NO_EXCHANGE, seed=2, horizon=5)
def test_p14_the_shape_of_both_results(market: Market, seed: int, horizon: int) -> None:
    """P14: "Both functions return the columns they return today, sorted by ticker then date with a
    fresh index and no repeated ticker and date. No returned value is missing or infinite. The order
    of the input rows does not matter, and the input frame is not modified." """
    bars = market.bars()
    shuffled = bars.sample(frac=1, random_state=seed)
    kept = shuffled.copy(deep=True)
    features, labels = compute_features(shuffled), make_forward_returns(shuffled, horizon)
    pd.testing.assert_frame_equal(shuffled, kept)
    assert list(features.columns) == ["ticker", "date", *FEATURES]
    assert list(labels.columns) == LABEL_COLUMNS
    for frame in (features, labels):
        keys = keys_of(frame)
        assert keys == sorted(set(keys))
        assert list(frame.index) == list(range(len(frame)))
        assert np.isfinite(frame.drop(columns=["ticker", "date"]).to_numpy(dtype="float64")).all()
    assert_same_features(features, compute_features(bars), reference_features(bars))
    assert_labels(labels, reference_labels(bars, horizon))


@pytest.mark.parametrize("with_exchange", [False, True])
@pytest.mark.parametrize("typed", [False, True])
def test_p14_an_empty_frame_gives_an_empty_frame(with_exchange: bool, typed: bool) -> None:
    """P14: "An empty frame with the right columns gives an empty frame with the output columns."
    Both an empty table and a frame whose rows were all filtered away."""
    bars = growing({"AAA": 0.01}, 5, "XNYS" if with_exchange else None)
    empty = bars.iloc[:0] if typed else pd.DataFrame(columns=list(bars.columns))
    features, labels = compute_features(empty), make_forward_returns(empty, 21)
    assert len(features) == 0 and list(features.columns) == ["ticker", "date", *FEATURES]
    assert len(labels) == 0 and list(labels.columns) == LABEL_COLUMNS


def test_p14_a_market_too_young_for_a_row_gives_an_empty_frame() -> None:
    """P14 with P6: 63 sessions are one too few for a first row, and 64 give one."""
    columns = ["ticker", "date", *FEATURES]
    young = compute_features(growing({"AAA": 0.01}, 63))
    assert len(young) == 0 and list(young.columns) == columns
    assert len(compute_features(growing({"AAA": 0.01}, 64))) == 1


# ---- P15
@pytest.mark.parametrize("market", [GAPS, CLOSED_DAY, NO_EXCHANGE], ids=["gaps", "closed", "none"])
def test_p15_dates_come_back_as_the_type_they_went_in(market: Market) -> None:
    """P15: "`date` may hold `datetime.date` values or pandas `Timestamp`s at midnight. Both give
    the same rows, and each comes back as the type it went in." Timestamps both in a datetime
    column and as plain objects."""
    bars = market.bars()
    stamps = [pd.Timestamp(day) for day in bars["date"]]
    frames: dict[str, tuple[pd.DataFrame, type]] = {
        "dates": (bars, dt.date),
        "datetime column": (bars.assign(date=pd.to_datetime(bars["date"])), pd.Timestamp),
        "timestamp objects": (bars.assign(date=pd.Series(stamps, dtype=object)), pd.Timestamp),
    }
    want, labels = reference_features(bars), reference_labels(bars, 21)
    assert want and labels
    for name, (frame, kind) in frames.items():
        for got in (compute_features(frame), make_forward_returns(frame, 21)):
            assert len(got) > 0
            assert {type(day) for day in got["date"]} == {kind}, name
            assert all(as_day(day) == pd.Timestamp(day).date() for day in got["date"])
        assert_same_keys(keys_of(compute_features(frame)), want)
        assert_values(compute_features(frame), want, FEATURES)
        assert_labels(make_forward_returns(frame, 21), labels)


# ---- P16
def test_p16_the_feature_version_is_v2() -> None:
    """P16: "`FEATURE_VERSION` is `"v2"`." """
    assert FEATURE_VERSION == "v2"


def test_p16_the_feature_columns_are_unchanged() -> None:
    """P16: "`FEATURE_COLUMNS` and `feature_columns_for` are unchanged." Today's 13 names, in
    today's order, for every market and for the default."""
    todays = [
        "ret_1",
        "ret_5",
        "ret_21",
        "mom_63",
        "vol_21",
        "vol_63",
        "ma_ratio_21",
        "ma_ratio_63",
        "volume_z_21",
        "ret_5_cs_rank",
        "ret_21_cs_rank",
        "mom_63_cs_rank",
        "ma_ratio_21_cs_rank",
    ]
    assert list(FEATURE_COLUMNS) == todays == list(FEATURES)
    for code in (None, *EXCHANGES):
        assert feature_columns_for(code) == todays, code
