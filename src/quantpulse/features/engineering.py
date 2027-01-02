"""Vectorized feature engineering over long-format daily bars.

Input frames carry at least: ticker, date, close, volume. Windows count trading sessions.
All rolling windows are trailing-only — nothing here can see the future; the only
forward-looking column is the explicit `fwd_ret` target built by `make_forward_returns`.
"""

import numpy as np
import pandas as pd

from quantpulse.data.calendar import get_exchange, trading_days

#: Stored rows carry it, and every reader of them asks for this version only: the nightly refresh
#: never deletes a row, so rows a new definition leaves out would otherwise still be read. `v1`
#: counted stored rows; `v2` counts trading sessions.
FEATURE_VERSION = "v2"

# Per-ticker technical features (trailing windows)
_TECHNICAL = [
    "ret_1",
    "ret_5",
    "ret_21",
    "mom_63",
    "vol_21",
    "vol_63",
    "ma_ratio_21",
    "ma_ratio_63",
    "volume_z_21",
]
# Cross-sectional (per-date) transforms applied to these columns
_CROSS_SECTIONAL_BASE = ["ret_5", "ret_21", "mom_63", "ma_ratio_21"]

FEATURE_COLUMNS = _TECHNICAL + [f"{c}_cs_rank" for c in _CROSS_SECTIONAL_BASE]

#: The supervised label built by `make_forward_returns`. Named once so training,
#: baselines and any future consumer cannot disagree about it — a test fixture that
#: invented its own name passed 16 green tests and failed on the first real frame.
LABEL_COLUMN = "fwd_ret"


def _wide(bars: pd.DataFrame, column: str) -> pd.DataFrame:
    """`column` with a row per date and a column per ticker."""
    # Not `pivot_table`, which would average a repeated (ticker, date) instead of raising.
    return bars.pivot(index="date", columns="ticker", values=column)  # noqa: PD010


def _by_session(bars: pd.DataFrame, column: str) -> list[pd.DataFrame]:
    """One frame per market of `column`: a row per session, a column per ticker, NaN for no bar.

    A session is a day on the exchange's calendar on which at least one of the market's tickers in
    `bars` has a bar. The calendar alone would leave a whole market without features after a closure
    the library does not know; the stored dates alone would keep the days on which a market was
    closed and the vendor repeated the day before. Without an `exchange` column all tickers are one
    market, and every date in the frame is a session.
    """
    if bars.empty:
        return []
    if "exchange" not in bars.columns:
        return [_wide(bars, column)]
    frames = []
    for code, market in bars.groupby("exchange"):
        wide = _wide(market, column)
        days = pd.DatetimeIndex(wide.index).date
        open_days = set(trading_days(days[0], days[-1], str(code)))
        frames.append(wide[[day in open_days for day in days]])
    return frames


