"""Spec tests for transaction taxes: P1-P14 and P18, with the examples E1-E11.

Written from docs/specs/transaction-taxes.md alone. The rates are the spec's table, written out
below, so no test reads them from the code. P15 and P16 (where the market is passed on to the
scoring) are in test_spec_transaction_taxes_pipeline.py, and P17 (the books endpoint) is in
tests/integration/test_spec_transaction_taxes_db.py.

Taxes leave much of today's behaviour as it is by design, so some properties (P11, P12 and the
first half of P18) already hold on code that charges no tax at all. Each of those tests also
checks that the book or backtest it compares is taxed on the days it trades, so it cannot pass on
code that ignores the market.

The new names are looked up when a test runs, not when this module is imported, so that until
they exist each test fails on its own.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib
import itertools
import math
import string
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from quantpulse.data import calendar as cal
from quantpulse.ml import pipeline
from quantpulse.ml.backtest import BacktestConfig, BacktestResult, run_backtest
from quantpulse.ml.portfolio import BookConfig, build_book

NAN = float("nan")
TOLERANCE = 1e-12  # the spec's "to within 1e-12" (P5, P10, P13)
TRADING_DAYS = 252
FIRST_DATE = dt.date(2018, 1, 1)  # "every date from 2018-01-01 on"
PARIS_CHANGE = dt.date(2025, 4, 1)
PARIS_EVE = dt.date(2025, 3, 31)

#: The spec's rate table: market -> [(first trade date, on_buy, on_sell)], in date order.
#: "Every date" starts at dt.date.min, as the Interface writes it.
SPEC_RATES: dict[str, list[tuple[dt.date, float, float]]] = {
    "XLON": [(dt.date.min, 0.005, 0.0)],
    "XJSE": [(dt.date.min, 0.0025, 0.0)],
    "XPAR": [(dt.date.min, 0.003, 0.0), (PARIS_CHANGE, 0.004, 0.0)],
    "XSWX": [(dt.date.min, 0.00075, 0.00075)],
    "XNYS": [(dt.date.min, 0.0, 0.0)],
    "XETR": [(dt.date.min, 0.0, 0.0)],
    "XAMS": [(dt.date.min, 0.0, 0.0)],
}
MARKETS = tuple(sorted(SPEC_RATES))
TAXED = ["XJSE", "XLON", "XPAR", "XSWX"]
UNTAXED = ["XAMS", "XETR", "XNYS"]
SALES_UNTAXED = [code for code in MARKETS if all(sell == 0 for _, _, sell in SPEC_RATES[code])]


def calendar_day(on: dt.date) -> dt.date:
    """The calendar day of a date or a midnight Timestamp (a Timestamp is a datetime)."""
    return on.date() if isinstance(on, dt.datetime) else on


def spec_rates(code: str, on: dt.date) -> tuple[float, float]:
    """The pair the table puts in force for `code` on `on`."""
    day = calendar_day(on)
    pair = (NAN, NAN)
    for since, on_buy, on_sell in SPEC_RATES[code]:
        if since <= day:
            pair = (on_buy, on_sell)
    return pair


def spec_tax(prev: Mapping[str, float], new: Mapping[str, float], code: str, on: dt.date) -> float:
    """Terms: on_buy x bought + on_sell x sold, a missing ticker having weight 0."""
    on_buy, on_sell = spec_rates(code, on)
    bought = sold = 0.0
    for ticker in set(prev) | set(new):
        change = new.get(ticker, 0.0) - prev.get(ticker, 0.0)
        bought += max(change, 0.0)
        sold += max(-change, 0.0)
    return on_buy * bought + on_sell * sold


def book_day_tax(code: str, on: dt.date, turnover: float, delta_net: float) -> float:
    """P10: on_buy x (turnover + dnet/2) + on_sell x (turnover - dnet/2), at the day's rates."""
    on_buy, on_sell = spec_rates(code, on)
    return on_buy * (turnover + delta_net / 2) + on_sell * (turnover - delta_net / 2)


def tax_rates(code: str, on: dt.date) -> tuple[float, float]:
    return cal.tax_rates(code, on)


def transaction_tax(
    prev: Mapping[str, float], new: Mapping[str, float], exchange: str, on: dt.date
) -> float:
    costs = importlib.import_module("quantpulse.ml.costs")
    return costs.transaction_tax(prev, new, exchange, on)


def same(a: float, b: float) -> bool:
    """Equal, counting two NaNs as the same result."""
    return (math.isnan(a) and math.isnan(b)) or a == b


# --- strategies -----------------------------------------------------------------------------------

TICKERS = ("A", "B", "C", "D", "E", "F")
markets = st.sampled_from(MARKETS)
#: Any date the spec covers, with the day before and the day of the Paris change drawn often.
trade_dates = st.one_of(
    st.sampled_from([PARIS_EVE, PARIS_CHANGE, FIRST_DATE]),
    st.dates(min_value=FIRST_DATE, max_value=dt.date(2100, 12, 31)),
)
weight = st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_subnormal=False)
weights = st.dictionaries(st.sampled_from(TICKERS), weight, max_size=len(TICKERS))


@st.composite
def sell_only_trades(draw: st.DrawFn) -> tuple[dict[str, float], dict[str, float]]:
    """A trade in which no ticker's weight rises: longs cut or closed, shorts opened or added."""
    prev = draw(weights)
    new: dict[str, float] = {}
    for ticker in TICKERS:
        before = prev.get(ticker, 0.0)
        after = before - draw(st.floats(min_value=0.0, max_value=1.0, allow_subnormal=False))
        # A ticker left out has weight 0, so only one that ends at 0 may be left out.
        if after != 0.0 or draw(st.booleans()):
            new[ticker] = after
    return prev, new


# --- Rates: P1-P4 ---------------------------------------------------------------------------------


def test_p1_the_table_covers_every_market_in_exchanges() -> None:
    """P1. "For every market in `EXCHANGES` and every date from 2018-01-01 on, `tax_rates(code, on)`
    returns exactly the table's pair": the table names each market, and no other."""
    assert set(cal.EXCHANGES) == set(SPEC_RATES)


