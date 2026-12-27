"""The stored books' rules that only a database can show: which predictions and prices a market's
book is built from, that the three books are three, and what a rerun replaces.

`test_portfolio_rebuild.py` counts the rows. A book built from the wrong rows has the same count.
"""

import datetime as dt
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from quantpulse.data.ingest import BAR_COLUMNS, upsert_prices
from quantpulse.data.universe import UniverseEntry, sync_universe
from quantpulse.db import Prediction
from quantpulse.features.engineering import FEATURE_COLUMNS, FEATURE_VERSION
from quantpulse.features.store import store_features
from quantpulse.ml import registry
from quantpulse.ml.portfolio import rebuild_portfolio, score_history

pytestmark = pytest.mark.integration

DAYS = [d.date() for d in pd.bdate_range("2024-01-01", periods=30)]
US = [f"US{i}" for i in range(10)]  # New York takes 20%: two names a side
ZA = [f"ZA{i}.JO" for i in range(10)]  # Johannesburg takes 35%: four names a side
#: Weekday bars only New York has, as on a South African holiday.
US_ONLY = DAYS[12]


def _members(engine: Engine) -> None:
    with Session(engine) as session:
        sync_universe(
            session,
            [UniverseEntry(t, "stock") for t in US]
            + [UniverseEntry(t, "stock", exchange="XJSE") for t in ZA],
        )
        session.commit()


def _flat_prices(engine: Engine, close: float = 100.0) -> None:
    rows = [
        [t, day, close, close, close, close, 1000, "yfinance"]
        for day in DAYS
        for t in US + ZA
        if not (day == US_ONLY and t in ZA)
    ]
    with Session(engine) as session:
        upsert_prices(session, pd.DataFrame(rows, columns=BAR_COLUMNS))
        session.commit()


def _predict(
    engine: Engine, tickers: list[str], version: str, best: int = 0, days: list[dt.date] = DAYS
) -> None:
    """Score `tickers` so that rank starts at name number `best` and moves on by one a day."""
    with Session(engine) as session:
        for step, day in enumerate(days):
            for i, t in enumerate(tickers):
                score = -float((i - best - step) % len(tickers))
                session.add(Prediction(ticker=t, date=day, model_version=version, score=score))
        session.commit()


def _rebuild(engine: Engine, exchange: str) -> None:
    with Session(engine) as session:
        rebuild_portfolio(engine, session, exchange=exchange)
        session.commit()


def _stored(engine: Engine, exchange: str) -> pd.DataFrame:
    return pd.read_sql(
        text(
            "SELECT date, variant, equity, daily_return, gross_exposure, net_exposure, turnover, "
            "positions, model_version FROM portfolio_snapshots WHERE exchange = :ex "
            "ORDER BY variant, date"
        ),
        engine,
        params={"ex": exchange},
    )


def _sides(row: pd.Series) -> tuple[set[str], set[str]]:
    held = row["positions"]
    return {t for t, w in held.items() if w > 0}, {t for t, w in held.items() if w < 0}


@pytest.fixture
def market(db_engine: Engine) -> Engine:
    _members(db_engine)
    _flat_prices(db_engine)
    return db_engine


def test_the_newest_version_of_a_day_is_the_one_held(market: Engine) -> None:
    """Two versions scored every day and rank the names in opposite order."""
    _predict(market, US, "1", best=0, days=DAYS[:5])
    _predict(market, US, "2", best=5, days=DAYS[:5])
    _rebuild(market, "XNYS")
    daily = _stored(market, "XNYS").query("variant == 'daily'")
    assert set(daily["model_version"]) == {"2"}
    longs, shorts = _sides(daily.iloc[0])
    assert longs == {"US5", "US6"}
    assert shorts == {"US3", "US4"}


def test_a_markets_books_hold_only_its_own_names_and_days(market: Engine) -> None:
    """Both markets are scored and priced. A book across the two would mix rand with dollars."""
    _predict(market, US, "1")
    _predict(market, ZA, "1", days=[d for d in DAYS if d != US_ONLY])
    for exchange, names in (("XNYS", US), ("XJSE", ZA)):
        _rebuild(market, exchange)
        book = _stored(market, exchange)
        held = {t for positions in book["positions"] for t in positions}
        assert held and held <= set(names), exchange
    assert US_ONLY in set(_stored(market, "XNYS")["date"])
    assert US_ONLY not in set(_stored(market, "XJSE")["date"])


def test_another_markets_trading_day_does_not_break_a_books_returns(market: Engine) -> None:
    """New York trades on a Johannesburg holiday. Read into the Johannesburg book, that date would
    be a day without a close, and the day before it would lose its return."""
    _predict(market, ZA, "1", days=[d for d in DAYS if d != US_ONLY])
    _rebuild(market, "XJSE")
    stored = set(_stored(market, "XJSE").query("variant == 'daily'")["date"])
    assert stored == {d for d in DAYS if d != US_ONLY} - {DAYS[-1]}


