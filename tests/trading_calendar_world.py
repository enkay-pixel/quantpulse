"""Made-up markets and reference rules for the trading-calendar spec tests.

Written from docs/specs/trading-calendar.md alone, and imported by
`unit/test_spec_trading_calendar.py` and `integration/test_spec_trading_calendar_db.py`.

`reference_features` and `reference_labels` restate the spec's Terms in the plainest code that
computes them: a market's sessions in a list, one array of closes and volumes per ticker with a
blank where it has no bar, and every window cut out and averaged on its own. The tests compare the
code to these rules, never to an output copied from a run.

Every expected value comes with what the spec's Tolerance allows it to differ by. That is 1e-9,
with two exceptions: `volume_z_21`, whose allowance depends on the spread of its window, and a rank
between two values that differ by rounding alone, where either order is right.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd
from hypothesis import assume
from hypothesis import strategies as st

from quantpulse.data.calendar import EXCHANGES, trading_days

# ---- the spec's names and numbers, written out so that no test reads them from the code
RETURNS = {"ret_1": 1, "ret_5": 5, "ret_21": 21, "mom_63": 63}
SPREADS = {"vol_21": 21, "vol_63": 63}
RATIOS = {"ma_ratio_21": 21, "ma_ratio_63": 63}
VOLUME_Z = "volume_z_21"
UNRANKED = (*RETURNS, *SPREADS, *RATIOS, VOLUME_Z)
RANKED = ("ret_5", "ret_21", "mom_63", "ma_ratio_21")
RANKS = tuple(f"{name}_cs_rank" for name in RANKED)
FEATURES = (*UNRANKED, *RANKS)
MINIMUM = {21: 14, 63: 42}  # two thirds of the window
WARM_UP = 63  # sessions from a ticker's first bar to its first possible row

TOLERANCE = 1e-9
VOLUME_TOLERANCE = 1e-6  # for volume_z_21 where the window's spread is at least SMALL_SPREAD
SMALL_SPREAD = 0.001
WIDEST_CLOSES = 15.0  # over 64 sessions

NAN = float("nan")
Key = tuple[str, dt.date]


# ---- the reference rules
def as_day(value: dt.date) -> dt.date:
    """A `datetime.date`, from one or from a pandas Timestamp."""
    return value.date() if isinstance(value, dt.datetime) else value


def sessions_of(dates: Iterable[dt.date], code: str | None) -> list[dt.date]:
    """The Terms' sessions: the dates with a bar that the exchange's calendar also has, or every
    date with a bar when the frame names no exchange."""
    with_a_bar = sorted({as_day(d) for d in dates})
    if code is None or not with_a_bar:
        return with_a_bar
    on_calendar = set(trading_days(with_a_bar[0], with_a_bar[-1], code))
    return [d for d in with_a_bar if d in on_calendar]


@dataclass(frozen=True)
class Expected:
    """What one feature should be, and how far from it the spec lets the code land."""

    value: float
    allowed: float = TOLERANCE


@dataclass
class _Ticker:
    """One ticker's closes and volumes by session position, NaN where it has no bar."""

    name: str
    close: np.ndarray
    volume: np.ndarray
    first: int

    def ret(self, k: int, n: int) -> float:
        return float(self.close[k] / self.close[k - n] - 1) if k - n >= 0 else NAN


def _window(values: np.ndarray, k: int, w: int, opens: int) -> np.ndarray:
    """The values held by the window of `w` sessions at `k`, or none when it has too few, or when
    it starts before `opens`, the first position at which the ticker could have a value."""
    start = k - w + 1
    if start < opens:
        return np.array([])
    held = values[start : k + 1]
    held = held[~np.isnan(held)]
    return held if len(held) >= MINIMUM[w] else np.array([])


def _tickers(bars: pd.DataFrame, sessions: Sequence[dt.date]) -> list[_Ticker]:
    position = {day: k for k, day in enumerate(sessions)}
    out = []
    for name, group in bars.groupby("ticker"):
        close = np.full(len(sessions), NAN)
        volume = np.full(len(sessions), NAN)
        for day, c, v in zip(group["date"], group["close"], group["volume"], strict=True):
            k = position.get(as_day(day))
            if k is not None:
                close[k], volume[k] = c, v
        held = np.flatnonzero(~np.isnan(close))
        if len(held):
            out.append(_Ticker(str(name), close, volume, int(held[0])))
    return out