def _long(columns: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Per-session frames as one row per (date, ticker), keeping the rows that have every column."""
    wide = pd.concat(columns, axis=1, names=["column"])
    rows = wide.stack("ticker", future_stack=True)  # noqa: PD013 - `melt` would mix the columns
    return rows.dropna().reset_index()


def _tidy(parts: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    """The markets' rows in one frame, sorted by ticker then date."""
    if not parts:
        return pd.DataFrame(columns=["ticker", "date", *columns])
    rows = pd.concat(parts, ignore_index=True)[["ticker", "date", *columns]]
    return rows.sort_values(["ticker", "date"], ignore_index=True).rename_axis(columns=None)


def _mean_and_spread(
    values: pd.DataFrame, window: int, listed: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Mean and sample standard deviation of the values that exist in each trailing window.

    Both need two thirds of the window, so that a long suspension cannot give a spread measured
    from a handful of days, and a window that starts once the ticker is `listed`, so that a new
    listing waits for a full one.
    """
    rolling = values.rolling(window, min_periods=2 * window // 3)
    full = listed.shift(window - 1, fill_value=False)
    return rolling.mean().where(full), rolling.std().where(full)


def _market_features(close: pd.DataFrame, volume: pd.DataFrame) -> pd.DataFrame:
    """One market's feature rows, from its closes and volumes by session."""
    listed = close.notna().cummax()  # from the ticker's first bar on
    ret_1 = close / close.shift(1) - 1
    # The first daily return a ticker can have is the session after its first bar.
    returning = listed.shift(1, fill_value=False)
    log_volume = volume.astype("float64").apply(np.log1p)
    volume_mean, volume_spread = _mean_and_spread(log_volume, 21, listed)

    features: dict[str, pd.DataFrame] = {
        "ret_1": ret_1,
        "ret_5": close / close.shift(5) - 1,
        "ret_21": close / close.shift(21) - 1,
        "mom_63": close / close.shift(63) - 1,
        "vol_21": _mean_and_spread(ret_1, 21, returning)[1],
        "vol_63": _mean_and_spread(ret_1, 63, returning)[1],
        "ma_ratio_21": close / _mean_and_spread(close, 21, listed)[0] - 1,
        "ma_ratio_63": close / _mean_and_spread(close, 63, listed)[0] - 1,
        "volume_z_21": (log_volume - volume_mean) / (volume_spread + 1e-9),
    }
    for name in _CROSS_SECTIONAL_BASE:
        features[f"{name}_cs_rank"] = features[name].rank(axis=1, pct=True)
    return _long(features)


def compute_features(bars: pd.DataFrame) -> pd.DataFrame:
    """Return a (ticker, date) frame with FEATURE_COLUMNS, only the rows that have all of them.

    Everything is counted in the market's sessions, not in stored rows: a "21-day" return covers 21
    sessions for every ticker. A missing price is never filled, so a row whose exact start or end
    day is missing is left out, and averages use the days that exist
    (docs/specs/trading-calendar.md). `bars` must hold all of a market's tickers: from one ticker
    alone, a day missing for it cannot be told from a day nobody traded.

    If `bars` carries an `exchange` column, sessions and cross-sectional ranks are taken **within**
    each exchange. This is not cosmetic: ranking every ticker against every other on a date
    would compare Naspers to Apple — different currency, different session, different macro
    — and the ranks would degrade into noise without anything failing.
    """
    markets = zip(_by_session(bars, "close"), _by_session(bars, "volume"), strict=True)
    return _tidy([_market_features(close, volume) for close, volume in markets], FEATURE_COLUMNS)


def make_forward_returns(bars: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Target: the return over the market's next `horizon` sessions, per (ticker, date).

    Counted in sessions as `compute_features` counts them, so on any one date every ticker's label
    ends on the same day. A row without a close on either day drops out.
    """
    parts = [
        _long({LABEL_COLUMN: close.shift(-horizon) / close - 1})
        for close in _by_session(bars, "close")
    ]
    return _tidy(parts, [LABEL_COLUMN])


def build_training_frame(features: pd.DataFrame, targets: pd.DataFrame) -> pd.DataFrame:
    """Inner-join features and targets on (ticker, date)."""
    frame = features.merge(targets, on=["ticker", "date"], how="inner")
    return frame.sort_values(["date", "ticker"]).reset_index(drop=True)


def feature_columns_for(exchange: str | None = None) -> list[str]:
    """The columns one market trains on, defaulting to all engineered features.

    Validated rather than trusted: a name that is not an engineered column is a typo, and
    silently dropping it would train a shorter model that still fits, still scores and still
    reports a number — the failure would surface as a worse model weeks later, attributed to
    anything but a misspelling.
    """
    chosen = get_exchange(exchange).feature_columns
    if not chosen:
        return list(FEATURE_COLUMNS)
    unknown = [c for c in chosen if c not in FEATURE_COLUMNS]
    if unknown:
        raise ValueError(
            f"{get_exchange(exchange).code} names features that are not engineered: "
            f"{unknown}; known: {sorted(FEATURE_COLUMNS)}"
        )
    return list(chosen)
