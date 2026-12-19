"""Spec tests for transaction taxes in the books endpoint: P17.

Written from docs/specs/transaction-taxes.md alone. Each test stores three books' days for one
market in the disposable test database and reads them back through `GET /portfolio/books`. The
expected figures are worked out here from the stored rows, the spec's rate table and each book's
configuration.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from quantpulse.api.app import create_app
from quantpulse.api.deps import engine_dep, session_dep
from quantpulse.db import PortfolioSnapshot
from quantpulse.ml.metrics import annualized_return
from quantpulse.ml.portfolio import BOOKS, BookConfig

pytestmark = pytest.mark.integration

TRADING_DAYS = 252

#: The spec's rate table, (since, on_buy, on_sell), written out so no test reads it from the code.
SPEC_RATES: dict[str, list[tuple[dt.date, float, float]]] = {
    "XAMS": [(dt.date.min, 0.0, 0.0)],
    "XETR": [(dt.date.min, 0.0, 0.0)],
    "XJSE": [(dt.date.min, 0.0025, 0.0)],
    "XLON": [(dt.date.min, 0.005, 0.0)],
    "XNYS": [(dt.date.min, 0.0, 0.0)],
    "XPAR": [(dt.date.min, 0.003, 0.0), (dt.date(2025, 4, 1), 0.004, 0.0)],
    "XSWX": [(dt.date.min, 0.00075, 0.00075)],
}

#: Thirty sessions that run across Paris's change of rate on 2025-04-01.
DAYS = [d.date() for d in pd.bdate_range("2025-03-17", periods=30)]


def spec_rates(code: str, on: dt.date) -> tuple[float, float]:
    pair = (float("nan"), float("nan"))
    for since, on_buy, on_sell in SPEC_RATES[code]:
        if since <= on:
            pair = (on_buy, on_sell)
    return pair


@dataclass
class Day:
    date: dt.date
    daily_return: float
    turnover: float
    net_exposure: float


def _book_days(cfg: BookConfig, seed: int) -> list[Day]:
    """A book's stored days, each consistent with a real trade: turnover is at least half the
    change in net exposure, so the amounts bought and sold are never negative. A long-only book
    holds a net exposure of 1.0 from a first day that buys it all (turnover 0.5); a long/short
    book's net drifts around zero. The horizon book trades every fifth day and holds otherwise."""
    rng = np.random.default_rng(seed)
    days, net = [], 0.0
    for i, day in enumerate(DAYS):
        trades = i % min(cfg.rebalance_days, 5) == 0
        if not cfg.short_enabled:
            new_net = 1.0
            turnover = 0.5 if i == 0 else float(rng.uniform(0.0, 0.4))
        elif trades:
            new_net = float(rng.uniform(-0.1, 0.1))
            turnover = abs(new_net - net) / 2 + float(rng.uniform(0.0, 0.6))
        else:
            new_net, turnover = net, 0.0
        days.append(Day(day, float(rng.normal(0.0005, 0.01)), turnover, new_net))
        net = new_net
    return days


def _seed(engine: Engine, code: str) -> dict[str, list[Day]]:
    books = {cfg.variant: _book_days(cfg, seed) for seed, cfg in enumerate(BOOKS)}
    with Session(engine) as session:
        for variant, days in books.items():
            equity = 1.0
            for day in days:
                equity *= 1 + day.daily_return
                session.add(
                    PortfolioSnapshot(
                        date=day.date,
                        exchange=code,
                        variant=variant,
                        equity=equity,
                        daily_return=day.daily_return,
                        gross_exposure=1.0,
                        net_exposure=day.net_exposure,
                        turnover=day.turnover,
                        positions={},
                        model_version="1",
                    )
                )
        session.commit()
    return books


@pytest.fixture
def client(db_engine: Engine) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[engine_dep] = lambda: db_engine

    def _session() -> Iterator[Session]:
        with Session(db_engine) as session:
            yield session

    app.dependency_overrides[session_dep] = _session
    yield TestClient(app)


def _day_taxes(code: str, days: list[Day]) -> list[float]:
    """P10's tax for each stored day: delta-net is the change from the day before, 0 before the
    first."""
    taxes, prev_net = [], 0.0
    for day in days:
        on_buy, on_sell = spec_rates(code, day.date)
        delta = day.net_exposure - prev_net
        taxes.append(on_buy * (day.turnover + delta / 2) + on_sell * (day.turnover - delta / 2))
        prev_net = day.net_exposure
    return taxes


@pytest.mark.parametrize("code", sorted(SPEC_RATES))
def test_p17_the_books_endpoint_counts_the_tax_and_only_the_borrow_a_book_paid(
    db_engine: Engine, client: TestClient, code: str
) -> None:
    """P17. "For each book, `annualized_cost_drag` is 252 times the mean, over the book's stored
    days, of `cost_per_turnover x turnover` plus the day's tax. The day's tax is computed from the
    stored `turnover` and `net_exposure` as in P10. `annualized_gross_return` is the annualized
    return of each day's `daily_return` plus that day's flat charge, tax and the borrow that
    `build_book` charged it, so it is the return before every friction the book paid. A book with
    no short leg paid no borrow, so none is added back to it.\""""
    stored = _seed(db_engine, code)
    configs = {cfg.variant: cfg for cfg in BOOKS}

    response = client.get("/portfolio/books", params={"exchange": code})
    assert response.status_code == 200, response.text
    books = {b["variant"]: b for b in response.json()["books"]}
    assert set(books) == set(stored)

    for variant, days in stored.items():
        cfg = configs[variant]
        taxes = _day_taxes(code, days)
        flat = [cfg.cost_per_turnover * d.turnover for d in days]
        borrow = cfg.borrow_rate * cfg.side_weight / TRADING_DAYS if cfg.short_enabled else 0.0
        drag = TRADING_DAYS * float(np.mean([f + t for f, t in zip(flat, taxes, strict=True)]))
        gross = pd.Series(
            [d.daily_return + f + t + borrow for d, f, t in zip(days, flat, taxes, strict=True)]
        )
        book = books[variant]
        assert book["annualized_cost_drag"] == pytest.approx(drag, rel=1e-9, abs=1e-12), (
            f"P17: {code} {variant} cost drag"
        )
        assert book["annualized_gross_return"] == pytest.approx(
            annualized_return(gross, TRADING_DAYS), rel=1e-9, abs=1e-12
        ), f"P17: {code} {variant} gross return"
