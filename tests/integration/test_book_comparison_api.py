"""`GET /portfolio/books`: every figure it returns, worked out by hand from the stored days."""

import datetime as dt
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from quantpulse.api.app import create_app
from quantpulse.api.deps import engine_dep, session_dep
from quantpulse.db import PortfolioSnapshot

pytestmark = pytest.mark.integration

DAYS = [dt.date(2024, 7, 1) + dt.timedelta(days=i) for i in range(4)]
RETURNS = [0.02, -0.01, -0.03, 0.04]
TURNOVER = [0.5, 0.2, 0.0, 0.1]


def _store(session: Session, exchange: str, variant: str, returns: list[float], net: float) -> None:
    equity = 1.0
    for day, ret, turnover in zip(DAYS, returns, TURNOVER, strict=True):
        equity *= 1 + ret
        session.add(
            PortfolioSnapshot(
                date=day,
                exchange=exchange,
                variant=variant,
                equity=equity,
                daily_return=ret,
                gross_exposure=1.0,
                net_exposure=net,
                turnover=turnover,
                positions={"AAPL": 1.0},
                model_version="1",
            )
        )


@pytest.fixture
def client(db_engine: Engine) -> Iterator[TestClient]:
    with Session(db_engine) as session:
        for variant, net in (("daily", 0.0), ("horizon", 0.0), ("long_only", 1.0)):
            _store(session, "XNYS", variant, RETURNS, net)
        _store(session, "XJSE", "daily", [0.5, 0.5, 0.5, 0.5], 0.0)
        session.commit()
    app = create_app()
    app.dependency_overrides[engine_dep] = lambda: db_engine

    def _session() -> Iterator[Session]:
        with Session(db_engine) as session:
            yield session

    app.dependency_overrides[session_dep] = _session
    yield TestClient(app)


def test_every_figure_of_the_book_comparison(client: TestClient) -> None:
    books = {b["variant"]: b for b in client.get("/portfolio/books?exchange=XNYS").json()["books"]}
    assert {v: b["rebalance_days"] for v, b in books.items()} == {
        "daily": 1,
        "horizon": 21,
        "long_only": 1,
    }
    growth = 1.02 * 0.99 * 0.97 * 1.04
    mean = sum(RETURNS) / 4
    sd = (sum((r - mean) ** 2 for r in RETURNS) / 3) ** 0.5
    for variant, book in books.items():
        borrow = 0.0 if variant == "long_only" else 0.01 * 0.5 / 252
        assert book["n_days"] == 4
        assert book["total_return"] == pytest.approx(growth - 1)
        assert book["annualized_return"] == pytest.approx(growth ** (252 / 4) - 1)
        assert book["sharpe"] == pytest.approx(mean / sd * 252**0.5)
        # The peak is the first day's close; the two losing days follow it.
        assert book["max_drawdown"] == pytest.approx(0.99 * 0.97 - 1)
        assert book["mean_turnover"] == pytest.approx(0.2)
        # New York has no transaction tax, so the drag is the flat 0.1% of turnover.
        assert book["annualized_cost_drag"] == pytest.approx(0.001 * 0.2 * 252)
        before_costs = 1.0
        for ret, turnover in zip(RETURNS, TURNOVER, strict=True):
            before_costs *= 1 + ret + 0.001 * turnover + borrow
        assert book["annualized_gross_return"] == pytest.approx(before_costs ** (252 / 4) - 1)


def test_the_comparison_is_one_markets(client: TestClient) -> None:
    books = client.get("/portfolio/books?exchange=XJSE").json()["books"]
    assert [b["variant"] for b in books] == ["daily"]
    assert books[0]["n_days"] == 4
    assert books[0]["total_return"] == pytest.approx(1.5**4 - 1)
