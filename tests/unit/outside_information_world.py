"""Synthetic markets, reference rules and a fit recorder for the outside-information spec tests.

Written from docs/specs/outside-information.md alone, and imported by the four
`test_spec_outside_information*.py` modules. Nothing here reads a database or the network (P20):
prices, page views and factor bars are made up, and every fit goes to `FitRecorder`, the stand-in
that the spec's "Seams for the tests" describe.

The references (`reference_attention`, `reference_exposures`, `reference_ranks`,
`reference_pooled`, `reference_label`, `expected_cells`, `expected_summary`) restate the spec's
rules in the plainest code that computes them, so a test compares the study to the rule rather
than to an output copied from a run.

The stand-in model predicts `sign x label + scale x noise`, where the noise is a fixed function of
the row, the seed and the kind of model. It tells the kinds apart from what it was trained on:

- the base columns alone give "base";
- with the attention column: "group" when it holds each stock's true attention rank, "placebo"
  otherwise. The true ranks are known because each stock's page views grow at its own fixed rate,
  so its attention ranks the same on every date;
- with the exposure columns: "exp_group" when they hold the values `outside_features` gives at
  those rows, "exp_placebo" otherwise, and "base" when every value is missing, since a model cannot
  learn from a column that is never present (the spec's own example of a zero contrast).

A plan sets the sign and scale per market, kind and phase (holdout or forward), which makes every
IC something the reference computes on its own, without running the study.
"""

from __future__ import annotations

import bisect
import contextlib
import datetime as dt
import importlib
import math
import statistics
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any
from unittest import mock

import numpy as np
import pandas as pd

from quantpulse.data.calendar import EXCHANGES, trading_days
from quantpulse.features.engineering import (
    build_training_frame,
    compute_features,
    make_forward_returns,
)
from quantpulse.ml.metrics import information_coefficient, lag1_autocorrelation, newey_west_se
from quantpulse.ml.training import HOLDOUT_FRACTION, TrainConfig, split_by_date
from quantpulse.ml.tuning_budget import rolling_origins

STUDY = "quantpulse.ml.outside_information"
FEATURES = "quantpulse.features.outside"


def study() -> ModuleType:
    """The study module, imported inside each test so each one fails on its own until it exists."""
    return importlib.import_module(STUDY)


def features() -> ModuleType:
    return importlib.import_module(FEATURES)


# ---- the spec's names and numbers, written out so that no test reads them from the code
AS_OF = dt.date(2026, 12, 11)
AS_OF_TEXT = "2026-12-11"
ARMS = ("base", "attention", "attention_placebo", "exposures", "exposures_placebo")
ATTENTION_COLUMNS = ("attention_cs_rank",)
EXPOSURE_COLUMNS = (
    "beta_usd_cs_rank",
    "beta_oil_cs_rank",
    "beta_gold_cs_rank",
    "beta_rates_cs_rank",
)
GROUP_COLUMNS = {"attention": ATTENTION_COLUMNS, "exposures": EXPOSURE_COLUMNS}
USD_TICKERS = {
    "XNYS": "DX-Y.NYB",
    "XJSE": "ZAR=X",
    "XLON": "GBP=X",
    "XETR": "EUR=X",
    "XPAR": "EUR=X",
    "XAMS": "EUR=X",
    "XSWX": "CHF=X",
}
FACTOR_TICKERS = {"oil": "BNO", "gold": "GLD", "rates": "^TNX"}
LEVEL_FACTORS = frozenset({"^TNX"})
ALL_FACTOR_TICKERS = tuple(sorted({*USD_TICKERS.values(), *FACTOR_TICKERS.values()}))
SEEDS = (42, 7)
STEP = 21
MAX_LAG = 3
HELP, HURT, UNRESOLVED = "shown to help", "shown to hurt", "not resolved"
GROUPS = {
    "attention": ("attention", "attention_placebo"),
    "exposures": ("exposures", "exposures_placebo"),
}
MEASURES = ("forward_ic", "holdout_ic")
CONTRAST_FIELDS = (
    "scope",
    "group",
    "role",
    "against",
    "measure",
    "mean",
    "std_error",
    "t",
    "n_origins",
    "n_favour",
    "first_half",
    "second_half",
    "autocorr",
    "smallest_resolvable",
    "label",
    "exploratory",
    "n_months",
    "se_months",
    "se_independent",
    "cross_corr",
)
NAN = float("nan")


def factors_for(code: str) -> dict[str, str]:
    return {"usd": USD_TICKERS[code], **FACTOR_TICKERS}


# ---- reference rules for the inputs
def reference_attention(page_views: pd.DataFrame, ticker: str, t: dt.date) -> float:
    """The spec's attention value for one ticker and date ("The inputs", Attention)."""
    mine = page_views[page_views["ticker"] == ticker]
    known = mine[mine["date"] <= t - dt.timedelta(days=1)]
    if known.empty:
        return NAN
    article = known.sort_values("date")["article"].iloc[-1]
    same = mine[mine["article"] == article]
    window = same[
        (same["date"] >= t - dt.timedelta(days=7)) & (same["date"] <= t - dt.timedelta(days=1))
    ]
    baseline = same[
        (same["date"] >= t - dt.timedelta(days=97)) & (same["date"] <= t - dt.timedelta(days=8))
    ]
    if window["date"].nunique() < 5 or baseline["date"].nunique() < 60:
        return NAN
    mean = sum(float(v) for v in window["views"]) / len(window)
    median = statistics.median(float(v) for v in baseline["views"])
    return math.log((mean + 1) / (median + 1))