@pytest.mark.parametrize("code", MARKETS)
@given(on=st.dates(min_value=FIRST_DATE))
@example(on=FIRST_DATE)
@example(on=PARIS_EVE)
@example(on=PARIS_CHANGE)
@example(on=dt.date.max)
def test_p1_tax_rates_returns_the_tables_pair(code: str, on: dt.date) -> None:
    """P1. "For every market in `EXCHANGES` and every date from 2018-01-01 on, `tax_rates(code, on)`
    returns exactly the table's pair (compared with `==` to the literals above).\""""
    assert tax_rates(code, on) == spec_rates(code, on)


@pytest.mark.parametrize("code", MARKETS)
@given(on=st.dates(min_value=FIRST_DATE, max_value=dt.date(2262, 4, 10)))
@example(on=FIRST_DATE)
@example(on=PARIS_EVE)
@example(on=PARIS_CHANGE)
def test_p1_a_midnight_timestamp_gives_the_same_pair_as_its_date(code: str, on: dt.date) -> None:
    """P1. "`on` may be a `datetime.date` or a pandas `Timestamp` at midnight, and the two give the
    same pair for the same day.\""""
    assert tax_rates(code, pd.Timestamp(on)) == tax_rates(code, on) == spec_rates(code, on)


def test_p1_paris_moves_from_0_003_to_0_004_on_2025_04_01() -> None:
    """P1. "XPAR returns `(0.003, 0.0)` on 2025-03-31 and `(0.004, 0.0)` on 2025-04-01.\""""
    assert tax_rates("XPAR", PARIS_EVE) == (0.003, 0.0)
    assert tax_rates("XPAR", PARIS_CHANGE) == (0.004, 0.0)
    assert tax_rates("XPAR", pd.Timestamp(PARIS_EVE)) == (0.003, 0.0)
    assert tax_rates("XPAR", pd.Timestamp(PARIS_CHANGE)) == (0.004, 0.0)


@pytest.mark.parametrize("code", MARKETS)
def test_p2_no_scheduled_rate_is_negative_or_as_large_as_one_percent(code: str) -> None:
    """P2. "No rate in any market's schedule is negative or as large as 0.01.\""""
    schedule = cal.get_exchange(code).transaction_taxes
    for entry in schedule:
        assert 0.0 <= entry.on_buy < 0.01, entry
        assert 0.0 <= entry.on_sell < 0.01, entry


def test_p3_an_exchange_cannot_be_built_without_its_tax_schedule() -> None:
    """P3. "`Exchange` cannot be constructed without stating its tax schedule (no default)\"."""
    field = {f.name: f for f in dataclasses.fields(cal.Exchange)}.get("transaction_taxes")
    assert field is not None, "Exchange has no transaction_taxes field"
    assert field.default is dataclasses.MISSING
    assert field.default_factory is dataclasses.MISSING
    london = cal.get_exchange("XLON")
    stated = {
        f.name: getattr(london, f.name)
        for f in dataclasses.fields(cal.Exchange)
        if f.init and f.name != "transaction_taxes"
    }
    with pytest.raises(TypeError, match="transaction_taxes"):
        cal.Exchange(**stated)


@given(prev=weights, new=weights, on=trade_dates)
def test_p3_an_empty_schedule_means_no_tax(
    prev: dict[str, float], new: dict[str, float], on: dt.date
) -> None:
    """P3. "`()` means none": a market registered with an empty schedule pays nothing."""
    market = dataclasses.replace(cal.get_exchange("XLON"), code="XTST", transaction_taxes=())
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(cal.EXCHANGES, "XTST", market)
        assert tax_rates("XTST", on) == (0.0, 0.0)
        assert transaction_tax(prev, new, "XTST", on) == 0.0


unknown_codes = st.text(string.ascii_letters + string.digits, min_size=1, max_size=6).filter(
    lambda code: code.upper() not in cal.EXCHANGES
)


@given(code=unknown_codes, on=trade_dates)
@example(code="XXXX", on=PARIS_CHANGE)
def test_p4_tax_rates_raises_get_exchanges_error_for_an_unknown_market(
    code: str, on: dt.date
) -> None:
    """P4. "`tax_rates` ... raise[s] the same `ValueError` that `get_exchange` raises for an unknown
    market code.\""""
    with pytest.raises(ValueError) as expected:
        cal.get_exchange(code)
    with pytest.raises(ValueError) as raised:
        tax_rates(code, on)
    assert type(raised.value) is type(expected.value)
    assert str(raised.value) == str(expected.value)


@given(code=unknown_codes, prev=weights, new=weights, on=trade_dates)
@example(code="XXXX", prev={}, new={"A": 0.1}, on=PARIS_CHANGE)
def test_p4_transaction_tax_raises_get_exchanges_error_for_an_unknown_market(
    code: str, prev: dict[str, float], new: dict[str, float], on: dt.date
) -> None:
    """P4. "`tax_rates` and `transaction_tax` raise the same `ValueError` that `get_exchange`
    raises for an unknown market code.\""""
    with pytest.raises(ValueError) as expected:
        cal.get_exchange(code)
    with pytest.raises(ValueError) as raised:
        transaction_tax(prev, new, code, on)
    assert type(raised.value) is type(expected.value)
    assert str(raised.value) == str(expected.value)


# --- The tax of one trade: P5-P9 and E1-E8 --------------------------------------------------------

ANY_DATES = (FIRST_DATE, dt.date(2026, 12, 14))
#: The spec's Examples table, E1-E8: (id, market, date or None for "any", prev, new, tax).
EXAMPLES: list[tuple[str, str, dt.date | None, dict[str, float], dict[str, float], float]] = [
    ("E1", "XLON", None, {}, {"A": 0.05, "B": -0.05}, 0.00025),
    ("E2", "XLON", None, {"A": -0.05}, {"A": 0.05}, 0.0005),
    ("E3", "XSWX", None, {"A": 0.05}, {"B": 0.05}, 0.000075),
    ("E4", "XPAR", PARIS_EVE, {}, {"A": 0.1}, 0.0003),
    ("E5", "XPAR", PARIS_CHANGE, {}, {"A": 0.1}, 0.0004),
    ("E6", "XJSE", None, {"A": 0.1}, {}, 0.0),
    ("E7", "XNYS", None, {"A": 0.5}, {"B": -0.5}, 0.0),
    ("E8", "XETR", None, {}, {"A": 0.25, "B": 0.25}, 0.0),
]


