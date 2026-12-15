"""Does outside information add skill? The study docs/specs/outside-information.md registers.

**In short:** in every market, the model is refitted with and without each kind of outside
information (attention and exposures, `features.outside`) at about 68 origins, and each refit is
scored on the 21 sessions that follow it. A shuffled copy of each kind is the negative control.
The decision rests on one pooled figure per kind across all markets, with an error measured from
how the markets move together.

Nothing in production imports this module (P1); `quantpulse outside-info` is its only caller. It
reads no database and no network itself: prices, page views and factor bars arrive as frames, and
`load_inputs` and `fetch_factor_bars` are the command's seams (P20).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import math
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.engine import Engine

from quantpulse.data.calendar import EXCHANGES
from quantpulse.data.ingest import fetch_daily_bars
from quantpulse.db import PageView, get_engine
from quantpulse.features.engineering import (
    build_training_frame,
    compute_features,
    feature_columns_for,
    make_forward_returns,
)
from quantpulse.features.outside import (
    ATTENTION_COLUMNS,
    EXPOSURE_COLUMNS,
    FACTOR_TICKERS,
    USD_TICKERS,
    outside_features,
    permute_within_date,
)
from quantpulse.features.store import load_price_bars
from quantpulse.ml.fixed_defaults import FIXED_SEEDS, fixed_default
from quantpulse.ml.metrics import information_coefficient, lag1_autocorrelation, newey_west_se
from quantpulse.ml.training import TrainConfig, train_final_model
from quantpulse.ml.tuning_budget import rolling_origins

# The command reaches the database and the network only through these names, looked up here at
# call time, so tests can replace them (P20).
__all__ = [
    "ARMS",
    "Contrast",
    "EmptyFactorSeries",
    "Pooled",
    "fetch_daily_bars",
    "fetch_factor_bars",
    "get_engine",
    "label",
    "load_inputs",
    "outside_information",
    "pooled",
]

logger = logging.getLogger(__name__)

ARMS = ("base", "attention", "attention_placebo", "exposures", "exposures_placebo")
STEP_SESSIONS = 21
MAX_LAG = 3
REGISTERED_AS_OF = "2026-12-11"

GROUPS: dict[str, tuple[str, ...]] = {
    "attention": ATTENTION_COLUMNS,
    "exposures": EXPOSURE_COLUMNS,
}
MEASURES = ("forward_ic", "holdout_ic")
CELL_COLUMNS = ["market", "origin_date", "seed", "arm", "forward_ic", "holdout_ic"]
HELP, HURT, UNRESOLVED = "shown to help", "shown to hurt", "not resolved"
NAN = float("nan")


@dataclass(frozen=True)
class Contrast:
    scope: str  # "pooled" or a market code
    group: str  # "attention" or "exposures"
    role: str  # "group": the group's arm; "placebo": its placebo arm, the negative control
    against: str  # "base" or "placebo"; always "base" when role is "placebo"
    measure: str  # "forward_ic" or "holdout_ic"
    mean: float
    std_error: float
    t: float
    n_origins: int
    n_favour: int  # origins where the contrast is above 0
    first_half: float
    second_half: float
    autocorr: float  # lag-1 autocorrelation of the per-origin contrasts
    smallest_resolvable: float  # 2 x std_error
    label: str  # "shown to help", "shown to hurt" or "not resolved"
    exploratory: bool  # True for every per-market row
    n_months: int | None  # pooled rows: months in the pooled series; per-market rows: None
    se_months: float  # pooled rows only; NaN on per-market rows
    se_independent: float  # pooled rows only; NaN on per-market rows
    cross_corr: float  # pooled rows only; NaN on per-market rows or when missing


@dataclass(frozen=True)
class Pooled:
    series: pd.Series  # c_m, indexed by month (pd.Period, freq "M"), in date order
    mean: float  # D
    se_months: float
    se_independent: float
    std_error: float  # SE_D, the larger of the two
    t: float  # NaN when std_error is 0 or NaN
    cross_corr: float
    first_half: float
    second_half: float


def _mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if len(values) else NAN


def _ratio(numerator: float, denominator: float) -> float:
    """A `t` is missing, never infinite, when its error is 0 or missing."""
    if math.isnan(denominator) or denominator == 0:
        return NAN
    return numerator / denominator


def _pearson(x: Sequence[float], y: Sequence[float]) -> float:
    mx, my = _mean(x), _mean(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    return sxy / math.sqrt(sxx * syy)


def label(t: float, first_half: float, second_half: float) -> str:
    """The decision rule's step 5. NaN fails every comparison, so it is "not resolved"."""
    if t >= 2.0 and first_half > 0 and second_half > 0:
        return HELP
    if t <= -2.0 and first_half < 0 and second_half < 0:
        return HURT
    return UNRESOLVED