def last_close(dates: Sequence[dt.date], closes: Sequence[float], day: dt.date) -> float:
    """F(d): the last close dated on or before `day`, NaN when there is none."""
    i = bisect.bisect_right(dates, day)
    return float(closes[i - 1]) if i else NAN


def ols_slope(y: np.ndarray, m: np.ndarray, f: np.ndarray) -> float:
    """The slope on `f` in a least-squares fit of y on a constant, m and f; NaN when collinear."""
    if m.max() == m.min() or f.max() == f.min():
        return NAN
    if abs(float(np.corrcoef(m, f)[0, 1])) >= 0.999:
        return NAN
    design = np.column_stack([np.ones(len(y)), m, f])
    coef, *_ = np.linalg.lstsq(design, y, rcond=None)
    return float(coef[2])


def reference_exposures(
    bars: pd.DataFrame,
    benchmark: str,
    factor_bars: pd.DataFrame,
    factors: Mapping[str, str],
    window: int = 250,
    minimum: int = 200,
) -> pd.DataFrame:
    """The spec's exposures ("The inputs", Exposures): ticker, date, beta_<factor> per row."""
    bench_rows = bars[bars["ticker"] == benchmark]
    bench = dict(zip(bench_rows["date"], bench_rows["close"].astype(float), strict=True))
    series = {}
    for ticker in set(factors.values()):
        rows = factor_bars[factor_bars["ticker"] == ticker].sort_values("date")
        series[ticker] = (list(rows["date"]), [float(c) for c in rows["close"]])
    out = []
    for ticker, rows in bars.sort_values("date").groupby("ticker", sort=True):
        dates, closes = list(rows["date"]), [float(c) for c in rows["close"]]
        n = len(dates)
        y = np.full(n, NAN)
        m = np.full(n, NAN)
        moves = {name: np.full(n, NAN) for name in factors}
        for s in range(5, n):
            d, d0 = dates[s], dates[s - 5]
            y[s] = math.log(closes[s] / closes[s - 5])
            if d in bench and d0 in bench:
                m[s] = math.log(bench[d] / bench[d0])
            for name, factor in factors.items():
                f_dates, f_closes = series[factor]
                now, then = last_close(f_dates, f_closes, d), last_close(f_dates, f_closes, d0)
                moves[name][s] = now - then if factor in LEVEL_FACTORS else math.log(now / then)
        for j in range(n):
            row: dict[str, Any] = {"ticker": ticker, "date": dates[j]}
            lo = max(0, j - window)
            for name in factors:
                yy, mm, ff = y[lo:j], m[lo:j], moves[name][lo:j]
                ok = ~(np.isnan(yy) | np.isnan(mm) | np.isnan(ff))
                if ok.sum() < minimum:
                    row[f"beta_{name}"] = NAN
                else:
                    row[f"beta_{name}"] = ols_slope(yy[ok], mm[ok], ff[ok])
            out.append(row)
    return pd.DataFrame(out, columns=["ticker", "date", *[f"beta_{k}" for k in factors]])


def reference_ranks(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    """Each value's percentile rank among its date's rows: average rank over the count present."""
    out = frame.copy()
    for col in columns:
        ranked = [NAN] * len(frame)
        for _, idx in frame.groupby("date").indices.items():
            values = [float(frame[col].iloc[i]) for i in idx]
            present = [v for v in values if not math.isnan(v)]
            for i, v in zip(idx, values, strict=True):
                if math.isnan(v):
                    continue
                below = sum(1 for p in present if p < v)
                ties = sum(1 for p in present if p == v)
                ranked[i] = (below + (ties + 1) / 2) / len(present)
        out[col] = ranked
    return out


# ---- synthetic markets
def business_days(n_before: int, n_after: int = 0, end: dt.date = AS_OF) -> list[dt.date]:
    """`n_before` weekdays ending on `end`, then `n_after` weekdays after it."""
    before = [d.date() for d in pd.bdate_range(end=end, periods=n_before)]
    after = [d.date() for d in pd.bdate_range(start=end + dt.timedelta(days=1), periods=n_after)]
    return before + after


def market_days(code: str, n_before: int, n_after: int = 0, end: dt.date = AS_OF) -> list[dt.date]:
    """`n_before` of a market's trading days ending on `end`, then `n_after` after it.

    Features and labels count trading days (docs/specs/trading-calendar.md), so a bar on a
    weekday the market was closed would give no row.
    """
    before = trading_days(end - dt.timedelta(days=2 * n_before + 30), end, code)
    after = trading_days(
        end + dt.timedelta(days=1), end + dt.timedelta(days=2 * n_after + 30), code
    )
    days = before[len(before) - n_before :] + after[:n_after]
    assert len(days) == n_before + n_after and days[n_before - 1] == end
    return days


@dataclass(frozen=True)
class World:
    bars: pd.DataFrame  # as load_price_bars returns them, every market, past as_of too
    page_views: pd.DataFrame  # as the page_views table: ticker, date, article, views
    factor_bars: pd.DataFrame  # in fetch_daily_bars' long shape
    tickers: Mapping[str, tuple[str, ...]]  # market -> its tickers, benchmark first
    true_rank: Mapping[str, float]  # stock -> its attention rank, the same on every date

    def market_of(self, ticker: str) -> str:
        return next(code for code, names in self.tickers.items() if ticker in names)

    def cut(self) -> World:
        """Every frame cut at as_of."""
        return World(
            self.bars[self.bars["date"] <= AS_OF].reset_index(drop=True),
            self.page_views[self.page_views["date"] <= AS_OF].reset_index(drop=True),
            self.factor_bars[self.factor_bars["date"] <= AS_OF].reset_index(drop=True),
            self.tickers,
            self.true_rank,
        )


def bar_frame(
    ticker: str, days: Sequence[dt.date], close: np.ndarray, **extra: Any
) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ticker,
            "date": list(days),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000,
            **extra,
        }
    )