def _unranked(t: _Ticker, k: int, daily: np.ndarray, logs: np.ndarray) -> dict[str, Expected]:
    """The nine features of P1 to P4 for one ticker on session `k`, NaN where missing."""
    out = {name: Expected(t.ret(k, n)) for name, n in RETURNS.items()}
    for name, w in SPREADS.items():
        held = _window(daily, k, w, t.first + 1)
        spread = float(np.std(held, ddof=1)) if len(held) else NAN
        assert not 0 < spread < SMALL_SPREAD, f"test data outside the Tolerance: {t.name} {name}"
        out[name] = Expected(spread)
    for name, w in RATIOS.items():
        held = _window(t.close, k, w, t.first)
        out[name] = Expected(float(t.close[k] / np.mean(held) - 1) if len(held) else NAN)
    held = _window(logs, k, 21, t.first)
    if not len(held) or math.isnan(logs[k]):
        out[VOLUME_Z] = Expected(NAN)
    elif np.all(held == held[0]):
        out[VOLUME_Z] = Expected(0.0, SMALL_SPREAD)
    else:
        spread = float(np.std(held, ddof=1))
        z = float((logs[k] - np.mean(held)) / (spread + 1e-9))
        out[VOLUME_Z] = Expected(z, VOLUME_TOLERANCE if spread >= SMALL_SPREAD else math.inf)
    return out


def _ranks(values: Mapping[str, float], twins: Mapping[str, bytes]) -> dict[str, Expected]:
    """Average rank over the count, largest last. Two values that differ by rounding alone may
    come out in either order or tied, unless they are equal whatever the arithmetic: the same
    ratio of the same two closes, or tickers with the same closes throughout (`twins`)."""
    out = {}
    n = len(values)
    for name, mine in values.items():
        below = sum(v < mine for v in values.values())
        equal = sum(v == mine for v in values.values())
        unsure = sum(
            abs(v - mine) <= 2 * TOLERANCE and twins[other] != twins[name]
            for other, v in values.items()
        )
        allowed = unsure / n if unsure else TOLERANCE
        out[name] = Expected((below + (equal + 1) / 2) / n, allowed)
    return out


def _assert_inside_the_tolerance(t: _Ticker) -> None:
    """Keep the made-up closes within the limits that the spec's Tolerance is stated for."""
    for k in range(len(t.close)):
        held = t.close[max(0, k - 63) : k + 1]
        held = held[~np.isnan(held)]
        if len(held):
            ratio = held.max() / held.min()
            assert ratio <= WIDEST_CLOSES, f"test data outside the Tolerance: {t.name} {ratio}"


def _market_features(
    bars: pd.DataFrame, sessions: Sequence[dt.date]
) -> dict[Key, dict[str, Expected]]:
    tickers = _tickers(bars, sessions)
    found: dict[str, list[dict[str, Expected]]] = {}
    for t in tickers:
        _assert_inside_the_tolerance(t)
        daily = np.array([t.ret(k, 1) for k in range(len(sessions))])
        logs = np.log(1.0 + t.volume)
        found[t.name] = [_unranked(t, k, daily, logs) for k in range(len(sessions))]
    twins = {t.name: t.close.tobytes() for t in tickers}
    rows: dict[Key, dict[str, Expected]] = {}
    for k, day in enumerate(sessions):
        for base in RANKED:
            having = {
                name: by_session[k][base].value
                for name, by_session in found.items()
                if not math.isnan(by_session[k][base].value)
            }
            # A return is one division, so two equal ones are equal in any arithmetic.
            same = {n: repr(having[n]).encode() if base in RETURNS else twins[n] for n in having}
            for name, rank in _ranks(having, same).items():
                found[name][k][f"{base}_cs_rank"] = rank
        for name, by_session in found.items():
            row = by_session[k]
            if len(row) == len(FEATURES) and not any(math.isnan(e.value) for e in row.values()):
                rows[(name, day)] = row
    return rows


def _markets(bars: pd.DataFrame) -> list[tuple[str | None, pd.DataFrame]]:
    if "exchange" not in bars.columns:
        return [(None, bars)]
    return [(str(code), group) for code, group in bars.groupby("exchange")]


def reference_features(bars: pd.DataFrame) -> dict[Key, dict[str, Expected]]:
    """P1 to P6: every row `compute_features` should return, with its 13 features."""
    rows: dict[Key, dict[str, Expected]] = {}
    for code, market in _markets(bars):
        rows.update(_market_features(market, sessions_of(market["date"], code)))
    return dict(sorted(rows.items()))


def reference_labels(bars: pd.DataFrame, horizon: int) -> dict[Key, float]:
    """P7: every row `make_forward_returns` should return, with its label."""
    rows: dict[Key, float] = {}
    for code, market in _markets(bars):
        sessions = sessions_of(market["date"], code)
        for t in _tickers(market, sessions):
            for k in range(len(sessions) - horizon):
                label = float(t.close[k + horizon] / t.close[k] - 1)
                if not math.isnan(label):
                    rows[(t.name, sessions[k])] = label
    return dict(sorted(rows.items()))