@pytest.mark.parametrize(
    ("code", "on", "prev", "new", "tax"),
    [row[1:] for row in EXAMPLES],
    ids=[row[0] for row in EXAMPLES],
)
def test_p5_the_spec_examples_e1_to_e8(
    code: str, on: dt.date | None, prev: dict[str, float], new: dict[str, float], tax: float
) -> None:
    """P5. "It equals `on_buy x bought + on_sell x sold` at the rates in force on the trade date, to
    within 1e-12", on the spec's worked examples E1-E8."""
    for day in ANY_DATES if on is None else (on,):
        assert spec_tax(prev, new, code, day) == pytest.approx(tax, abs=TOLERANCE)  # the reference
        assert abs(transaction_tax(prev, new, code, day) - tax) <= TOLERANCE


@given(prev=weights, new=weights, code=markets, on=trade_dates)
@example(prev={}, new={"A": 0.05, "B": -0.05}, code="XLON", on=PARIS_CHANGE)
@example(prev={"A": 0.05}, new={"B": 0.05}, code="XSWX", on=PARIS_CHANGE)
@example(prev={}, new={"A": 0.1}, code="XPAR", on=PARIS_EVE)
@example(prev={}, new={"A": 0.1}, code="XPAR", on=PARIS_CHANGE)
def test_p5_tax_is_on_buy_times_bought_plus_on_sell_times_sold(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P5. "It equals `on_buy x bought + on_sell x sold` at the rates in force on the trade date, to
    within 1e-12.\""""
    assert abs(transaction_tax(prev, new, code, on) - spec_tax(prev, new, code, on)) <= TOLERANCE


@given(prev=weights, new=weights, code=markets, on=trade_dates)
def test_p6_tax_is_never_negative(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P6. "It is never negative.\""""
    assert transaction_tax(prev, new, code, on) >= 0.0


@given(held=weights, code=markets, on=trade_dates)
@example(held={}, code="XSWX", on=PARIS_CHANGE)
@example(held={"A": -0.5, "B": 0.5}, code="XLON", on=PARIS_CHANGE)
def test_p6_a_trade_that_changes_nothing_pays_nothing(
    held: dict[str, float], code: str, on: dt.date
) -> None:
    """P6. "It is zero when `prev == new`.\""""
    assert transaction_tax(held, dict(held), code, on) == 0.0


@given(prev=weights, new=weights, code=st.sampled_from(UNTAXED), on=trade_dates)
def test_p6_a_market_whose_rates_are_both_zero_pays_nothing(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P6. "It is zero ... in any market whose rates are both zero.\""""
    assert transaction_tax(prev, new, code, on) == 0.0


@given(trade=sell_only_trades(), code=st.sampled_from(SALES_UNTAXED), on=trade_dates)
@example(trade=({"A": 0.1}, {}), code="XJSE", on=PARIS_CHANGE)
@example(trade=({}, {"A": -0.1}), code="XLON", on=PARIS_CHANGE)
@example(trade=({"A": 0.3}, {"A": -0.2}), code="XPAR", on=PARIS_EVE)
def test_p6_a_trade_that_only_sells_pays_nothing_where_sales_are_untaxed(
    trade: tuple[dict[str, float], dict[str, float]], code: str, on: dt.date
) -> None:
    """P6. "In a market whose `on_sell` is zero, it is also zero for a trade that only sells.\""""
    prev, new = trade
    assert transaction_tax(prev, new, code, on) == 0.0


def _alone(weights: Mapping[str, float], ticker: str) -> dict[str, float]:
    return {ticker: weights[ticker]} if ticker in weights else {}


@given(prev=weights, new=weights, code=markets, on=trade_dates)
@example(prev={"A": 0.05}, new={"B": 0.05}, code="XSWX", on=PARIS_CHANGE)
def test_p7_the_tax_is_the_sum_of_each_tickers_own_tax(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P7. "It is the sum of each ticker's own tax.\""""
    whole = transaction_tax(prev, new, code, on)
    parts = sum(
        transaction_tax(_alone(prev, t), _alone(new, t), code, on) for t in set(prev) | set(new)
    )
    assert abs(whole - parts) <= TOLERANCE


@given(prev=weights, new=weights, code=markets, on=trade_dates)
def test_p7_the_order_of_tickers_does_not_matter(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P7. "...so the order of tickers doesn't matter.\""""
    backwards_prev = dict(reversed(list(prev.items())))
    backwards_new = dict(reversed(list(new.items())))
    assert (
        abs(
            transaction_tax(prev, new, code, on)
            - transaction_tax(backwards_prev, backwards_new, code, on)
        )
        <= TOLERANCE
    )


@given(prev=weights, new=weights, code=markets, on=trade_dates)
@example(prev={"A": 0.1}, new={}, code="XSWX", on=PARIS_CHANGE)
@example(prev={}, new={"A": -0.1}, code="XSWX", on=PARIS_CHANGE)
def test_p7_a_ticker_missing_from_one_mapping_counts_as_weight_zero(
    prev: dict[str, float], new: dict[str, float], code: str, on: dt.date
) -> None:
    """P7. "A ticker present in only one of the two mappings counts as weight 0 in the other.\""""
    tickers = set(prev) | set(new)
    explicit_prev = {t: prev.get(t, 0.0) for t in tickers}
    explicit_new = {t: new.get(t, 0.0) for t in tickers}
    assert (
        abs(
            transaction_tax(prev, new, code, on)
            - transaction_tax(explicit_prev, explicit_new, code, on)
        )
        <= TOLERANCE
    )


@given(prev=weights, new=weights, held=weight, code=markets, on=trade_dates)
@example(prev={}, new={}, held=0.5, code="XSWX", on=PARIS_CHANGE)
def test_p7_adding_a_ticker_held_unchanged_changes_nothing(
    prev: dict[str, float], new: dict[str, float], held: float, code: str, on: dt.date
) -> None:
    """P7. "Adding a ticker whose weight is the same in both mappings changes nothing.\""""
    with_held_prev = {"Z": held, **prev}
    with_held_new = {**new, "Z": held}
    assert (
        abs(
            transaction_tax(with_held_prev, with_held_new, code, on)
            - transaction_tax(prev, new, code, on)
        )
        <= TOLERANCE
    )


@given(
    prev=weights,
    new=weights,
    k=st.floats(min_value=0.0, max_value=1000.0, allow_subnormal=False),
    code=markets,
    on=trade_dates,
)
@example(prev={}, new={"A": 0.1}, k=0.0, code="XLON", on=PARIS_CHANGE)
@example(prev={"A": -0.05}, new={"A": 0.05}, k=3.0, code="XSWX", on=PARIS_CHANGE)
def test_p8_scaling_both_mappings_by_k_scales_the_tax_by_k(
    prev: dict[str, float], new: dict[str, float], k: float, code: str, on: dt.date
) -> None:
    """P8. "Scaling both mappings by any `k >= 0` scales the tax by `k`.\""""
    scaled_prev = {t: k * w for t, w in prev.items()}
    scaled_new = {t: k * w for t, w in new.items()}
    expected = k * transaction_tax(prev, new, code, on)
    assert abs(transaction_tax(scaled_prev, scaled_new, code, on) - expected) <= TOLERANCE * max(
        1.0, k
    )


unit = st.floats(min_value=0.0, max_value=1.0, allow_subnormal=False)


@given(w=unit, code=markets, on=trade_dates, as_zero=st.booleans())
@example(w=0.05, code="XSWX", on=PARIS_CHANGE, as_zero=False)
@example(w=0.05, code="XLON", on=PARIS_CHANGE, as_zero=True)
def test_p9_covering_a_short_is_a_purchase(w: float, code: str, on: dt.date, as_zero: bool) -> None:
    """P9. "Covering a short from `-w` to 0 is a purchase of `w`.\""""
    on_buy, _ = spec_rates(code, on)
    covered = {"A": 0.0} if as_zero else {}
    assert abs(transaction_tax({"A": -w}, covered, code, on) - on_buy * w) <= TOLERANCE


@given(w=unit, v=unit, code=markets, on=trade_dates)
@example(w=0.05, v=0.05, code="XLON", on=PARIS_CHANGE)
@example(w=0.05, v=0.05, code="XSWX", on=PARIS_CHANGE)
def test_p9_flipping_a_short_to_a_long_is_a_purchase_of_both(
    w: float, v: float, code: str, on: dt.date
) -> None:
    """P9. "Flipping from `-w` to `+v` is a purchase of `w + v`.\""""
    on_buy, _ = spec_rates(code, on)
    assert abs(transaction_tax({"A": -w}, {"A": v}, code, on) - on_buy * (w + v)) <= TOLERANCE


# --- Paper books: P10-P12 and E9-E11 --------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class BookCase:
    """One market, one book configuration, and seeded random-walk prices and scores.

    Every ticker has a bar on every day, so the only day a book drops is the last, which has no
    next-day return; the spec's tests generate no other dropped day ("Out of scope").
    """

    code: str
    start: dt.date
    n_days: int
    n_tickers: int
    seed: int
    tied: bool  # scores drawn from three values, so ties at the cut-offs are common
    cfg: BookConfig

    def frames(self, as_timestamps: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
        rng = np.random.default_rng(self.seed)
        days = pd.bdate_range(self.start, periods=self.n_days)
        dates: list[Any] = list(days) if as_timestamps else [d.date() for d in days]
        tickers = [f"T{i:02d}" for i in range(self.n_tickers)]
        shape = (self.n_days, self.n_tickers)
        closes = 100.0 * np.cumprod(1 + rng.normal(0.0, 0.02, size=shape), axis=0)
        scores = (
            rng.integers(0, 3, size=shape).astype(float) if self.tied else rng.normal(size=shape)
        )
        preds, prices = [], []
        for i, day in enumerate(dates):
            version = "1" if i < self.n_days // 2 else "2"
            for j, ticker in enumerate(tickers):
                preds.append(
                    {"ticker": ticker, "date": day, "model_version": version, "score": scores[i, j]}
                )
                prices.append({"ticker": ticker, "date": day, "close": closes[i, j]})
        return pd.DataFrame(preds), pd.DataFrame(prices)

    def book(self, exchange: str, as_timestamps: bool = False) -> list[dict[str, Any]]:
        preds, prices = self.frames(as_timestamps)
        return build_book(preds, prices, self.cfg, exchange)


#: Start dates anywhere the spec covers, and often in the month before the Paris change.
book_starts = st.one_of(
    st.dates(min_value=FIRST_DATE, max_value=dt.date(2027, 12, 31)),
    st.dates(min_value=PARIS_CHANGE - dt.timedelta(days=30), max_value=PARIS_CHANGE),
)


@st.composite
def book_cases(draw: st.DrawFn, codes: Sequence[str] = MARKETS, min_rebalance: int = 1) -> BookCase:
    cfg = BookConfig(
        variant=draw(st.sampled_from(["daily", "horizon", "long_only"])),
        rebalance_days=draw(st.integers(min_rebalance, 5)),
        long_q=draw(st.floats(0.1, 0.5)),
        short_q=draw(st.floats(0.1, 0.5)),
        cost_per_turnover=draw(st.floats(0.0, 0.005)),
        borrow_rate=draw(st.floats(0.0, 0.05)),
        side_weight=draw(st.floats(0.1, 1.0)),
        short_enabled=draw(st.booleans()),
    )
    return BookCase(
        code=draw(st.sampled_from(list(codes))),
        start=draw(book_starts),
        n_days=draw(st.integers(3, 25)),
        n_tickers=draw(st.integers(4, 12)),
        seed=draw(st.integers(0, 2**32 - 1)),
        tied=draw(st.booleans()),
        cfg=cfg,
    )


DAILY_LONG_SHORT = BookConfig(
    variant="daily",
    rebalance_days=1,
    long_q=0.25,
    short_q=0.25,
    cost_per_turnover=0.001,
    borrow_rate=0.01,
    side_weight=0.5,
)
DAILY_LONG_ONLY = dataclasses.replace(DAILY_LONG_SHORT, variant="long_only", short_enabled=False)
#: Crosses the Paris change, so both of its rates are charged in one book.
PARIS_BOOK = BookCase("XPAR", dt.date(2025, 3, 26), 6, 8, 7, False, DAILY_LONG_SHORT)

BOOK_FIELDS = ("positions", "turnover", "gross_exposure", "net_exposure", "model_version")


def assert_same_trades(taxed: list[dict[str, Any]], plain: list[dict[str, Any]]) -> None:
    assert [s["date"] for s in taxed] == [s["date"] for s in plain]
    for key in BOOK_FIELDS:
        assert [s[key] for s in taxed] == [s[key] for s in plain], key


def assert_taxed_like_p10(
    code: str, taxed: list[dict[str, Any]], plain: list[dict[str, Any]]
) -> None:
    previous_net = 0.0
    equity = 1.0
    for day, reference in zip(taxed, plain, strict=True):
        tax = book_day_tax(code, day["date"], day["turnover"], day["net_exposure"] - previous_net)
        assert abs(day["daily_return"] - (reference["daily_return"] - tax)) <= TOLERANCE, day
        equity *= 1 + day["daily_return"]
        assert day["equity"] == pytest.approx(equity, rel=TOLERANCE), day
        previous_net = day["net_exposure"]


@settings(max_examples=60)
@given(case=book_cases())
@example(case=PARIS_BOOK)
@example(case=dataclasses.replace(PARIS_BOOK, cfg=DAILY_LONG_ONLY))
@example(case=dataclasses.replace(PARIS_BOOK, code="XSWX", tied=True))
def test_p10_a_book_pays_its_markets_tax_on_each_days_trade(case: BookCase) -> None:
    """P10. "Build the same predictions, prices and book configuration for any market `X` and for
    XNYS. The two outputs have identical dates, positions, turnover, gross and net exposure, and
    model version. Each day's `daily_return` for `X` is the XNYS return minus that day's tax, to
    within 1e-12. The day's tax is `on_buy x (turnover + dnet/2) + on_sell x (turnover - dnet/2)`,
    at `X`'s rates on that date. `dnet` is the day's `net_exposure` minus the previous day's, with
    0 before the first day. `equity` compounds those returns from 1.0.\""""
    taxed, plain = case.book(case.code), case.book("XNYS")
    assert plain, "the case built an empty book"
    assert_same_trades(taxed, plain)
    assert_taxed_like_p10(case.code, taxed, plain)


TWENTY = [f"T{i:02d}" for i in range(20)]


def ranked_frames(
    days: Sequence[Any], legs: Sequence[tuple[Sequence[str], Sequence[str]]]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Twenty tickers at a constant price (so every next-day return is 0) whose scores put each
    day's five named shorts at the bottom and five named longs at the top. At a width of 0.25 a
    long/short book then holds exactly those names, at 0.1 each, and a long-only book holds the
    five longs at 0.2."""
    preds, prices = [], []
    for day, (shorts, longs) in zip(days, legs, strict=True):
        middle = [t for t in TWENTY if t not in shorts and t not in longs]
        for score, ticker in enumerate([*shorts, *middle, *longs]):
            preds.append({"ticker": ticker, "date": day, "model_version": "1", "score": score})
            prices.append({"ticker": ticker, "date": day, "close": 100.0})
    return pd.DataFrame(preds), pd.DataFrame(prices)


SHORTS = TWENTY[:5]
LONGS = TWENTY[15:]
WINTER = [dt.date(2026, 12, 1), dt.date(2026, 12, 2), dt.date(2026, 12, 3)]
BORROW = 0.01 * 0.5 / TRADING_DAYS


def _two_trading_days(
    code: str, cfg: BookConfig, second: tuple[Sequence[str], Sequence[str]], days: Sequence[Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    legs = [(SHORTS, LONGS), second, second]
    preds, prices = ranked_frames(days, legs)
    return build_book(preds, prices, cfg, code), build_book(preds, prices, cfg, "XNYS")


def test_p10_e9_a_london_long_short_day_pays_0_002_beside_the_flat_0_0004() -> None:
    """P10, E9. "an XLON daily-book day with turnover 0.4 and net exposure 0 before and after
    (long/short) pays a tax of 0.005 x 0.4 = 0.002, beside the flat 0.001 x 0.4 = 0.0004.\""""
    second = ([*TWENTY[5:7], *SHORTS[:3]], [*TWENTY[13:15], *LONGS[:3]])  # two out of each leg
    taxed, plain = _two_trading_days("XLON", DAILY_LONG_SHORT, second, WINTER)
    day = taxed[1]
    assert day["turnover"] == pytest.approx(0.4, abs=TOLERANCE)  # the example's day
    assert taxed[0]["net_exposure"] == pytest.approx(0.0, abs=TOLERANCE)
    assert day["net_exposure"] == pytest.approx(0.0, abs=TOLERANCE)
    assert abs(plain[1]["daily_return"] - (-0.0004 - BORROW)) <= TOLERANCE
    assert abs(day["daily_return"] - (-0.0004 - BORROW - 0.002)) <= TOLERANCE


def test_p10_e10_a_johannesburg_long_only_first_day_buys_1_0_and_pays_0_0025() -> None:
    """P10, E10. "the first day of an XJSE long-only book, with turnover 0.5 and net exposure 0
    then 1.0, buys 0.5 + 1.0/2 = 1.0 and pays 0.0025.\""""
    preds, prices = ranked_frames(WINTER[:2], [(SHORTS, LONGS)] * 2)
    taxed = build_book(preds, prices, DAILY_LONG_ONLY, "XJSE")
    first = taxed[0]
    assert first["turnover"] == pytest.approx(0.5, abs=TOLERANCE)
    assert first["net_exposure"] == pytest.approx(1.0, abs=TOLERANCE)
    assert abs(first["daily_return"] - (-0.001 * 0.5 - 0.0025)) <= TOLERANCE


def test_p10_e11_a_zurich_long_short_day_with_turnover_0_3_pays_0_00045() -> None:
    """P10, E11. "a Zurich long/short day with turnover 0.3 pays 0.00075 x (0.3 + 0.3) =
    0.00045.\""""
    second = ([TWENTY[5], *SHORTS[:4]], [*TWENTY[13:15], *LONGS[:3]])  # one short, two longs out
    taxed, plain = _two_trading_days("XSWX", DAILY_LONG_SHORT, second, WINTER)
    assert taxed[1]["turnover"] == pytest.approx(0.3, abs=TOLERANCE)
    assert abs(plain[1]["daily_return"] - taxed[1]["daily_return"] - 0.00045) <= TOLERANCE


#: A day's tax this large stands well clear of rounding in its return.
OWED = 1e-9

#: Tied scores put every name in the short leg, so the first day is a pure short sale, which
#: Johannesburg does not tax: the book trades, yet owes nothing (found by Hypothesis).
SHORT_SALE_FIRST_DAY = BookCase(
    "XJSE",
    dt.date(2018, 1, 1),
    3,
    4,
    2,
    True,
    BookConfig(
        variant="daily",
        rebalance_days=2,
        long_q=0.5,
        short_q=0.5,
        cost_per_turnover=0.0,
        borrow_rate=0.0,
        side_weight=1.0,
    ),
)


@settings(max_examples=60)
@given(case=book_cases(codes=TAXED, min_rebalance=2))
@example(
    case=dataclasses.replace(
        PARIS_BOOK, cfg=dataclasses.replace(DAILY_LONG_SHORT, rebalance_days=3)
    )
)
@example(case=SHORT_SALE_FIRST_DAY)
def test_p11_a_day_that_trades_nothing_pays_no_tax(case: BookCase) -> None:
    """P11. "A day on which the book trades nothing (`turnover == 0`, such as a held day in the
    horizon book) pays no tax: its return equals the XNYS book's.\""""
    taxed, plain = case.book(case.code), case.book("XNYS")
    assert_same_trades(taxed, plain)
    held = [(t, p) for t, p in zip(taxed, plain, strict=True) if t["turnover"] == 0]
    assert held, "every case holds its positions for at least one day"
    for day, reference in held:
        assert abs(day["daily_return"] - reference["daily_return"]) <= TOLERANCE, day
    # Not vacuous: on each day that owes tax by P10's formula, the same book does pay it, so two
    # untaxed books compared here would fail. A trading day can owe nothing (a pure short sale
    # where sales are untaxed), so only the days that owe are checked.
    previous_net = 0.0
    for day, reference in zip(taxed, plain, strict=True):
        delta_net = day["net_exposure"] - previous_net
        if book_day_tax(case.code, day["date"], day["turnover"], delta_net) > OWED:
            assert day["daily_return"] < reference["daily_return"], day
        previous_net = day["net_exposure"]


#: The rounding of a stored weight: `positions` keep 6 decimals (P11).
STORED_ROUNDING = 5e-7


def held_day_returns(prices: pd.DataFrame) -> Callable[[Any, str], float | None]:
    """A ticker's close-to-close return from a date to the next date in `prices`, or None when
    the ticker has no close on either date."""
    closes = {(row.ticker, row.date): row.close for row in prices.itertuples()}
    dates = sorted(set(prices["date"]))
    following = dict(itertools.pairwise(dates))

    def ret(on: Any, ticker: str) -> float | None:
        then, later = closes.get((ticker, on)), closes.get((ticker, following.get(on)))
        if then is None or later is None or math.isnan(then) or math.isnan(later):
            return None
        return later / then - 1

    return ret


#: A long-only book whose borrow rate is not zero: a held day still pays no borrow.
LONG_ONLY_HELD = dataclasses.replace(
    PARIS_BOOK,
    code="XJSE",
    cfg=dataclasses.replace(DAILY_LONG_ONLY, rebalance_days=3, borrow_rate=0.05),
)


@settings(max_examples=60)
@given(case=book_cases(min_rebalance=2))
@example(
    case=dataclasses.replace(
        PARIS_BOOK, cfg=dataclasses.replace(DAILY_LONG_SHORT, rebalance_days=3)
    )
)
@example(
    case=dataclasses.replace(
        PARIS_BOOK, code="XNYS", cfg=dataclasses.replace(DAILY_LONG_SHORT, rebalance_days=3)
    )
)
@example(case=LONG_ONLY_HELD)
@example(case=SHORT_SALE_FIRST_DAY)
def test_p11_a_held_day_earns_its_positions_return_less_borrow_in_every_market(
    case: BookCase,
) -> None:
    """P11. "In every market, XNYS included, that day's `daily_return` is the sum over its stored
    `positions` of weight x the ticker's close-to-close return from that date to the next date in
    `prices` (a ticker without a close on either date adds nothing), minus
    `borrow_rate x side_weight / 252` when the book has a short leg. Since `positions` are rounded
    to 6 decimals, the match is to within `5e-7 x sum|return| + 1e-12`, summed over the same
    tickers. This is what `build_book` does today, so no new charge reaches a held day in any
    market.\""""
    _, prices = case.frames()
    ret = held_day_returns(prices)
    book = case.book(case.code)
    held = [day for day in book if day["turnover"] == 0]
    assert held, "every case holds its positions for at least one day"
    borrow = case.cfg.borrow_rate * case.cfg.side_weight / TRADING_DAYS
    for day in held:
        returns = {t: ret(day["date"], t) for t in day["positions"]}
        earned = sum(w * r for t, w in day["positions"].items() if (r := returns[t]) is not None)
        spread = sum(abs(r) for r in returns.values() if r is not None)
        expected = earned - (borrow if case.cfg.short_enabled else 0.0)
        assert abs(day["daily_return"] - expected) <= STORED_ROUNDING * spread + TOLERANCE, day


@settings(max_examples=60)
@given(
    case=book_cases(codes=TAXED),
    extra=st.floats(min_value=0.0001, max_value=0.01),
)
@example(case=PARIS_BOOK, extra=0.001)
def test_p12_taxes_never_change_turnover_so_the_flat_charge_stays(
    case: BookCase, extra: float
) -> None:
    """P12. "Taxes never change `turnover`, so the flat charge stays `cost_per_turnover x
    turnover`.\""""
    taxed, plain = case.book(case.code), case.book("XNYS")
    assert [s["turnover"] for s in taxed] == [s["turnover"] for s in plain]
    # The flat charge in the taxed book is still cost_per_turnover x turnover: raising the cost by
    # `extra` lowers each day's return by exactly extra x turnover, tax or no tax.
    dearer = dataclasses.replace(
        case,
        cfg=dataclasses.replace(case.cfg, cost_per_turnover=case.cfg.cost_per_turnover + extra),
    )
    for day, costlier in zip(taxed, dearer.book(case.code), strict=True):
        flat = extra * day["turnover"]
        assert abs((day["daily_return"] - costlier["daily_return"]) - flat) <= TOLERANCE, day
    # And the tax comes on top of it, not instead of it: what separates the taxed book from the
    # untaxed one on each day is the tax alone.
    assert_taxed_like_p10(case.code, taxed, plain)


# --- The backtest and the gate's scoring: P13 and P14 ---------------------------------------------


@dataclasses.dataclass(frozen=True)
class PanelCase:
    """A holdout panel: every ticker on every date, distinct predictions within each date."""

    code: str
    start: dt.date
    n_days: int
    stride: int  # keep every stride-th business day
    n_tickers: int
    long_q: float
    short_q: float
    seed: int
    freq: str = "M"  # the rebalance period: monthly, or weekly so a period can span a rate change

    def panel(self, as_timestamps: bool = False) -> pd.DataFrame:
        rng = np.random.default_rng(self.seed)
        days = pd.bdate_range(self.start, periods=self.n_days)[:: self.stride]
        rows = []
        for day in days:
            preds = rng.permutation(self.n_tickers).astype(float)
            fwd = rng.normal(0.0, 0.05, size=self.n_tickers)
            for i in range(self.n_tickers):
                rows.append(
                    {
                        "date": day if as_timestamps else day.date(),
                        "ticker": f"T{i:02d}",
                        "pred": preds[i],
                        "fwd_ret": fwd[i],
                    }
                )
        return pd.DataFrame(rows)

    def config(self, exchange: str) -> BacktestConfig:
        return BacktestConfig(
            long_quantile=self.long_q,
            short_quantile=self.short_q,
            rebalance_freq=self.freq,
            exchange=exchange,
        )


@st.composite
def panel_cases(draw: st.DrawFn, min_days: int = 10) -> PanelCase:
    return PanelCase(
        code=draw(markets),
        start=draw(book_starts),
        n_days=draw(st.integers(min_days, 90)),
        stride=draw(st.integers(1, 10)),
        n_tickers=draw(st.integers(10, 20)),
        long_q=draw(st.floats(0.05, 0.45)),
        short_q=draw(st.floats(0.05, 0.45)),
        seed=draw(st.integers(0, 2**32 - 1)),
        freq=draw(st.sampled_from(["M", "W"])),
    )


#: Starts on the last day before the Paris change, so its first two periods are taxed at each rate.
PARIS_PANEL = PanelCase("XPAR", PARIS_EVE, 60, 1, 12, 0.2, 0.2, 11)
#: Its first week runs from Monday 2025-03-31 (0.003) to Friday 2025-04-04 (0.004): one period
#: whose first and last dates fall under different rates.
PARIS_WEEKS = dataclasses.replace(PARIS_PANEL, freq="W")


def first_dates(panel: pd.DataFrame, freq: str) -> dict[pd.Period, dt.date]:
    """The first date of each rebalance period."""
    days = sorted({calendar_day(d) for d in panel["date"]})
    out: dict[pd.Period, dt.date] = {}
    for day in days:
        out.setdefault(pd.Period(day, freq=freq), day)
    return out


@settings(max_examples=60)
@given(case=panel_cases())
@example(case=PARIS_PANEL)
@example(case=dataclasses.replace(PARIS_PANEL, code="XSWX"))
@example(case=PARIS_WEEKS)
def test_p13_a_backtest_period_pays_the_tax_on_its_turnover(case: PanelCase) -> None:
    """P13. "Run the same panel and configuration with `exchange=X` and with `exchange="XNYS"`. The
    two have the same periods, gross returns and turnover. Each period's net return for `X` is the
    XNYS one minus `(on_buy + on_sell) x turnover`, at `X`'s rates on the period's first date, to
    within 1e-12.\""""
    panel = case.panel()
    taxed = run_backtest(panel, case.config(case.code)).period_frame
    plain = run_backtest(panel, case.config("XNYS")).period_frame
    assert len(plain), "the case built no period"
    assert list(taxed.index) == list(plain.index)
    assert taxed["gross"].tolist() == plain["gross"].tolist()
    assert taxed["turnover"].tolist() == plain["turnover"].tolist()
    starts = first_dates(panel, case.freq)
    for end, row in taxed.iterrows():
        on_buy, on_sell = spec_rates(case.code, starts[pd.Timestamp(end).to_period(case.freq)])
        expected = plain.loc[end, "net"] - (on_buy + on_sell) * row["turnover"]
        assert abs(row["net"] - expected) <= TOLERANCE, end


def scoring_stats(result: BacktestResult) -> dict[str, float]:
    stats = result.stats
    return {
        "holdout_sharpe": stats.get("sharpe", NAN),
        "holdout_max_drawdown": stats.get("max_drawdown", NAN),
        "holdout_annual_return": stats.get("annual_return", NAN),
    }


def score_holdout(holdout: pd.DataFrame, width: float, exchange: str) -> dict[str, float]:
    return pipeline.score_holdout(holdout, width, exchange=exchange)


@settings(max_examples=40)
@given(case=panel_cases(min_days=60))
@example(case=PARIS_PANEL)
@example(case=dataclasses.replace(PARIS_PANEL, code="XLON"))
@example(case=dataclasses.replace(PARIS_PANEL, code="XJSE"))
@example(case=dataclasses.replace(PARIS_PANEL, code="XSWX"))
def test_p14_score_holdout_keeps_ic_and_backtests_in_the_market(case: PanelCase) -> None:
    """P14. "`score_holdout(holdout, width, exchange=X)` returns the same `holdout_ic` for every
    market, because taxes never touch IC. Its `holdout_sharpe`, `holdout_max_drawdown` and
    `holdout_annual_return` are those of `run_backtest(holdout, BacktestConfig(long_quantile=width,
    short_quantile=width, exchange=X))`.\""""
    holdout, width = case.panel(), case.long_q
    scored = score_holdout(holdout, width, case.code)
    assert same(scored["holdout_ic"], score_holdout(holdout, width, "XNYS")["holdout_ic"])
    backtest = run_backtest(
        holdout,
        BacktestConfig(long_quantile=width, short_quantile=width, exchange=case.code),
    )
    for key, value in scoring_stats(backtest).items():
        assert same(scored[key], value), key


# --- The type of a date: P18 ----------------------------------------------------------------------


def assert_same_book(by_date: list[dict[str, Any]], by_stamp: list[dict[str, Any]]) -> None:
    assert len(by_date) == len(by_stamp)
    for day, stamped in zip(by_date, by_stamp, strict=True):
        assert type(day["date"]) is dt.date, day["date"]  # keeps its input's type
        assert isinstance(stamped["date"], pd.Timestamp), stamped["date"]
        assert stamped["date"].date() == day["date"]  # the same calendar day
        for key in day.keys() - {"date"}:
            assert day[key] == stamped[key], key
        assert day.keys() == stamped.keys()


@settings(max_examples=40)
@given(case=book_cases(codes=TAXED))
@example(case=PARIS_BOOK)
def test_p18_a_book_is_the_same_whether_dates_are_dates_or_timestamps(case: BookCase) -> None:
    """P18. "`build_book` ... return[s] identical results whether the input frames' `date` columns
    hold `datetime.date` values or pandas `Timestamp`s of the same days: every field compared
    exactly, except a book's `date`, which keeps its input's type and is compared as the same
    calendar day.\""""
    assert_same_book(case.book(case.code), case.book(case.code, as_timestamps=True))


def assert_same_backtest(a: BacktestResult, b: BacktestResult) -> None:
    pd.testing.assert_frame_equal(a.period_frame, b.period_frame, check_exact=True)
    assert a.stats.keys() == b.stats.keys()
    for key in a.stats:
        assert same(a.stats[key], b.stats[key]), key


@settings(max_examples=40)
@given(case=panel_cases())
@example(case=PARIS_PANEL)
def test_p18_a_backtest_is_the_same_whether_dates_are_dates_or_timestamps(
    case: PanelCase,
) -> None:
    """P18. "`run_backtest` ... return[s] identical results whether the input frames' `date` columns
    hold `datetime.date` values or pandas `Timestamp`s of the same days: every field compared
    exactly.\""""
    config = case.config(case.code)
    assert_same_backtest(
        run_backtest(case.panel(), config), run_backtest(case.panel(as_timestamps=True), config)
    )


@settings(max_examples=30)
@given(case=panel_cases(min_days=60))
@example(case=PARIS_PANEL)
def test_p18_scoring_is_the_same_whether_dates_are_dates_or_timestamps(case: PanelCase) -> None:
    """P18. "`score_holdout` return[s] identical results whether the input frames' `date` columns
    hold `datetime.date` values or pandas `Timestamp`s of the same days.\""""
    by_date = score_holdout(case.panel(), case.long_q, case.code)
    by_stamp = score_holdout(case.panel(as_timestamps=True), case.long_q, case.code)
    assert by_date.keys() == by_stamp.keys()
    for key in by_date:
        assert same(by_date[key], by_stamp[key]), key


def as_date(day: dt.date) -> Any:
    return day


def as_stamp(day: dt.date) -> Any:
    return pd.Timestamp(day)


@pytest.mark.parametrize("as_type", [as_date, as_stamp], ids=["date", "Timestamp"])
def test_p18_a_paris_book_pays_0_003_on_2025_03_31_and_0_004_on_2025_04_01(
    as_type: Callable[[dt.date], Any],
) -> None:
    """P18. "Under both types, an XPAR trade dated 2025-03-31 is taxed at 0.003 and one dated
    2025-04-01 at 0.004, in a book.\""""
    days = [as_type(d) for d in (PARIS_EVE, PARIS_CHANGE, dt.date(2025, 4, 2))]
    legs = [(SHORTS, LONGS), (SHORTS, [*TWENTY[13:15], *LONGS[:3]]), (SHORTS, LONGS)]
    preds, prices = ranked_frames(days, legs)
    book = build_book(preds, prices, DAILY_LONG_ONLY, "XPAR")
    first, second = book[0], book[1]
    # The first day buys 1.0 (turnover 0.5, net 0 then 1.0); the second sells two of the five
    # longs and buys two others, 0.4 each way. Prices never move, so the return is the costs.
    assert first["turnover"] == pytest.approx(0.5, abs=TOLERANCE)
    assert second["turnover"] == pytest.approx(0.4, abs=TOLERANCE)
    assert abs(first["daily_return"] - (-0.001 * 0.5 - 0.003 * 1.0)) <= TOLERANCE
    assert abs(second["daily_return"] - (-0.001 * 0.4 - 0.004 * 0.4)) <= TOLERANCE


@pytest.mark.parametrize("as_type", [as_date, as_stamp], ids=["date", "Timestamp"])
def test_p18_a_paris_backtest_pays_0_003_from_2025_03_31_and_0_004_from_2025_04_01(
    as_type: Callable[[dt.date], Any],
) -> None:
    """P18. "Under both types, an XPAR trade dated 2025-03-31 is taxed at 0.003 and one dated
    2025-04-01 at 0.004, ... in a backtest period that starts on each of those dates.\""""
    rows = []
    for day, shift in ((PARIS_EVE, 0), (PARIS_CHANGE, 5)):
        for i in range(10):
            # March holds T08, T09 long and T00, T01 short; April rotates into four other names.
            rows.append(
                {
                    "date": as_type(day),
                    "ticker": f"T{i:02d}",
                    "pred": float((i + shift) % 10),
                    "fwd_ret": 0.01 * (i - 4.5),
                }
            )
    panel = pd.DataFrame(rows)
    config = {"long_quantile": 0.2, "short_quantile": 0.2}
    taxed = run_backtest(panel, BacktestConfig(**config, exchange="XPAR")).period_frame
    plain = run_backtest(panel, BacktestConfig(**config, exchange="XNYS")).period_frame
    assert taxed["turnover"].tolist() == pytest.approx([0.5, 1.0], abs=TOLERANCE)
    assert (plain["net"] - taxed["net"]).tolist() == pytest.approx(
        [0.003 * 0.5, 0.004 * 1.0], abs=TOLERANCE
    )