def factor_frame(tickers: Sequence[str], days: Sequence[dt.date], seed: int) -> pd.DataFrame:
    """Daily factor bars in fetch_daily_bars' shape: currencies and funds as prices, ^TNX a
    yield."""
    rng = np.random.default_rng(seed)
    frames = []
    for ticker in tickers:
        if ticker in LEVEL_FACTORS:
            close = 4.0 + np.cumsum(rng.normal(0.0, 0.03, len(days)))
        else:
            sd = {"BNO": 0.02, "GLD": 0.01}.get(ticker, 0.005)
            close = 50.0 * np.exp(np.cumsum(rng.normal(0.0, sd, len(days))))
        frames.append(bar_frame(ticker, days, close, source="synthetic"))
    return pd.concat(frames, ignore_index=True)


def make_world(
    sessions: Mapping[str, int], n_stocks: int = 6, after: int = 10, seed: int = 0
) -> World:
    """Markets with `sessions[code]` sessions up to as_of and `after` more past it.

    Sessions are the market's own trading days, and every ticker trades on each of them. Stock `i`
    of a market has page views growing by `0.001 + 0.0015 i` a day, so its attention value, and so
    its rank, rises with `i` on every date. Benchmarks have no article, so no attention value.
    """
    rng = np.random.default_rng(seed)
    bar_frames, view_frames = [], []
    tickers: dict[str, tuple[str, ...]] = {}
    true_rank: dict[str, float] = {}
    first_day = AS_OF
    for code, n in sessions.items():
        days = market_days(code, n, after)
        first_day = min(first_day, days[0])
        stocks = tuple(f"{code}{i}" for i in range(n_stocks))
        tickers[code] = (EXCHANGES[code].benchmark, *stocks)
        for name in tickers[code]:
            close = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, len(days))))
            frame = bar_frame(name, days, close, exchange=code)
            frame["volume"] = rng.integers(100_000, 1_000_000, len(days))
            bar_frames.append(frame)
        for i, name in enumerate(stocks):
            true_rank[name] = (i + 1) / n_stocks
    view_start = first_day - dt.timedelta(days=130)
    view_days = [
        view_start + dt.timedelta(days=k)
        for k in range((AS_OF + dt.timedelta(days=14) - view_start).days + 1)
    ]
    for code in sessions:
        for i, name in enumerate(tickers[code][1:]):
            rate = 0.001 + 0.0015 * i
            views = np.round(1000.0 * np.exp(rate * np.arange(len(view_days)))).astype("int64")
            view_frames.append(
                pd.DataFrame(
                    {
                        "ticker": name,
                        "date": view_days,
                        "article": f"Article {name}",
                        "views": views,
                    }
                )
            )
    factor_days = [
        d.date()
        for d in pd.bdate_range(first_day - dt.timedelta(days=40), AS_OF + dt.timedelta(days=14))
    ]
    return World(
        bars=pd.concat(bar_frames, ignore_index=True),
        page_views=pd.concat(view_frames, ignore_index=True),
        factor_bars=factor_frame(ALL_FACTOR_TICKERS, factor_days, seed + 1),
        tickers=tickers,
        true_rank=true_rank,
    )


def market_bars(world: World, code: str, before: dt.date | None = None) -> pd.DataFrame:
    """A market's bars cut at as_of, and before `before` when given."""
    bars = world.bars[(world.bars["exchange"] == code) & (world.bars["date"] <= AS_OF)]
    if before is not None:
        bars = bars[bars["date"] < before]
    return bars.reset_index(drop=True)


def reference_outside_features(world: World, code: str) -> pd.DataFrame:
    """The spec's outside features for one market, from the world cut at as_of."""
    cut = world.cut()
    bars = market_bars(cut, code)
    keys = bars[["ticker", "date"]].copy()
    keys["attention"] = [
        reference_attention(cut.page_views, t, d)
        for t, d in zip(keys["ticker"], keys["date"], strict=True)
    ]
    betas = reference_exposures(bars, EXCHANGES[code].benchmark, cut.factor_bars, factors_for(code))
    frame = keys.merge(betas, on=["ticker", "date"], how="left")
    raw = ["attention", "beta_usd", "beta_oil", "beta_gold", "beta_rates"]
    ranked = reference_ranks(frame, raw)
    return ranked.rename(columns={c: f"{c}_cs_rank" for c in raw})[
        ["ticker", "date", *ATTENTION_COLUMNS, *EXPOSURE_COLUMNS]
    ]


def developer_outside_features(world: World, code: str) -> pd.DataFrame:
    """The study's own outside features for one market, from the world cut at as_of."""
    cut = world.cut()
    return features().outside_features(
        market_bars(cut, code), cut.page_views, cut.factor_bars, code
    )


# ---- reference frames and origins, from the spec's Terms and Design
def labelled_frame(bars: pd.DataFrame) -> pd.DataFrame:
    """Rows and labels as production builds them from these bars."""
    return build_training_frame(compute_features(bars), make_forward_returns(bars, 21))


