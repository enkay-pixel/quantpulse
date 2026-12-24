"""Markets with known prices and books, put through the real dbt build, for the spec tests of
docs/specs/index-return-days.md.

`Market` holds everything stored about one exchange. Its methods restate the spec's Terms on that
input and nothing else, so they say what the marts should hold without reading how the models get
there. `build` stores up to seven markets, one per exchange, runs dbt, and reads the marts and the
endpoints back into memory, so that no test depends on what a later one leaves in the database.
"""

import datetime as dt
import math
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, insert, text
from sqlalchemy.orm import Session

from quantpulse.api.app import create_app
from quantpulse.api.deps import engine_dep, session_dep
from quantpulse.db import ModelRun, PortfolioSnapshot, Price, UniverseMember
from quantpulse.db.models import Base

# "The exchange's ticker in the `benchmarks` var."
BENCHMARKS: dict[str, str] = yaml.safe_load(
    (Path(__file__).parents[2] / "transform" / "dbt_project.yml").read_text()
)["vars"]["benchmarks"]
MARKETS = tuple(BENCHMARKS)

# P6: "The 0.04 is the `risk_free_rate` var."
RISK_FREE = 0.04

# The two marts and the one they are read against. The whole project takes four times as long.
MARTS = "+fct_portfolio_daily +fct_portfolio_vs_benchmark +fct_alpha_beta"


def weekdays(start: str, periods: int) -> list[dt.date]:
    return [d.date() for d in pd.bdate_range(start, periods=periods)]


@dataclass(frozen=True)
class Market:
    """One exchange: its index's closes, the days its other tickers have a bar, and its book."""

    index: Mapping[dt.date, float | None]
    book: Mapping[dt.date, float]  # book day -> the book's daily return
    others: Collection[dt.date] = ()  # days a listed stock has a bar
    delisted: Collection[dt.date] = ()  # days an inactive ticker has a bar
    scored_by: Mapping[dt.date, str] = field(default_factory=dict)  # "1" where not given
    promoted: Mapping[str, dt.date] = field(default_factory=dict)  # model version -> date

    def market_dates(self) -> list[dt.date]:
        """The dates on which `stg_prices` has at least one bar for it."""
        return sorted({*self.index, *self.others, *self.delisted})

    def end_date(self, day: dt.date) -> dt.date:
        """The exchange's first market date after a book day."""
        return min(d for d in self.market_dates() if d > day)

    def close(self, day: dt.date) -> float | None:
        """The index close, where a null or zero one counts as missing."""
        return self.index.get(day) or None

    def rows(self) -> list[dt.date]:
        """P3: the book days on which the index has a close on both the day and its end date."""
        return [d for d in sorted(self.book) if self.close(d) and self.close(self.end_date(d))]

    def index_return(self, day: dt.date) -> float:
        """P1, for a day that has a row."""
        start, end = self.close(day), self.close(self.end_date(day))
        assert start and end, f"{day} has no index return"
        return end / start - 1

    def equity(self) -> dict[dt.date, float]:
        days = sorted(self.book)
        return dict(zip(days, np.cumprod([1 + self.book[d] for d in days]).tolist(), strict=True))


def in_phases(days: Sequence[dt.date], sizes: Sequence[int]) -> dict[str, Any]:
    """`scored_by` and `promoted` that make `days` a replay, a live and a backfilled phase.

    Model 1 is promoted on the first live day. Model 2 scores the rest and is promoted after them.
    """
    replay, live, backfilled = sizes
    assert len(days) == replay + live + backfilled
    return {
        "scored_by": dict.fromkeys(days[replay + live :], "2"),
        "promoted": {"1": days[replay], "2": days[-1] + dt.timedelta(days=1)},
    }


PHASES = ("replay", "live", "backfilled")


@dataclass(frozen=True)
class Built:
    """One market as the marts and the endpoints give it."""

    market: Market
    daily: dict[dt.date, dict[str, Any]]  # fct_portfolio_daily by date
    comparison: list[dict[str, Any]]  # in date order
    decomposition: list[dict[str, Any]]
    curve: dict[str, Any]  # GET /portfolio/equity-curve
    alpha_beta: dict[str, Any]  # GET /portfolio/alpha-beta

    def row(self, day: dt.date) -> dict[str, Any]:
        (row,) = [r for r in self.comparison if r["date"] == day]
        return row

    def fit(self, phase: str) -> dict[str, Any]:
        (row,) = [r for r in self.decomposition if r["phase"] == phase]
        return row

    def row_days(self, phase: str) -> list[dt.date]:
        """The days of a phase that the comparison should have a row for."""
        return [d for d in self.market.rows() if self.daily[d]["phase"] == phase]


World = dict[str, Built]