def test_the_three_books_are_built_three_ways_at_the_markets_own_width_and_tax(
    market: Engine,
) -> None:
    """Johannesburg: four names a side, and 0.25% of every purchase goes to the taxman."""
    _predict(market, ZA, "1", days=[d for d in DAYS if d != US_ONLY])
    _rebuild(market, "XJSE")
    book = _stored(market, "XJSE")
    trail = {variant: rows.reset_index(drop=True) for variant, rows in book.groupby("variant")}
    assert set(trail) == {"daily", "horizon", "long_only"}

    for variant, (n_long, n_short) in {
        "daily": (4, 4),
        "horizon": (4, 4),
        "long_only": (4, 0),
    }.items():
        longs, shorts = _sides(trail[variant].iloc[0])
        assert (len(longs), len(shorts)) == (n_long, n_short), variant

    def traded(variant: str) -> list[int]:
        return trail[variant].index[trail[variant]["turnover"] > 0].tolist()

    assert traded("daily") == traded("long_only") == list(range(len(trail["daily"])))
    assert traded("horizon") == [0, 21]

    # Day one, prices flat, from cash. Long/short buys 0.5 and sells 0.5 (turnover 0.5);
    # long-only buys 1.0 and sells nothing (turnover 0.5) and borrows nothing.
    borrow = 0.01 * 0.5 / 252
    for variant, bought, fee in (
        ("daily", 0.5, borrow),
        ("horizon", 0.5, borrow),
        ("long_only", 1.0, 0.0),
    ):
        cost = 0.001 * 0.5 + 0.0025 * bought + fee
        assert trail[variant]["daily_return"].iloc[0] == pytest.approx(-cost, abs=1e-12), variant


def test_a_rerun_replaces_every_column_of_a_day(market: Engine) -> None:
    """The nightly rebuild recomputes the whole trail, so a day whose inputs changed must end up as
    if it had never been built before."""
    _predict(market, US, "1", best=0)
    _rebuild(market, "XNYS")
    before = _stored(market, "XNYS")

    _predict(market, US, "2", best=3, days=DAYS[:20])
    rng = np.random.default_rng(3)
    with market.begin() as conn:
        for day in DAYS:
            for t in US:
                conn.execute(
                    text("UPDATE prices SET close = :c WHERE ticker = :t AND date = :d"),
                    {"c": 100 + float(rng.normal()), "t": t, "d": day},
                )
    _rebuild(market, "XNYS")
    rerun = _stored(market, "XNYS")
    with market.begin() as conn:
        conn.execute(text("TRUNCATE portfolio_snapshots"))
    _rebuild(market, "XNYS")
    pd.testing.assert_frame_equal(rerun, _stored(market, "XNYS"))
    for column in ("equity", "daily_return", "turnover", "positions", "model_version"):
        assert (before[column] != rerun[column]).any(), f"{column} never changed, so proves nothing"


class _Champion:
    """A stand-in model whose score is a known multiple of one feature."""

    def __init__(self, factor: float) -> None:
        self.factor = factor


def test_a_replay_stores_the_asked_markets_champion_and_its_scores(
    db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _members(db_engine)
    feature = FEATURE_COLUMNS[0]
    rows = [
        {"ticker": t, "date": day, **dict.fromkeys(FEATURE_COLUMNS, 0.5), feature: float(i + 1)}
        for day in DAYS[:3]
        for i, t in enumerate(US + ZA)
    ]
    with Session(db_engine) as session:
        store_features(session, pd.DataFrame(rows), FEATURE_VERSION)
        session.commit()

    champions = {"XNYS": (_Champion(2.0), "12"), "XJSE": (_Champion(3.0), "4")}

    def load_champion(exchange: str) -> tuple[_Champion, SimpleNamespace]:
        model, version = champions[exchange]
        return model, SimpleNamespace(version=version)

    monkeypatch.setattr(registry, "load_champion", load_champion)
    monkeypatch.setattr(
        registry, "predict_with", lambda model, frame: model.factor * frame[feature].to_numpy()
    )
    with Session(db_engine) as session:
        assert score_history(db_engine, session, exchange="XJSE") == 3 * len(ZA)
        session.commit()

    got = pd.read_sql("SELECT ticker, date, model_version, score FROM predictions", db_engine)
    assert set(got["model_version"]) == {"4"}
    assert set(got["date"]) == set(DAYS[:3])
    want = {t: 3.0 * (len(US) + i + 1) for i, t in enumerate(ZA)}
    assert got.groupby("ticker")["score"].agg(["min", "max"]).to_dict("index") == {
        t: {"min": s, "max": s} for t, s in want.items()
    }