def pooled(contrasts: pd.DataFrame, market_ses: Mapping[str, float]) -> Pooled:
    """The decision rule's steps 2-4 over one row per market and origin, seeds averaged."""
    if contrasts.empty:
        empty = pd.Series([], dtype=float, index=pd.PeriodIndex([], freq="M"))
        return Pooled(empty, NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN)
    months = [pd.Period(pd.Timestamp(d), freq="M") for d in contrasts["origin_date"]]
    collected: dict[str, dict[pd.Period, list[float]]] = {}
    for month, market, value in zip(
        months, contrasts["market"], contrasts["contrast"], strict=True
    ):
        collected.setdefault(market, {}).setdefault(month, []).append(float(value))
    per_market = {
        market: {month: _mean(values) for month, values in by_month.items()}
        for market, by_month in collected.items()
    }
    all_months = sorted({month for values in per_market.values() for month in values})
    points = [_mean([v[m] for v in per_market.values() if m in v]) for m in all_months]
    series = pd.Series(points, index=pd.PeriodIndex(all_months, freq="M"), dtype=float)
    d = _mean(points)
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
            pairs.append(_pearson(xa, xb))
    half = len(points) // 2
    return Pooled(
        series=series,
        mean=d,
        se_months=se_months,
        se_independent=se_independent,
        std_error=se,
        t=_ratio(d, se),
        cross_corr=_mean(pairs),
        first_half=_mean(points[:half]),
        second_half=_mean(points[half:]),
    )


class EmptyFactorSeries(ValueError):
    """A factor series came back empty, so the run stops before any fit (P18)."""


def fetch_factor_bars(
    start: dt.date, end: dt.date, fetch: Callable[..., pd.DataFrame] | None = None
) -> pd.DataFrame:
    """Every market's factor bars, in `fetch_daily_bars`' long shape, in one batch."""
    tickers = sorted({*USD_TICKERS.values(), *FACTOR_TICKERS.values()})
    bars = (fetch or fetch_daily_bars)(tickers, start, end)
    for ticker in tickers:
        if not (bars["ticker"] == ticker).any():
            raise EmptyFactorSeries(f"factor series {ticker} came back empty for {start}..{end}")
    return bars