def store(engine: Engine, markets: Mapping[str, Market]) -> None:
    """Replace every stored row with these markets. The marts stay as the last build left them."""
    universe: list[dict[str, Any]] = []
    prices: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    for exchange, market in markets.items():
        tickers: list[tuple[str, str, bool, Mapping[dt.date, float | None]]] = [
            (BENCHMARKS[exchange], "etf", True, market.index),
            (f"{exchange}.STOCK", "stock", True, dict.fromkeys(market.others, 7.0)),
            (f"{exchange}.GONE", "stock", False, dict.fromkeys(market.delisted, 3.0)),
        ]
        for ticker, asset_type, active, closes in tickers:
            universe.append(
                {
                    "ticker": ticker,
                    "asset_type": asset_type,
                    "exchange": exchange,
                    "active": active,
                }
            )
            for day, close in closes.items():
                bar = close or 1.0
                prices.append(
                    {
                        "ticker": ticker,
                        "date": day,
                        "open": bar,
                        "high": bar,
                        "low": bar,
                        "close": close,
                        "volume": 1,
                        "source": "yfinance",
                    }
                )
        equity = market.equity()
        for day, daily_return in market.book.items():
            snapshots.append(
                {
                    "date": day,
                    "exchange": exchange,
                    "variant": "daily",
                    "equity": equity[day],
                    "daily_return": daily_return,
                    "gross_exposure": 1.0,
                    "net_exposure": 0.0,
                    "turnover": 0.1,
                    "positions": {},
                    "model_version": market.scored_by.get(day, "1"),
                }
            )
        for version, day in market.promoted.items():
            runs.append(
                {
                    "run_type": "train",
                    "exchange": exchange,
                    "model_version": version,
                    "metrics": {},
                    "decision": "promoted",
                    "created_at": dt.datetime.combine(day, dt.time(9), tzinfo=dt.UTC),
                }
            )
    with engine.begin() as conn:
        _truncate(conn)
        for model, rows in (
            (UniverseMember, universe),
            (Price, prices),
            (PortfolioSnapshot, snapshots),
            (ModelRun, runs),
        ):
            if rows:
                conn.execute(insert(model), rows)


def _truncate(conn: Connection) -> None:
    tables = ", ".join(Base.metadata.tables)
    conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


def clear(engine: Engine) -> None:
    """No rows and no marts, which is how the other integration tests expect to start."""
    with engine.begin() as conn:
        _truncate(conn)
        conn.execute(text("DROP SCHEMA IF EXISTS analytics CASCADE"))


def client(engine: Engine) -> TestClient:
    app = create_app()

    def _session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[engine_dep] = lambda: engine
    app.dependency_overrides[session_dep] = _session
    return TestClient(app)


def get(api: TestClient, path: str, exchange: str) -> dict[str, Any]:
    response = api.get(path, params={"exchange": exchange})
    assert response.status_code == 200, f"{path} for {exchange}: {response.text}"
    body: dict[str, Any] = response.json()
    return body


def read(engine: Engine, markets: Mapping[str, Market]) -> World:
    api = client(engine)
    with engine.connect() as conn:
        daily, comparison, decomposition = (
            [
                dict(row)
                for row in conn.execute(
                    text(f"SELECT * FROM analytics.{mart} ORDER BY exchange, {key}")
                ).mappings()
            ]
            for mart, key in (
                ("fct_portfolio_daily", "date"),
                ("fct_portfolio_vs_benchmark", "date"),
                ("fct_alpha_beta", "phase"),
            )
        )
    return {
        exchange: Built(
            market=market,
            daily={r["date"]: r for r in daily if r["exchange"] == exchange},
            comparison=[r for r in comparison if r["exchange"] == exchange],
            decomposition=[r for r in decomposition if r["exchange"] == exchange],
            curve=get(api, "/portfolio/equity-curve", exchange),
            alpha_beta=get(api, "/portfolio/alpha-beta", exchange),
        )
        for exchange, market in markets.items()
    }


def build(
    engine: Engine,
    dbt_build: Callable[..., None],
    markets: Mapping[str, Market],
    select: str | None = MARTS,
    command: str = "build",
) -> World:
    """Store these markets, run dbt over them, and read the result."""
    store(engine, markets)
    dbt_build(engine.url.render_as_string(hide_password=False), select, command)
    return read(engine, markets)


@dataclass(frozen=True)
class Fit:
    """What a least-squares line of the book's return on the index's says, worked out here."""

    alpha_annualized: float
    standard_error: float
    t: float


def least_squares(book: Sequence[float], index: Sequence[float]) -> Fit:
    """The textbook line through the two excess returns, from its own residuals.

    The model gets what is left over as `Syy - Sxy^2 / Sxx`. Adding up the squared distances from
    the line instead is the same number by another route.
    """
    y = np.asarray(book) - RISK_FREE / 252
    x = np.asarray(index) - RISK_FREE / 252
    n, sxx = len(x), float(np.sum((x - x.mean()) ** 2))
    b = float(np.sum((x - x.mean()) * (y - y.mean()))) / sxx
    a = float(y.mean() - b * x.mean())
    left_over = float(np.sum((y - a - b * x) ** 2))
    error = math.sqrt(left_over / (n - 2) * (1 / n + float(x.mean()) ** 2 / sxx))
    return Fit(alpha_annualized=a * 252, standard_error=error * 252, t=a / error)
