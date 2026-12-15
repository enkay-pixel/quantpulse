"""Outside information for the pre-registered study in docs/specs/outside-information.md.

**In short:** two kinds of input the model does not use today, computed so that the study can
measure whether they would help: how much more than usual a company's Wikipedia article was read
last week (attention), and how strongly each stock moves with the dollar, oil, gold and US rates
beyond what its market explains (exposures).

Nothing in production imports this module (P1). Every value dated `t` uses only data dated before
`t`, because the model scores at the close of `t` and a day's page views or a factor's close are
not complete until after some markets close (P3, P6).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from quantpulse.data.calendar import EXCHANGES

ATTENTION_COLUMNS: tuple[str, ...] = ("attention_cs_rank",)
EXPOSURE_COLUMNS: tuple[str, ...] = (
    "beta_usd_cs_rank",
    "beta_oil_cs_rank",
    "beta_gold_cs_rank",
    "beta_rates_cs_rank",
)
#: The dollar against each market's currency, as Yahoo names it.
USD_TICKERS: dict[str, str] = {
    "XNYS": "DX-Y.NYB",
    "XJSE": "ZAR=X",
    "XLON": "GBP=X",
    "XETR": "EUR=X",
    "XPAR": "EUR=X",
    "XAMS": "EUR=X",
    "XSWX": "CHF=X",
}
FACTOR_TICKERS: dict[str, str] = {"oil": "BNO", "gold": "GLD", "rates": "^TNX"}
#: A yield is not a price: its move is a change, not a log return.
LEVEL_FACTORS: frozenset[str] = frozenset({"^TNX"})

WINDOW_DAYS = (1, 7)  # the window: t - 7 to t - 1, calendar days
BASELINE_DAYS = (8, 97)  # the baseline: t - 97 to t - 8
MIN_WINDOW_DAYS = 5
MIN_BASELINE_DAYS = 60
PAIR_ROWS = 5  # a return pairs a row with the row five rows earlier, as the features count rows
EXPOSURE_WINDOW = 250
MIN_PAIRS = 200
COLLINEAR = 0.999


def _days(values: pd.Series | Sequence[object]) -> np.ndarray:
    """Dates of any form (datetime.date, Timestamp, ISO text) as numpy days."""
    return np.asarray(pd.to_datetime(pd.Series(list(values))), dtype="datetime64[D]")


def attention_log_ratio(page_views: pd.DataFrame, keys: pd.DataFrame) -> pd.Series:
    """`ln((mean of the window + 1) / (median of the baseline + 1))` per key, NaN where none (P2).

    Only rows of the article the ticker's latest row dated on or before `t - 1` carries count, so
    a renamed article starts again from nothing (P4).
    """
    values = np.full(len(keys), np.nan)
    if len(keys) and len(page_views):
        views = page_views.assign(_day=_days(page_views["date"]))
        views = views.sort_values(["ticker", "_day"], kind="mergesort")
        by_ticker = {}
        for ticker, rows in views.groupby("ticker", sort=False):
            days = rows["_day"].to_numpy()
            articles = rows["article"].to_numpy()
            per_article = {
                article: (part["_day"].to_numpy(), part["views"].to_numpy(dtype=float))
                for article, part in rows.groupby("article", sort=False)
            }
            by_ticker[ticker] = (days, articles, per_article)
        one = np.timedelta64(1, "D")
        for pos, (ticker, t) in enumerate(zip(keys["ticker"], _days(keys["date"]), strict=True)):
            if ticker not in by_ticker:
                continue
            days, articles, per_article = by_ticker[ticker]
            latest = int(np.searchsorted(days, t - one, side="right"))
            if latest == 0:
                continue
            a_days, a_views = per_article[articles[latest - 1]]
            window = slice(
                int(np.searchsorted(a_days, t - WINDOW_DAYS[1] * one, side="left")),
                int(np.searchsorted(a_days, t - WINDOW_DAYS[0] * one, side="right")),
            )
            baseline = slice(
                int(np.searchsorted(a_days, t - BASELINE_DAYS[1] * one, side="left")),
                int(np.searchsorted(a_days, t - BASELINE_DAYS[0] * one, side="right")),
            )
            if (
                np.unique(a_days[window]).size < MIN_WINDOW_DAYS
                or np.unique(a_days[baseline]).size < MIN_BASELINE_DAYS
            ):
                continue
            mean = float(a_views[window].mean())
            median = float(np.median(a_views[baseline]))
            values[pos] = np.log((mean + 1.0) / (median + 1.0))
    return pd.Series(values, index=keys.index, dtype=float)


def _last_close(dates: np.ndarray, closes: np.ndarray, days: np.ndarray) -> np.ndarray:
    """F(d): each day's last close dated on or before it, NaN when there is none (P7)."""
    i = np.searchsorted(dates, days, side="right")
    return np.where(i > 0, closes[np.maximum(i - 1, 0)] if len(closes) else np.nan, np.nan)