def load_inputs(engine: Engine, as_of: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Stored bars of every market and the `page_views` rows, both to `as_of`."""
    end = dt.date.fromisoformat(as_of)
    bars = load_price_bars(engine, end=end)
    query = select(PageView.ticker, PageView.date, PageView.article, PageView.views).where(
        PageView.date <= end
    )
    with engine.connect() as conn:
        page_views = pd.read_sql(query, conn)
    return bars, page_views


def _labelled(bars: pd.DataFrame, cfg: TrainConfig) -> pd.DataFrame:
    """Rows and labels as production builds them from these bars."""
    return build_training_frame(
        compute_features(bars), make_forward_returns(bars, cfg.horizon_days)
    )


def _cut(frame: pd.DataFrame, as_of: dt.date) -> pd.DataFrame:
    frame = frame.assign(date=pd.to_datetime(frame["date"]).dt.date)
    return frame[frame["date"] <= as_of].reset_index(drop=True)


def _placebo_seed(code: str, origin_date: dt.date, group: str) -> int:
    """One fixed shuffle per market, origin and group, shared by both seeds' fits."""
    return zlib.crc32(f"{code}|{origin_date.isoformat()}|{group}".encode())


def _market_cells(
    code: str,
    bars: pd.DataFrame,
    page_views: pd.DataFrame,
    factor_bars: pd.DataFrame,
    seeds: tuple[int, ...],
) -> pd.DataFrame:
    cfg = TrainConfig()
    full = _labelled(bars, cfg)
    dates = sorted(full["date"].unique())
    try:
        indices = rolling_origins(len(dates), cfg, STEP_SESSIONS, len(dates))
    except ValueError:
        logger.warning("%s: %d labelled dates, too few for origins", code, len(dates))
        indices = []
    origins = [i for i in indices if len(dates[i : i + STEP_SESSIONS]) == STEP_SESSIONS]
    if not origins:
        return pd.DataFrame(columns=CELL_COLUMNS)
    outside = outside_features(bars, page_views, factor_bars, code)
    base_cols = list(feature_columns_for(code))
    params = fixed_default(EXCHANGES[code].learning_rate_ceiling)
    rows: list[dict[str, Any]] = []
    for i in origins:
        origin_date = dates[i]
        window = set(dates[i : i + STEP_SESSIONS])
        panel = _labelled(bars[bars["date"] < origin_date], cfg)
        panel = panel.merge(outside, on=["ticker", "date"], how="left")
        forward = full[full["date"].isin(window)].merge(outside, on=["ticker", "date"], how="left")
        arms: dict[str, tuple[pd.DataFrame, pd.DataFrame, list[str]]] = {
            "base": (panel, forward, base_cols)
        }
        for group, columns in GROUPS.items():
            cols = base_cols + list(columns)
            seed = _placebo_seed(code, origin_date, group)
            arms[group] = (panel, forward, cols)
            arms[f"{group}_placebo"] = (
                permute_within_date(panel, columns, seed),
                permute_within_date(forward, columns, seed + 1),
                cols,
            )
        for fit_seed in seeds:
            fit_cfg = dataclasses.replace(cfg, seed=fit_seed)
            for arm in ARMS:
                frame, scored, cols = arms[arm]
                model, holdout = train_final_model(frame, cols, params, fit_cfg)
                preds = np.asarray(model.predict(scored[cols]))
                rows.append(
                    {
                        "market": code,
                        "origin_date": origin_date,
                        "seed": fit_seed,
                        "arm": arm,
                        "forward_ic": information_coefficient(scored.assign(pred=preds)),
                        "holdout_ic": information_coefficient(holdout),
                    }
                )
        logger.info("%s origin %s: %d fits", code, origin_date, len(seeds) * len(ARMS))
    return pd.DataFrame(rows, columns=CELL_COLUMNS)


def _market_row(
    code: str, group: str, role: str, against: str, measure: str, values: list[float]
) -> Contrast:
    """A per-market row from its per-origin contrasts in date order (step 1)."""
    n = len(values)
    if n == 0:
        mean = se = t = first = second = autocorr = NAN
    else:
        mean = _mean(values)
        se = newey_west_se(values, max_lag=MAX_LAG)
        t = _ratio(mean, se)
        first, second = _mean(values[: n // 2]), _mean(values[n // 2 :])
        autocorr = lag1_autocorrelation(values)
    return Contrast(
        scope=code,
        group=group,
        role=role,
        against=against,
        measure=measure,
        mean=mean,
        std_error=se,
        t=t,
        n_origins=n,
        n_favour=sum(1 for v in values if v > 0),
        first_half=first,
        second_half=second,
        autocorr=autocorr,
        smallest_resolvable=2 * se,
        label=label(t, first, second),
        exploratory=True,
        n_months=None,
        se_months=NAN,
        se_independent=NAN,
        cross_corr=NAN,
    )


def _summary(cells: pd.DataFrame, exchanges: Sequence[str]) -> list[Contrast]:
    """Every row of the decision rule: per market and pooled, per group, role and measure."""
    averaged = cells.groupby(["market", "origin_date", "arm"])[list(MEASURES)].mean()
    markets = set(cells["market"])

    def contrasts(code: str, measure: str, arm: str, other: str) -> list[tuple[dt.date, float]]:
        if code not in markets:
            return []
        mine = averaged.xs(code, level="market")[measure]
        origin_dates = sorted({d for d, _ in mine.index})
        return [(d, float(mine[(d, arm)] - mine[(d, other)])) for d in origin_dates]

    def rows_for(group: str, role: str, arm: str, against: str) -> list[Contrast]:
        other = "base" if against == "base" else f"{group}_placebo"
        out = []
        for measure in MEASURES:
            per_market = {code: contrasts(code, measure, arm, other) for code in exchanges}
            ses = {}
            for code, pairs in per_market.items():
                row = _market_row(code, group, role, against, measure, [v for _, v in pairs])
                out.append(row)
                if pairs:
                    ses[code] = row.std_error
            frame = pd.DataFrame(
                [
                    {"market": code, "origin_date": d, "contrast": v}
                    for code, pairs in per_market.items()
                    for d, v in pairs
                ],
                columns=["market", "origin_date", "contrast"],
            )
            p = pooled(frame, ses)
            out.append(
                Contrast(
                    scope="pooled",
                    group=group,
                    role=role,
                    against=against,
                    measure=measure,
                    mean=p.mean,
                    std_error=p.std_error,
                    t=p.t,
                    n_origins=sum(len(pairs) for pairs in per_market.values()),
                    n_favour=sum(1 for pairs in per_market.values() for _, c in pairs if c > 0),
                    first_half=p.first_half,
                    second_half=p.second_half,
                    autocorr=lag1_autocorrelation([float(v) for v in p.series]),
                    smallest_resolvable=2 * p.std_error,
                    label=label(p.t, p.first_half, p.second_half),
                    exploratory=False,
                    n_months=len(p.series),
                    se_months=p.se_months,
                    se_independent=p.se_independent,
                    cross_corr=p.cross_corr,
                )
            )
        return out

    summary: list[Contrast] = []
    for group in GROUPS:
        control = rows_for(group, "placebo", f"{group}_placebo", "base")
        failed = any(
            r.scope == "pooled" and r.measure == "forward_ic" and r.label == HELP for r in control
        )
        if failed:
            logger.warning(
                "%s: the pooled forward-IC placebo is shown to help, so the evaluation is suspect; "
                "the group's rows are computed against its placebo",
                group,
            )
        summary += control + rows_for(group, "group", group, "placebo" if failed else "base")
    return summary


def outside_information(
    as_of: str,
    bars: pd.DataFrame,
    page_views: pd.DataFrame,
    factor_bars: pd.DataFrame,
    exchanges: Sequence[str] = tuple(EXCHANGES),
    seeds: tuple[int, ...] = FIXED_SEEDS,
    on_market: Callable[[str, pd.DataFrame], None] | None = None,
) -> tuple[pd.DataFrame, list[Contrast]]:
    """Fit every arm of every cell, market by market, and summarise by the decision rule.

    Every frame is cut at `as_of` here, so rows dated later change nothing (P13).
    """
    end = dt.date.fromisoformat(as_of)
    bars, page_views, factor_bars = (_cut(f, end) for f in (bars, page_views, factor_bars))
    parts = []
    for code in exchanges:
        market_bars = bars[bars["exchange"] == code].reset_index(drop=True)
        cells = _market_cells(code, market_bars, page_views, factor_bars, tuple(seeds))
        if not cells.empty:
            parts.append(cells)
        if on_market is not None:
            on_market(code, cells)
    cells = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=CELL_COLUMNS)
    return cells, _summary(cells, exchanges)
