"""The paper books' documented numbers and day-by-day rules, each worked out by hand.

`test_portfolio.py` checks how the books compare with each other. These check the figures the docs
state: the horizon book trades every 21 days, a trade costs 0.1% of what it turns over, and shorts
pay 1% a year. A book run on any other number still compares neatly with its siblings.
"""

import datetime as dt
from collections.abc import Sequence

import numpy as np
import pandas as pd
import pytest

from quantpulse.ml.portfolio import BookConfig, books_for, build_book

DAYS = [d.date() for d in pd.bdate_range("2024-01-01", periods=66)]
NAMES = [f"T{i}" for i in range(10)]  # New York's 20% takes two names a side
#: The days each book trades. The last day has no next close, so it is never booked.
TRADED: dict[str, Sequence[int]] = {
    "daily": range(len(DAYS) - 1),
    "horizon": (0, 21, 42, 63),
    "long_only": range(len(DAYS) - 1),
}


def _prices(moves: dict[tuple[dt.date, str], float] | None = None) -> pd.DataFrame:
    """Every name at 100 throughout, unless `moves` gives its close on a day (None: no bar)."""
    rows = []
    for day in DAYS:
        for name in NAMES:
            close = (moves or {}).get((day, name), 100.0)
            if close is not None:
                rows.append({"ticker": name, "date": day, "close": close})
    return pd.DataFrame(rows)


def _scores(days: list[dt.date] = DAYS, version: str = "1", shift: bool = True) -> pd.DataFrame:
    """Ten different scores a day. With `shift`, every name's rank moves on by one each day, so a
    book that re-forms has something to trade."""
    rows = []
    for day in days:
        step = DAYS.index(day) if shift else 0
        for i, name in enumerate(NAMES):
            score = float((i + step) % len(NAMES))
            rows.append({"ticker": name, "date": day, "model_version": version, "score": score})
    return pd.DataFrame(rows)


def _book(variant: str) -> BookConfig:
    return next(b for b in books_for("XNYS") if b.variant == variant)


def test_the_horizon_book_trades_every_21_days() -> None:
    """The model forecasts 21 trading days ahead, and this book holds for as long."""
    rows = build_book(_scores(), _prices(), _book("horizon"))
    traded = [DAYS.index(r["date"]) for r in rows if r["turnover"]]  # type: ignore[arg-type]
    assert traded == [0, 21, 42, 63]


def test_the_daily_books_trade_every_day() -> None:
    for variant in ("daily", "long_only"):
        rows = build_book(_scores(), _prices(), _book(variant))
        assert len(rows) == len(DAYS) - 1
        assert all(r["turnover"] for r in rows), variant


@pytest.mark.parametrize(
    ("variant", "borrow"),
    [("daily", 0.01 * 0.5 / 252), ("horizon", 0.01 * 0.5 / 252), ("long_only", 0.0)],
)
def test_with_flat_prices_a_book_loses_exactly_its_costs(variant: str, borrow: float) -> None:
    """0.1% of what is turned over, and 1% a year on the half of the book sold short. New York
    levies no transaction tax and prices never move, so nothing else can reach the return.

    Every trade turns over 0.5. The first one buys and sells 1.0 in all, from cash. After that the
    ranks have moved on by one (21 days on as well, with ten names): one long gives way to another,
    and in the long/short books the old long becomes a short in place of an old short. That is 1.0
    again, and turnover counts it one way."""
    rows = build_book(_scores(), _prices(), _book(variant))
    assert len(rows) == len(DAYS) - 1
    for i, row in enumerate(rows):
        turnover = 0.5 if i in TRADED[variant] else 0.0
        assert row["turnover"] == pytest.approx(turnover), row["date"]
        expected = -0.001 * turnover - borrow
        assert row["daily_return"] == pytest.approx(expected, abs=1e-12), row["date"]


def test_a_held_name_without_a_close_adds_nothing_and_the_day_stays() -> None:
    """docs/specs/transaction-taxes.md, P11: "a ticker without a close on either date adds
    nothing". T9 and T8 are the longs, T0 and T1 the shorts, a quarter each. T9 has no bar on the
    second day and is 10% higher on the third, so it adds nothing to either day's return."""
    day, following, third = DAYS[4], DAYS[5], DAYS[6]
    moves = {
        (following, "T9"): None,
        (following, "T8"): 104.0,
        (following, "T0"): 98.0,
        (following, "T1"): 101.0,
        (third, "T9"): 110.0,
        (third, "T8"): 104.0,
        (third, "T0"): 98.0,
        (third, "T1"): 101.0,
    }
    costless = BookConfig(variant="daily", rebalance_days=1, cost_per_turnover=0.0, borrow_rate=0.0)
    rows = build_book(_scores(shift=False), _prices(moves), costless)  # type: ignore[arg-type]
    by_day = {r["date"]: r for r in rows}
    assert by_day[day]["daily_return"] == pytest.approx(0.25 * (0.04 + 0.02 - 0.01))
    assert by_day[following]["daily_return"] == pytest.approx(0.0, abs=1e-12)
    assert np.isfinite([r["equity"] for r in rows]).all()  # type: ignore[arg-type]


@pytest.mark.parametrize("variant", ["daily", "horizon", "long_only"])
def test_a_day_the_book_trades_carries_the_version_that_scored_it(variant: str) -> None:
    """Glossary, `model_version`: "Which trained model made the forecast". On a day the horizon
    book only holds, no document says whether that is the model that scored the day or the one that
    chose the positions, so those days are left out."""
    preds = pd.concat([_scores(DAYS[:30], "7"), _scores(DAYS[30:], "8")])
    rows = build_book(preds, _prices(), _book(variant))
    got = {r["date"]: r["model_version"] for r in rows}
    for i in TRADED[variant]:
        assert got[DAYS[i]] == ("7" if i < 30 else "8"), DAYS[i]


def _no_prices(preds: pd.DataFrame, prices: pd.DataFrame, day: dt.date) -> tuple:
    return preds, prices[prices["date"] != day]


def _no_scores(preds: pd.DataFrame, prices: pd.DataFrame, day: dt.date) -> tuple:
    return preds.assign(score=preds["score"].where(preds["date"] != day)), prices


def _no_held_name_priced(preds: pd.DataFrame, prices: pd.DataFrame, day: dt.date) -> tuple:
    """Only T5 has a bar that day, and it ranks in the middle on that day and the one before."""
    return preds, prices[(prices["date"] != day) | (prices["ticker"] == "T5")]


@pytest.mark.parametrize("hole", [_no_prices, _no_scores, _no_held_name_priced])
def test_a_day_that_cannot_be_booked_does_not_end_the_book(hole) -> None:  # type: ignore[no-untyped-def]
    preds, prices = hole(_scores(), _prices(), DAYS[10])
    rows = build_book(preds, prices, _book("daily"))
    after = [r["date"] for r in rows if r["date"] > DAYS[10]]  # type: ignore[operator]
    assert after == DAYS[11:-1]