@dataclass(frozen=True)
class Origin:
    market: str
    date: dt.date
    window: tuple[dt.date, ...]
    panel: pd.DataFrame = field(compare=False, repr=False)


def expected_origins(world: World, code: str) -> list[Origin]:
    """P11: rolling_origins over the labelled dates cut at as_of, every origin, full windows."""
    dates = sorted(labelled_frame(market_bars(world, code))["date"].unique())
    try:
        indices = rolling_origins(len(dates), TrainConfig(), STEP, len(dates))
    except ValueError:
        return []
    return [
        Origin(
            code,
            dates[i],
            tuple(dates[i : i + STEP]),
            labelled_frame(market_bars(world, code, before=dates[i])),
        )
        for i in indices
        if len(dates[i : i + STEP]) == STEP
    ]


# ---- the stand-in model and the fit recorder
@dataclass(frozen=True)
class RowInfo:
    market: str
    ticker: str
    date: dt.date
    label: float


Rule = tuple[str, float, float]  # noise kind, scale, sign of the label
Plan = Callable[[str, str, str], Rule]  # (market, kind, phase) -> rule
Truth = Callable[[World, str], pd.DataFrame]  # the outside features a group arm should carry

PLAIN: dict[str, Rule] = {
    "base": ("base", 2.0, 1.0),
    "group": ("group", 1.0, 1.0),
    "placebo": ("placebo", 3.0, 1.0),
    "exp_group": ("exp_group", 1.5, 1.0),
    "exp_placebo": ("exp_placebo", 2.5, 1.0),
}
PLACEBO_KIND = {"attention": "placebo", "exposures": "exp_placebo"}


def default_rule(market: str, kind: str, phase: str) -> Rule:
    """Each group scores better than base and its placebo worse, so no control helps."""
    return PLAIN[kind]


def failed_control(group: str) -> Plan:
    """E6: the group's placebo predicts the label exactly, so its control is shown to help."""

    def rule(market: str, kind: str, phase: str) -> Rule:
        return (kind, 0.0, 1.0) if kind == PLACEBO_KIND[group] else PLAIN[kind]

    return rule


def holdout_only_rule(market: str, kind: str, phase: str) -> Rule:
    """The attention placebo is perfect on the holdout and scores exactly as base forward."""
    if kind == "placebo":
        return ("placebo", 0.0, 1.0) if phase == "holdout" else PLAIN["base"]
    return PLAIN[kind]


def split_markets(first: str) -> Plan:
    """Forward, the attention placebo is perfect in `first` and exactly wrong elsewhere."""

    def rule(market: str, kind: str, phase: str) -> Rule:
        if kind == "placebo" and phase == "forward":
            return ("placebo", 0.0, 1.0 if market == first else -1.0)
        return PLAIN[kind]

    return rule


def noise(ticker: str, date: dt.date, seed: int, noise_kind: str) -> float:
    """A fixed pseudo-random number in [-0.5, 0.5) for a row, seed and kind."""
    return zlib.crc32(f"{ticker}|{date.isoformat()}|{seed}|{noise_kind}".encode()) / 2**32 - 0.5


def predictions(infos: Sequence[RowInfo], seed: int, rule: Rule) -> np.ndarray:
    noise_kind, scale, sign = rule
    return np.array(
        [sign * i.label + 0.1 * scale * noise(i.ticker, i.date, seed, noise_kind) for i in infos]
    )


def row_key(ret_1: Any, ret_5: Any, ret_21: Any) -> tuple[float, float, float]:
    return (float(ret_1), float(ret_5), float(ret_21))


def as_dates(values: Any) -> list[dt.date]:
    return list(pd.to_datetime(pd.Series(list(values))).dt.date)


@dataclass
class Fit:
    number: int
    market: str
    seed: int
    cfg: Any
    params: dict[str, Any]
    feature_cols: list[str]
    frame: pd.DataFrame
    kind: str = "base"
    scored: list[tuple[str, pd.DataFrame]] = field(default_factory=list)  # phase, rows

    def rows(self, phase: str) -> pd.DataFrame:
        frames = [rows for p, rows in self.scored if p == phase]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def arm(self) -> str:
        """Which arm the columns make this fit, by the spec's Terms."""
        added = [c for c in self.feature_cols if c in ATTENTION_COLUMNS + EXPOSURE_COLUMNS]
        if not added:
            return "base"
        group = "attention" if added[0] in ATTENTION_COLUMNS else "exposures"
        return group if self.kind in ("group", "exp_group") else f"{group}_placebo"


class StandInModel:
    """What the recorder returns in place of a booster.

    A call's phase comes from its rows: all in the holdout `train_final_model` set aside is
    "holdout", all among the other training rows is "train", none of the training rows is
    "forward". So the holdout scores the same whether the study uses the returned holdout's
    `pred` or predicts it again.
    """

    def __init__(self, recorder: FitRecorder, fit: Fit, holdout: pd.DataFrame) -> None:
        self.recorder, self.fit = recorder, fit
        self.training = set(zip(fit.frame["ticker"], as_dates(fit.frame["date"]), strict=True))
        self.holdout = set(zip(holdout["ticker"], as_dates(holdout["date"]), strict=True))

    def phase(self, infos: Sequence[RowInfo]) -> str:
        keys = {(i.ticker, i.date) for i in infos}
        if keys and keys <= self.holdout:
            return "holdout"
        if keys and keys <= self.training:
            return "train"
        assert not keys & self.training, (
            "one predict call mixed training rows with others; each phase is its own call"
        )
        return "forward"

    def predict(self, x: pd.DataFrame, *args: Any, **kwargs: Any) -> np.ndarray:
        infos = [
            self.recorder.info(k) for k in zip(x["ret_1"], x["ret_5"], x["ret_21"], strict=True)
        ]
        phase = self.phase(infos)
        rule = self.recorder.plan(self.fit.market, self.fit.kind, phase)
        preds = predictions(infos, self.fit.seed, rule)
        rows = pd.DataFrame(
            {
                "ticker": [i.ticker for i in infos],
                "date": [i.date for i in infos],
                "label": [i.label for i in infos],
                "pred": preds,
            }
        )
        self.fit.scored.append((phase, rows))
        return preds