def _rolling_slope(y: np.ndarray, m: np.ndarray, f: np.ndarray) -> np.ndarray:
    """Per row, the slope on `f` in an OLS fit of `y` on a constant, `m` and `f`, over the 250
    pairs before the row; NaN with fewer than 200 complete pairs or collinear regressors."""
    n = len(y)
    pad = np.full(EXPOSURE_WINDOW, np.nan)

    def windows(values: np.ndarray) -> np.ndarray:
        return sliding_window_view(np.concatenate([pad, values]), EXPOSURE_WINDOW)[:n]

    ys, ms, fs = windows(y), windows(m), windows(f)
    ok = ~(np.isnan(ys) | np.isnan(ms) | np.isnan(fs))
    count = ok.sum(axis=1)
    with np.errstate(all="ignore"):

        def centred(values: np.ndarray) -> np.ndarray:
            mean = np.where(ok, values, 0.0).sum(axis=1) / count
            return np.where(ok, values - mean[:, None], 0.0)

        dy, dm, df = centred(ys), centred(ms), centred(fs)
        smm, sff, smf = (dm * dm).sum(axis=1), (df * df).sum(axis=1), (dm * df).sum(axis=1)
        smy, sfy = (dm * dy).sum(axis=1), (df * dy).sum(axis=1)
        slope = (smm * sfy - smf * smy) / (smm * sff - smf * smf)
        corr = smf / np.sqrt(smm * sff)

    def flat(values: np.ndarray) -> np.ndarray:
        return np.where(ok, values, -np.inf).max(axis=1) == np.where(ok, values, np.inf).min(axis=1)

    valid = (count >= MIN_PAIRS) & ~flat(ms) & ~flat(fs) & (np.abs(corr) < COLLINEAR)
    return np.where(valid, slope, np.nan)


def factor_exposures(
    bars: pd.DataFrame, benchmark: str, factor_bars: pd.DataFrame, factors: dict[str, str]
) -> pd.DataFrame:
    """Each row's exposure to each factor beyond its market (P5-P7): ticker, date, beta_<name>."""
    columns = ["ticker", "date", *(f"beta_{name}" for name in factors)]
    series = {}
    for factor in set(factors.values()):
        f_rows = factor_bars[factor_bars["ticker"] == factor]
        f_rows = f_rows.assign(_day=_days(f_rows["date"])).sort_values("_day", kind="mergesort")
        series[factor] = (f_rows["_day"].to_numpy(), f_rows["close"].to_numpy(dtype=float))
    bench_rows = bars[bars["ticker"] == benchmark]
    bench = pd.Series(bench_rows["close"].to_numpy(dtype=float), index=_days(bench_rows["date"]))
    frames = []
    for _, rows in bars.groupby("ticker", sort=True):
        rows = rows.assign(_day=_days(rows["date"])).sort_values("_day", kind="mergesort")
        days, close = rows["_day"].to_numpy(), rows["close"].to_numpy(dtype=float)
        now, then = days[PAIR_ROWS:], days[: max(len(days) - PAIR_ROWS, 0)]
        y, m = np.full(len(days), np.nan), np.full(len(days), np.nan)
        with np.errstate(all="ignore"):
            y[PAIR_ROWS:] = np.log(close[PAIR_ROWS:] / close[: len(then)])
            m[PAIR_ROWS:] = np.log(
                bench.reindex(now).to_numpy(dtype=float) / bench.reindex(then).to_numpy(dtype=float)
            )
        out = {"ticker": rows["ticker"].to_numpy(), "date": rows["date"].to_numpy()}
        for name, factor in factors.items():
            f_dates, f_closes = series[factor]
            f_now, f_then = (
                _last_close(f_dates, f_closes, now),
                _last_close(f_dates, f_closes, then),
            )
            move = np.full(len(days), np.nan)
            with np.errstate(all="ignore"):
                move[PAIR_ROWS:] = (
                    f_now - f_then if factor in LEVEL_FACTORS else np.log(f_now / f_then)
                )
            out[f"beta_{name}"] = _rolling_slope(y, m, move)
        frames.append(pd.DataFrame(out))
    return pd.concat(frames, ignore_index=True)[columns]


def rank_within_date(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
    """Each value replaced by its percentile rank among the date's rows; missing stays missing
    (P9)."""
    out = frame.copy()
    for column in columns:
        out[column] = out.groupby("date")[column].rank(pct=True)
    return out


def permute_within_date(frame: pd.DataFrame, columns: Sequence[str], seed: int) -> pd.DataFrame:
    """The placebo: each row's block of `columns` moved to another row of the same date (P8)."""
    rng = np.random.default_rng(seed)
    source = np.arange(len(frame))
    for _, positions in sorted(frame.groupby("date").indices.items()):
        source[positions] = rng.permutation(positions)
    out = frame.copy()
    for column in columns:
        out[column] = frame[column].to_numpy()[source]
    return out


def outside_features(
    bars: pd.DataFrame, page_views: pd.DataFrame, factor_bars: pd.DataFrame, exchange: str
) -> pd.DataFrame:
    """One market's attention and exposures per bar row, ranked within each date."""
    keys = bars[["ticker", "date"]].reset_index(drop=True)
    frame = keys.assign(attention=attention_log_ratio(page_views, keys).to_numpy())
    factors = {"usd": USD_TICKERS[exchange], **FACTOR_TICKERS}
    betas = factor_exposures(bars, EXCHANGES[exchange].benchmark, factor_bars, factors)
    frame = frame.merge(betas, on=["ticker", "date"], how="left")
    raw = ["attention", *(f"beta_{name}" for name in factors)]
    frame = rank_within_date(frame, raw)
    frame = frame.rename(columns={c: f"{c}_cs_rank" for c in raw})
    return frame[["ticker", "date", *ATTENTION_COLUMNS, *EXPOSURE_COLUMNS]]