# ---- comparing
def keys_of(frame: pd.DataFrame) -> list[Key]:
    return [(str(t), as_day(d)) for t, d in zip(frame["ticker"], frame["date"], strict=True)]


def assert_same_keys(got: Iterable[Key], want: Iterable[Key]) -> None:
    """The same rows, whatever their order, with a message that names what differs."""
    mine, theirs = set(got), set(want)
    extra, missing = sorted(mine - theirs), sorted(theirs - mine)
    assert not extra and not missing, (
        f"{len(extra)} rows that should not exist, such as {[(t, str(d)) for t, d in extra[:4]]}; "
        f"{len(missing)} rows left out, such as {[(t, str(d)) for t, d in missing[:4]]}"
    )


def assert_values(
    got: pd.DataFrame,
    want: Mapping[Key, Mapping[str, Expected]],
    columns: Sequence[str],
) -> None:
    """Every expected row is there, with these columns as expected."""
    rows = dict(zip(keys_of(got), got[list(columns)].to_numpy(dtype="float64"), strict=True))
    for (ticker, day), expected in want.items():
        assert (ticker, day) in rows, f"no row for {ticker} on {day}"
        for name, value in zip(columns, rows[(ticker, day)], strict=True):
            e = expected[name]
            assert math.isfinite(value) and abs(value - e.value) <= e.allowed, (
                f"{name} of {ticker} on {day} is {value!r}, expected {e.value!r} "
                f"within {e.allowed:g}"
            )


def assert_same_features(
    got: pd.DataFrame,
    other: pd.DataFrame,
    want: Mapping[Key, Mapping[str, Expected]],
    columns: Sequence[str] = FEATURES,
) -> None:
    """Two results of the code hold the same rows, each within the spec's tolerance of the rule
    and so within twice that of the other. `want` says how much each value may differ."""
    assert_same_keys(keys_of(got), keys_of(other))
    theirs = dict(zip(keys_of(other), other[list(columns)].to_numpy(dtype="float64"), strict=True))
    either = {
        key: {c: Expected(v, 2 * want[key][c].allowed) for c, v in zip(columns, row, strict=True)}
        for key, row in theirs.items()
        if key in want
    }
    assert len(either) == len(theirs), "a row the spec leaves out"
    assert_values(got, either, columns)


def assert_labels(got: pd.DataFrame, want: Mapping[Key, float]) -> None:
    """Exactly these labels."""
    assert_same_keys(keys_of(got), want)
    for key, value in zip(keys_of(got), got["fwd_ret"], strict=True):
        assert abs(value - want[key]) <= TOLERANCE, (
            f"the label of {key[0]} on {key[1]} is {value!r}, expected {want[key]!r}"
        )


# ---- made-up markets
CLOSES = ("walk", "flat", "step", "spike", "spike_then_flat")
VOLUMES = ("random", "constant", "zeros", "constant_after_zero", "nearly_constant_after_zero")