class FitRecorder:
    """Replaces the study's `train_final_model` (the spec's "Fits" seam)."""

    def __init__(
        self,
        world: World,
        plan: Plan = default_rule,
        fail: Callable[[Fit, list[Fit]], BaseException | None] | None = None,
        truth: Truth = developer_outside_features,
    ) -> None:
        self.world, self.plan, self.fail, self.truth_of = world, plan, fail, truth
        self.fits: list[Fit] = []
        self.events: list[tuple[str, str]] = []
        self._truth: dict[str, pd.DataFrame] = {}
        self._rows: dict[tuple[float, float, float], RowInfo] = {}
        for code in world.tickers:
            frame = labelled_frame(market_bars(world, code))
            for row in frame.itertuples(index=False):
                key = row_key(row.ret_1, row.ret_5, row.ret_21)
                self._rows[key] = RowInfo(code, row.ticker, row.date, float(row.fwd_ret))

    def info(self, key: tuple[Any, Any, Any]) -> RowInfo:
        try:
            return self._rows[row_key(*key)]
        except KeyError:
            raise AssertionError(
                f"a scored row's ret_1, ret_5 and ret_21 {key} match no row production builds "
                "from the bars cut at as_of"
            ) from None

    def truth(self, code: str) -> pd.DataFrame:
        if code not in self._truth:
            frame = self.truth_of(self.world, code)
            frame = frame.assign(date=as_dates(frame["date"]))
            self._truth[code] = frame.set_index(["ticker", "date"])
        return self._truth[code]

    def kind(self, market: str, frame: pd.DataFrame, feature_cols: Sequence[str]) -> str:
        attention = [c for c in feature_cols if c in ATTENTION_COLUMNS]
        exposures = [c for c in feature_cols if c in EXPOSURE_COLUMNS]
        tickers = list(frame["ticker"])
        if attention:
            truth = np.array([self.world.true_rank.get(t, NAN) for t in tickers], dtype=float)
            return "group" if same_floats(frame[attention[0]], truth) else "placebo"
        if exposures:
            values = frame[exposures].to_numpy(dtype=float)
            if np.isnan(values).all():
                return "base"
            keys = pd.MultiIndex.from_arrays([tickers, as_dates(frame["date"])])
            truth = self.truth(market).reindex(keys)[exposures].to_numpy(dtype=float)
            return "exp_group" if same_floats(values, truth) else "exp_placebo"
        return "base"

    def __call__(
        self,
        frame: pd.DataFrame,
        feature_cols: Sequence[str],
        params: dict[str, Any],
        cfg: Any,
        holdout_fraction: float = HOLDOUT_FRACTION,
    ) -> tuple[StandInModel, pd.DataFrame]:
        markets = {self.world.market_of(t) for t in frame["ticker"].unique()}
        assert len(markets) == 1, f"one fit trained on several markets: {sorted(markets)}"
        market = markets.pop()
        fit = Fit(
            number=len(self.fits),
            market=market,
            seed=cfg.seed,
            cfg=cfg,
            params=dict(params),
            feature_cols=list(feature_cols),
            frame=frame.copy(),
            kind=self.kind(market, frame, feature_cols),
        )
        if self.fail is not None:
            error = self.fail(fit, self.fits)
            if error is not None:
                raise error
        self.fits.append(fit)
        self.events.append(("fit", market))
        _, holdout = split_by_date(frame, holdout_fraction, cfg.embargo_days)
        holdout = holdout.copy()
        model = StandInModel(self, fit, holdout)
        holdout["pred"] = model.predict(holdout[list(feature_cols)])
        return model, holdout


def same_floats(a: Any, b: Any) -> bool:
    x, y = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    return bool(
        x.shape == y.shape
        and (np.isclose(x, y, rtol=0.0, atol=1e-12) | (np.isnan(x) & np.isnan(y))).all()
    )