@dataclass(frozen=True)
class Stock:
    """One made-up listing. Positions count the days of the market's calendar from 0."""

    name: str
    close: str = "walk"
    volume: str = "random"
    first: int = 0
    last: int | None = None  # its last bar; None for the end of the frame
    missing: frozenset[int] = frozenset()
    seed: int = 0

    def closes(self, n: int) -> np.ndarray:
        """Closes on `n` days, inside the two limits of the spec's Tolerance."""
        rng = np.random.default_rng(self.seed)
        event = n // 4  # early, so that it has left every window before the frame ends
        if self.close == "walk":
            return 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.015, n)))
        if self.close == "spike":  # one day at 13 times the price, then quiet days
            closes = 80.0 * (1 + rng.normal(0.0, 0.003, n))
        else:
            closes = np.full(n, 37.3053 + self.seed % 7)
        if self.close in ("spike", "spike_then_flat"):
            closes[event] *= 13.0
        elif self.close == "step":
            closes[event:] *= 1.05
        return closes

    def volumes(self, n: int) -> np.ndarray:
        rng = np.random.default_rng(self.seed + 1)
        if self.volume == "random":
            return rng.integers(100_000, 10_000_000, n)
        if self.volume == "zeros":
            return np.zeros(n, dtype="int64")
        volumes = np.full(n, 2_000_000)
        if self.volume == "nearly_constant_after_zero":
            volumes += np.arange(n) % 3
        if self.volume != "constant":
            volumes[n // 4] = 0
        return volumes


@dataclass(frozen=True)
class ClosedBar:
    """Bars the vendor stored on a day the exchange was closed: for one stock, or for all."""

    day: dt.date
    stock: str | None = None
    change: float = 1.0  # against the close before it
    volume: int = 0


@dataclass(frozen=True)
class Market:
    """One made-up market. `days` calendar days from `start`, less the `absent` ones, on which
    no stock has a bar, plus any `closed` bars."""

    code: str | None
    stocks: tuple[Stock, ...]
    days: int = 130
    start: dt.date = dt.date(2024, 1, 2)
    absent: frozenset[int] = frozenset()
    closed: tuple[ClosedBar, ...] = field(default=())

    def calendar(self) -> list[dt.date]:
        """The exchange's trading days; New York's when the frame names no exchange."""
        end = self.start + dt.timedelta(days=2 * self.days + 40)
        days = trading_days(self.start, end, self.code or "XNYS")[: self.days]
        assert len(days) == self.days
        return days

    def bars(self) -> pd.DataFrame:
        """The market's bars as `load_price_bars` returns them: by ticker, then date."""
        calendar = self.calendar()
        rows: list[tuple[str, dt.date, float, int]] = []
        for stock in self.stocks:
            closes, volumes = stock.closes(self.days), stock.volumes(self.days)
            last = self.days - 1 if stock.last is None else stock.last
            for k in range(stock.first, last + 1):
                if k not in stock.missing and k not in self.absent:
                    rows.append((stock.name, calendar[k], float(closes[k]), int(volumes[k])))
            for bar in self.closed:
                if bar.stock in (None, stock.name):
                    assert bar.day not in calendar, f"{bar.day} is a trading day"
                    before = max(0, sum(day < bar.day for day in calendar) - 1)
                    rows.append(
                        (stock.name, bar.day, float(closes[before] * bar.change), bar.volume)
                    )
        frame = pd.DataFrame(sorted(rows), columns=["ticker", "date", "close", "volume"])
        if self.code is not None:
            frame["exchange"] = self.code
        return frame


def closed_days(market: Market) -> list[dt.date]:
    """The days between the market's first and last that its exchange was closed: weekends,
    holidays and any of `Exchange.closures`."""
    calendar = market.calendar()
    span = (calendar[-1] - calendar[0]).days
    every_day = (calendar[0] + dt.timedelta(days=i) for i in range(span))
    return sorted(set(every_day) - set(calendar))


# ---- drawn markets
EVERY_MARKET = (None, *EXCHANGES)


def _stock(name: str, days: int, gaps: bool) -> st.SearchStrategy[Stock]:
    position = st.integers(0, days - 1)
    none: st.SearchStrategy[frozenset[int]] = st.just(frozenset())
    singles = st.frozensets(position, max_size=6)
    run = st.builds(lambda a, n: frozenset(range(a, min(a + n, days))), position, st.integers(1, 9))
    return st.builds(
        Stock,
        name=st.just(name),
        close=st.sampled_from(CLOSES),
        volume=st.sampled_from(VOLUMES),
        first=st.one_of(st.just(0), position),
        last=st.one_of(st.none(), position),
        missing=st.one_of(none, singles, st.builds(frozenset.union, singles, run))
        if gaps
        else none,
        seed=st.integers(0, 10_000),
    )


@st.composite
def markets(
    draw: st.DrawFn,
    codes: tuple[str | None, ...] = EVERY_MARKET,
    days: tuple[int, int] = (70, 125),
    gaps: bool = True,
    closed: bool = True,
    at_least: int = 1,
    tag: str = "",
) -> Market:
    """Any market the spec allows: 1 to 4 stocks listed at any time, some with the same closes as
    another, days missing for one stock or for all, and bars on days the exchange was closed."""
    n = draw(st.integers(*days))
    count = draw(st.integers(at_least, 4))
    stocks = [draw(_stock(f"{tag}S{i}", n, gaps)) for i in range(count)]
    stocks[0] = replace(stocks[0], first=0, last=None)
    if count > 1 and draw(st.booleans()):
        stocks[1] = replace(stocks[0], name=f"{tag}S1", volume="constant")
    market = Market(
        code=draw(st.sampled_from(codes)),
        stocks=tuple(stocks),
        days=n,
        start=draw(st.dates(dt.date(2018, 1, 2), dt.date(2026, 1, 30))),
        absent=draw(st.frozensets(st.integers(0, n - 1), max_size=3)) if gaps else frozenset(),
    )
    candidates = closed_days(market) if closed else []
    if candidates:
        bar = st.builds(
            ClosedBar,
            day=st.sampled_from(candidates),
            stock=st.one_of(st.none(), st.sampled_from([s.name for s in stocks])),
            change=st.sampled_from([1.0, 1.04, 0.95]),
            volume=st.sampled_from([0, 2_000_000]),
        )
        bars = draw(st.lists(bar, max_size=4, unique_by=lambda b: b.day))
        market = replace(market, closed=tuple(bars))
    assume(len(market.bars()) > 0)
    return market