# ---- seams
def block_network(monkeypatch: Any) -> None:
    """P20: any attempt to open a connection fails the test that made it."""
    import socket

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("P20: a test reached for the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@dataclass
class Refusals:
    """Stand-ins for everything that would reach a database or the network; each call is noted."""

    calls: list[str] = field(default_factory=list)

    def stub(self, name: str) -> Callable[..., Any]:
        def refuse(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            raise AssertionError(f"P20: the study called {name}")

        return refuse


DATA_ACCESS = (
    "quantpulse.ml.pipeline.load_price_bars",
    "quantpulse.features.store.load_price_bars",
    "quantpulse.data.ingest.fetch_daily_bars",
)


@contextlib.contextmanager
def offline_study(recorder: FitRecorder | None) -> Iterator[Refusals]:
    """Patch the study's seams: fits go to `recorder`, any data access is refused and noted."""
    module = study()
    refusals = Refusals()
    with contextlib.ExitStack() as stack:
        if recorder is not None:
            stack.enter_context(mock.patch.object(module, "train_final_model", recorder))
        for name in ("get_engine", "load_inputs", "fetch_factor_bars", "fetch_daily_bars"):
            stack.enter_context(mock.patch.object(module, name, refusals.stub(name)))
        for target in DATA_ACCESS:
            stack.enter_context(mock.patch(target, refusals.stub(target)))
        yield refusals


@dataclass
class Run:
    world: World
    recorder: FitRecorder
    cells: pd.DataFrame
    summary: list[Any]
    finished: list[tuple[str, pd.DataFrame]]
    refusals: Refusals
    exchanges: tuple[str, ...]
    seeds: tuple[int, ...]


def run_study(
    world: World,
    exchanges: Sequence[str],
    seeds: Sequence[int] = SEEDS,
    plan: Plan = default_rule,
    fail: Callable[[Fit, list[Fit]], BaseException | None] | None = None,
    truth: Truth = developer_outside_features,
) -> Run:
    """Run `outside_information` on copies of the world's frames, offline, with the recorder."""
    recorder = FitRecorder(world, plan, fail, truth)
    finished: list[tuple[str, pd.DataFrame]] = []

    def on_market(code: str, cells: pd.DataFrame) -> None:
        recorder.events.append(("on_market", code))
        finished.append((code, cells.copy()))

    with offline_study(recorder) as refusals:
        cells, summary = study().outside_information(
            AS_OF_TEXT,
            world.bars.copy(),
            world.page_views.copy(),
            world.factor_bars.copy(),
            exchanges=tuple(exchanges),
            seeds=tuple(seeds),
            on_market=on_market,
        )
    return Run(
        world, recorder, cells, list(summary), finished, refusals, tuple(exchanges), tuple(seeds)
    )


# ---- the reference: cells and summary computed from the spec's rules
def arm_kind(arm: str, panel_has_exposures: bool) -> str:
    """The kind of model the stand-in becomes for an arm whose panel is the given one."""
    if arm == "base":
        return "base"
    if arm.startswith("attention"):
        return "placebo" if arm.endswith("_placebo") else "group"
    if not panel_has_exposures:
        return "base"
    return "exp_placebo" if arm.endswith("_placebo") else "exp_group"


def expected_cells(
    world: World,
    exchanges: Sequence[str],
    seeds: Sequence[int] = SEEDS,
    plan: Plan = default_rule,
    truth: Truth = developer_outside_features,
) -> pd.DataFrame:
    """One row per market, origin, seed and arm, with the forward and holdout IC the rule gives."""
    rows = []
    for code in exchanges:
        full = labelled_frame(market_bars(world, code))
        origins = expected_origins(world, code)
        known = None
        if origins:
            known = truth(world, code)
            known = known.assign(date=as_dates(known["date"]))
        for origin in origins:
            window = full[full["date"].isin(origin.window)]
            _, holdout = split_by_date(origin.panel, HOLDOUT_FRACTION, TrainConfig().embargo_days)
            assert known is not None
            panel_values = origin.panel[["ticker", "date"]].merge(
                known, on=["ticker", "date"], how="left"
            )
            has_exposures = bool(panel_values[list(EXPOSURE_COLUMNS)].notna().to_numpy().any())
            for seed in seeds:
                for arm in ARMS:
                    kind = arm_kind(arm, has_exposures)
                    rows.append(
                        {
                            "market": code,
                            "origin_date": origin.date,
                            "seed": seed,
                            "arm": arm,
                            "forward_ic": scored_ic(
                                window, code, seed, plan(code, kind, "forward")
                            ),
                            "holdout_ic": scored_ic(
                                holdout, code, seed, plan(code, kind, "holdout")
                            ),
                        }
                    )
    return pd.DataFrame(
        rows, columns=["market", "origin_date", "seed", "arm", "forward_ic", "holdout_ic"]
    )


def scored_ic(rows: pd.DataFrame, code: str, seed: int, rule: Rule) -> float:
    infos = [
        RowInfo(code, r.ticker, r.date, float(r.fwd_ret)) for r in rows.itertuples(index=False)
    ]
    frame = pd.DataFrame(
        {
            "date": [i.date for i in infos],
            "pred": predictions(infos, seed, rule),
            "fwd_ret": [i.label for i in infos],
        }
    )
    return information_coefficient(frame)


def reference_label(t: float, first_half: float, second_half: float) -> str:
    """The decision rule's step 5."""
    if t >= 2.0 and first_half > 0 and second_half > 0:
        return HELP
    if t <= -2.0 and first_half < 0 and second_half < 0:
        return HURT
    return UNRESOLVED  # NaN fails every comparison above


def ratio(numerator: float, denominator: float) -> float:
    if math.isnan(denominator) or denominator == 0:
        return NAN
    return numerator / denominator


def mean_or_nan(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if len(values) else NAN


def pearson(x: Sequence[float], y: Sequence[float]) -> float:
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    return sxy / math.sqrt(sxx * syy)


@dataclass(frozen=True)
class ReferencePooled:
    series: pd.Series
    mean: float
    se_months: float
    se_independent: float
    std_error: float
    t: float
    cross_corr: float
    first_half: float
    second_half: float


POOLED_FIELDS = (
    "mean",
    "se_months",
    "se_independent",
    "std_error",
    "t",
    "cross_corr",
    "first_half",
    "second_half",
)


def reference_pooled(contrasts: pd.DataFrame, market_ses: Mapping[str, float]) -> ReferencePooled:
    """The decision rule's steps 2-4, written from the spec."""
    if contrasts.empty:
        empty = pd.Series([], dtype=float, index=pd.PeriodIndex([], freq="M"))
        return ReferencePooled(empty, NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN)
    months = [pd.Period(pd.Timestamp(d), freq="M") for d in contrasts["origin_date"]]
    per_market: dict[str, dict[pd.Period, float]] = {}
    for market in sorted(set(contrasts["market"])):
        values: dict[pd.Period, list[float]] = {}
        for month, m, value in zip(months, contrasts["market"], contrasts["contrast"], strict=True):
            if m == market:
                values.setdefault(month, []).append(float(value))
        per_market[market] = {month: mean_or_nan(v) for month, v in values.items()}
    all_months = sorted({month for values in per_market.values() for month in values})
    series = pd.Series(
        [mean_or_nan([v[m] for v in per_market.values() if m in v]) for m in all_months],
        index=pd.PeriodIndex(all_months, freq="M"),
        dtype=float,
    )
    points = [float(v) for v in series]
    d = mean_or_nan(points)
    se_months = newey_west_se(points, max_lag=MAX_LAG)
    ses = [float(market_ses[m]) for m in per_market]
    se_independent = math.sqrt(sum(s * s for s in ses)) / len(ses)
    if math.isnan(se_months) or math.isnan(se_independent):
        se = NAN
    else:
        se = max(se_months, se_independent)
    pairs = []
    names = sorted(per_market)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            shared = sorted(set(per_market[a]) & set(per_market[b]))
            xa = [per_market[a][m] for m in shared]
            xb = [per_market[b][m] for m in shared]
            if len(shared) < 12 or len(set(xa)) == 1 or len(set(xb)) == 1:
                continue
            pairs.append(pearson(xa, xb))
    half = len(points) // 2
    return ReferencePooled(
        series=series,
        mean=d,
        se_months=se_months,
        se_independent=se_independent,
        std_error=se,
        t=ratio(d, se),
        cross_corr=mean_or_nan(pairs),
        first_half=mean_or_nan(points[:half]),
        second_half=mean_or_nan(points[half:]),
    )


def market_row(values: Sequence[float]) -> dict[str, Any]:
    """A per-market row from its per-origin contrasts in date order (step 1)."""
    n = len(values)
    if n == 0:
        mean = se = t = first = second = autocorr = NAN
    else:
        mean = mean_or_nan(values)
        se = newey_west_se(list(values), max_lag=MAX_LAG)
        t = ratio(mean, se)
        first, second = mean_or_nan(values[: n // 2]), mean_or_nan(values[n // 2 :])
        autocorr = lag1_autocorrelation(list(values))
    return {
        "mean": mean,
        "std_error": se,
        "t": t,
        "n_origins": n,
        "n_favour": sum(1 for v in values if v > 0),
        "first_half": first,
        "second_half": second,
        "autocorr": autocorr,
        "smallest_resolvable": 2 * se,
        "label": reference_label(t, first, second),
        "exploratory": True,
        "n_months": None,
        "se_months": NAN,
        "se_independent": NAN,
        "cross_corr": NAN,
    }


Key = tuple[str, str, str, str]  # scope, group, role, measure


def expected_summary(cells: pd.DataFrame, exchanges: Sequence[str]) -> dict[Key, dict[str, Any]]:
    """Every summary row the spec defines, keyed by scope, group, role and measure."""
    averaged = cells.groupby(["market", "origin_date", "arm"])[list(MEASURES)].mean()

    def contrasts(code: str, measure: str, arm: str, other: str) -> list[tuple[dt.date, float]]:
        if code not in set(cells["market"]):
            return []
        mine = averaged.xs(code, level="market")[measure]
        dates = sorted({d for d, _ in mine.index})
        return [(d, float(mine[(d, arm)] - mine[(d, other)])) for d in dates]

    out: dict[Key, dict[str, Any]] = {}

    def rows_for(group: str, role: str, arm: str, against: str) -> None:
        other = "base" if against == "base" else GROUPS[group][1]
        for measure in MEASURES:
            per_market = {code: contrasts(code, measure, arm, other) for code in exchanges}
            ses = {}
            for code, values in per_market.items():
                row = market_row([v for _, v in values])
                out[(code, group, role, measure)] = {**row, "against": against}
                if values:
                    ses[code] = row["std_error"]
            frame = pd.DataFrame(
                [
                    {"market": code, "origin_date": d, "contrast": v}
                    for code, values in per_market.items()
                    for d, v in values
                ],
                columns=["market", "origin_date", "contrast"],
            )
            p = reference_pooled(frame, ses)
            points = [float(v) for v in p.series]
            out[("pooled", group, role, measure)] = {
                "against": against,
                "mean": p.mean,
                "std_error": p.std_error,
                "t": p.t,
                "n_origins": sum(len(v) for v in per_market.values()),
                "n_favour": sum(1 for v in per_market.values() for _, c in v if c > 0),
                "first_half": p.first_half,
                "second_half": p.second_half,
                "autocorr": lag1_autocorrelation(points),
                "smallest_resolvable": 2 * p.std_error,
                "label": reference_label(p.t, p.first_half, p.second_half),
                "exploratory": False,
                "n_months": len(points),
                "se_months": p.se_months,
                "se_independent": p.se_independent,
                "cross_corr": p.cross_corr,
            }

    for group, (arm, placebo) in GROUPS.items():
        rows_for(group, "placebo", placebo, "base")
        failed = out[("pooled", group, "placebo", "forward_ic")]["label"] == HELP
        rows_for(group, "group", arm, "placebo" if failed else "base")
    return out


def same_value(actual: Any, expected: Any) -> bool:
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(actual, (float, np.floating)) and math.isnan(float(actual))
    if expected is None or isinstance(expected, (bool, str)):
        return bool(actual == expected) and isinstance(actual, (type(expected), np.bool_))
    if isinstance(expected, int):
        return isinstance(actual, (int, np.integer)) and int(actual) == expected
    return isinstance(actual, (float, np.floating, int, np.integer)) and math.isclose(
        float(actual), float(expected), rel_tol=1e-9, abs_tol=1e-12
    )


def summary_by_key(summary: Sequence[Any]) -> dict[Key, Any]:
    out: dict[Key, Any] = {}
    for row in summary:
        key = (row.scope, row.group, row.role, row.measure)
        assert key not in out, f"P17: two summary rows for {key}"
        out[key] = row
    return out


def assert_summary_matches(
    summary: Sequence[Any], expected: Mapping[Key, Mapping[str, Any]], prop: str
) -> None:
    got = summary_by_key(summary)
    assert set(got) == set(expected), (
        f"{prop}: the summary should hold one row per scope, group, role and measure; "
        f"missing {sorted(set(expected) - set(got))}, extra {sorted(set(got) - set(expected))}"
    )
    wrong = []
    for key, fields in expected.items():
        for name, value in fields.items():
            actual = getattr(got[key], name)
            if not same_value(actual, value):
                wrong.append(f"{key} {name}: got {actual!r}, the rule gives {value!r}")
    assert not wrong, f"{prop}: summary rows differ from the decision rule:\n  " + "\n  ".join(
        wrong[:40]
    )


# ---- cells, whose column names the spec leaves open
def normal_text(value: Any) -> str:
    """Dates as ISO days (a date, a timestamp at midnight or its text), anything else as text."""
    if isinstance(value, (dt.date, pd.Timestamp)):
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    text = str(value)
    if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
        with contextlib.suppress(ValueError):
            return dt.date.fromisoformat(text[:10]).isoformat()
    return text


def column_holding(
    frame: pd.DataFrame, values: Sequence[Any], *, numeric: bool = False
) -> str | None:
    """The name of a column of `frame` whose values, as a multiset, are `values`.

    The spec says what cells hold but not the columns' names, so a test finds each by its values.
    """
    if numeric:
        want = np.sort(np.asarray(values, dtype=float))
        for col in frame.columns:
            got = pd.to_numeric(frame[col], errors="coerce").to_numpy(dtype=float)
            if len(got) != len(want) or np.isnan(got).any() != np.isnan(want).any():
                continue
            if np.allclose(np.sort(got), want, rtol=1e-9, atol=1e-12, equal_nan=True):
                return str(col)
        return None
    want_text = sorted(normal_text(v) for v in values)
    for col in frame.columns:
        if sorted(normal_text(v) for v in frame[col]) == want_text:
            return str(col)
    return None


CELL_ITEMS = (
    ("market", "market", False),
    ("origin date", "origin_date", False),
    ("seed", "seed", True),
    ("arm", "arm", False),
    ("forward IC", "forward_ic", True),
    ("holdout IC", "holdout_ic", True),
)


def cell_columns(cells: pd.DataFrame, expected: pd.DataFrame) -> dict[str, str | None]:
    return {
        ref: column_holding(cells, list(expected[ref]), numeric=numeric)
        for _, ref, numeric in CELL_ITEMS
    }


def cell_keys(cells: pd.DataFrame, expected: pd.DataFrame) -> list[tuple[str, str, str, str]]:
    """Each cells row as (market, origin date, seed, arm), found through `cell_columns`."""
    cols = cell_columns(cells, expected)
    names = [cols[ref] for ref in ("market", "origin_date", "seed", "arm")]
    assert None not in names, (
        f"cells has no column for one of market, origin date, seed, arm: {cols}"
    )
    return [
        (normal_text(a), normal_text(b), str(int(float(c))), normal_text(d))
        for a, b, c, d in zip(*(cells[n] for n in names), strict=True)
    ]


def assert_cells_hold(cells: pd.DataFrame, expected: pd.DataFrame, prop: str) -> None:
    """One row per market, origin, seed and arm, with origin date, forward IC and holdout IC."""
    assert len(cells) == len(expected), (
        f"{prop}: cells has {len(cells)} rows; the rule gives {len(expected)}"
    )
    keys = cell_keys(cells, expected)
    assert len(set(keys)) == len(keys), f"{prop}: a market, origin, seed and arm appear twice"
    cols = cell_columns(cells, expected)
    missing = [name for name, ref, _ in CELL_ITEMS if cols[ref] is None]
    assert not missing, f"{prop}: no column of cells holds each fit's {', '.join(missing)}"
    # Row by row, not only column by column: each key carries its own ICs.
    want = {
        (normal_text(r.market), normal_text(r.origin_date), str(r.seed), r.arm): (
            r.forward_ic,
            r.holdout_ic,
        )
        for r in expected.itertuples(index=False)
    }
    forward, holdout = cols["forward_ic"], cols["holdout_ic"]
    assert forward is not None and holdout is not None
    for key, f, h in zip(keys, cells[forward], cells[holdout], strict=True):
        assert key in want, f"{prop}: cells has a row for {key}, which the rule does not fit"
        assert same_value(float(f), want[key][0]), f"{prop}: forward IC of {key}"
        assert same_value(float(h), want[key][1]), f"{prop}: holdout IC of {key}"
