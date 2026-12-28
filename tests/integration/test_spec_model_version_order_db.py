"""Spec tests for docs/specs/model-version-order.md: the newest version is the highest number.

`test_pN_...` tests property PN through the readers the spec names. Two kinds share the work:

- The `@given` tests draw a market's scores: four days, twelve stocks, and for each stock-day the
  versions that scored it. What a reader should give is worked out here from the stored rows and
  the spec's Terms, or by reading the same market with only the rows that count.
- The others take one example or one edge that the spec names, with its figures written out.

The last test is about a number the spec doesn't state, and names its own source.

`scripts/check-daily-pipeline.sh` is a reader too. The spec has it checked by hand.
"""

import contextlib
import datetime as dt
import io
import logging
import math
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from index_return_world import clear, client
from sqlalchemy import Engine, create_engine, insert, text
from sqlalchemy.orm import Session

from quantpulse.cli import main
from quantpulse.data.calendar import EXCHANGES
from quantpulse.db import (
    ModelRun,
    OptionQuote,
    PortfolioSnapshot,
    Prediction,
    Price,
    UniverseMember,
)
from quantpulse.ml.portfolio import rebuild_portfolio
from quantpulse.monitoring.status import market_status

pytestmark = pytest.mark.integration

US = [f"US{i:02d}" for i in range(12)]
ZA = [f"ZA{i:02d}.JO" for i in range(12)]
SESSIONS = [d.date() for d in pd.bdate_range("2024-01-01", periods=70)]
#: `quantpulse sensitivity` trades on a month's first scored day, so on three of these four.
FRIDAY = dt.date(2024, 3, 1)
MONDAY = dt.date(2024, 3, 4)
SCORED = [SESSIONS[0], SESSIONS[1], dt.date(2024, 2, 1), FRIDAY]
#: What the paper book holds when `GET /portfolio/positions` is read.
HELD = {"US00": 0.25, "US01": 0.25, "US10": -0.25, "US11": -0.25}
#: The stocks whose briefs are read: alphabetically first, middle and last.
BRIEFS = ("US00", "US05", "US11")

#: Versions that a text sort puts in the wrong order. The spec's examples (E1, E2) come first.
MISSORTED = [("9", "10"), ("3", "27"), ("2", "9", "10"), ("2", "11"), ("99", "100")]


class Score(NamedTuple):
    ticker: str
    date: dt.date
    version: str
    score: float


Scores = Sequence[Score]


def newest(scores: Scores) -> dict[tuple[str, dt.date], Score]:
    """The Terms: for each stock-day, the score of the highest version, as whole numbers."""
    best: dict[tuple[str, dt.date], Score] = {}
    for s in scores:
        key = (s.ticker, s.date)
        if key not in best or int(s.version) > int(best[key].version):
            best[key] = s
    return best


def highest(scores: Scores, day: dt.date) -> str:
    """The newest version among all of a day's scores."""
    return str(max(int(s.version) for s in scores if s.date == day))


def ranked(scores: Scores, day: dt.date) -> list[tuple[str, float]]:
    """P3's list: the stocks the day's newest version scored, strongest first."""
    version = highest(scores, day)
    rows = [(s.ticker, s.score) for s in scores if s.date == day and s.version == version]
    return sorted(rows, key=lambda row: -row[1])


def everyone(day: dt.date, version: str, best: int = 0, tickers: Sequence[str] = US) -> list[Score]:
    """One version's scores for a whole market, strongest for name number `best` and then on down
    the list, so that two versions with a different `best` disagree about every stock."""
    n = len(tickers)
    return [Score(t, day, version, 0.05 - ((i - best) % n) / 100) for i, t in enumerate(tickers)]


@dataclass
class Readers:
    """The spec's eight Python readers, over one test database."""

    engine: Engine
    api: TestClient

    def store(self, scores: Scores, runs: Sequence[dict[str, Any]] = ()) -> None:
        """Replace every score. Rows go in, and are dated, in the order given."""
        first = dt.datetime(2024, 1, 1, tzinfo=dt.UTC)
        rows = [
            {
                "ticker": s.ticker,
                "date": s.date,
                "model_version": s.version,
                "score": s.score,
                "created_at": first + dt.timedelta(minutes=i),
            }
            for i, s in enumerate(scores)
        ]
        with self.engine.begin() as conn:
            conn.execute(text("TRUNCATE predictions, model_runs, portfolio_snapshots"))
            conn.execute(insert(Prediction), rows)
            if runs:
                conn.execute(insert(ModelRun), list(runs))

    def get(self, path: str) -> Any:
        response = self.api.get(path)
        assert response.status_code == 200, f"{path}: {response.status_code} {response.text}"
        return response.json()

    # --- one method per reader, each giving everything that reader says -----------------------

    def books(self, exchange: str = "XNYS") -> list[dict[str, Any]]:
        """The stored books after a rebuild. A day the horizon book only holds has no version
        here, because the spec leaves that one open."""
        with self.engine.begin() as conn:
            conn.execute(text("TRUNCATE portfolio_snapshots"))
        with Session(self.engine) as session:
            rebuild_portfolio(self.engine, session, exchange=exchange)
            session.commit()
        rows = self.snapshots()
        for i, row in enumerate(r for r in rows if r["variant"] == "horizon"):
            if i % 21:  # the horizon book trades every 21 days
                del row["model_version"]
        return rows

    def snapshots(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT exchange, variant, date, equity, daily_return, gross_exposure, "
                    "net_exposure, turnover, positions, model_version FROM portfolio_snapshots "
                    "ORDER BY exchange, variant, date"
                )
            )
            return [dict(r) for r in rows.mappings()]

    def history(self) -> dict[str, list[dict[str, Any]]]:
        return {t: self.get(f"/signals/history/{t}")["points"] for t in US}

    def idea(self) -> dict[str, Any]:
        return self.get("/options/US00/idea")

    def positions(self) -> dict[str, Any]:
        self.hold()
        return self.get("/portfolio/positions?exchange=XNYS")

    def sensitivity(self) -> str:
        return printed("sensitivity")

    def latest(self) -> dict[str, Any]:
        return self.get("/predictions/latest?exchange=XNYS")

    def brief(self) -> dict[str, Any]:
        self.hold()
        return {t: self.get(f"/research/brief/{t}") for t in BRIEFS}

    def status(self) -> tuple[dt.date | None, str | None]:
        now = market_status(self.engine, "XNYS")
        return now.predictions, now.predictions_version

    def hold(self) -> None:
        """Give New York a book that owes nothing to the scores."""
        with self.engine.begin() as conn:
            conn.execute(text("TRUNCATE portfolio_snapshots"))
            conn.execute(
                insert(PortfolioSnapshot),
                {
                    "date": FRIDAY,
                    "exchange": "XNYS",
                    "variant": "daily",
                    "equity": 1.0,
                    "daily_return": 0.0,
                    "gross_exposure": 1.0,
                    "net_exposure": 0.0,
                    "turnover": 0.0,
                    "positions": HELD,
                    "model_version": "1",
                },
            )


#: The readers by the name of their method.
PER_STOCK = ["books", "history", "idea", "positions", "sensitivity"]
PER_MARKET = ["latest", "brief", "status"]
READERS = PER_STOCK + PER_MARKET


def printed(*argv: str) -> str:
    """What a `quantpulse` command says, whether it prints or logs it."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    log = logging.getLogger("quantpulse")
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with contextlib.redirect_stdout(out):
            main(list(argv))
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    return out.getvalue()


def model_rank(brief: dict[str, Any]) -> tuple[int, int] | None:
    """The stock's place and how many the model ranked, or None when the brief has no rank."""
    for fact in brief["facts"]:
        if fact["fact"] == "The model's rank today":
            place = re.match(r"(\d+) of (\d+)\b", fact["value"])
            assert place, fact
            return int(place[1]), int(place[2])
    return None


def assert_follows(positions: dict[str, float], scores: dict[str, float]) -> None:
    """The book owns the stocks with the highest of these scores and is short the lowest."""
    longs = {t for t, w in positions.items() if w > 0}
    shorts = {t for t, w in positions.items() if w < 0}
    assert longs, "the book owns nothing"
    assert min(scores[t] for t in longs) > max(s for t, s in scores.items() if t not in longs)
    if shorts:
        assert max(scores[t] for t in shorts) < min(s for t, s in scores.items() if t not in shorts)


# --- The database ----------------------------------------------------------------------------


def _seed(engine: Engine) -> None:
    """Two markets with prices, and option quotes on one stock."""
    rng = np.random.default_rng(7)
    prices = [
        {
            "ticker": ticker,
            "date": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000,
            "source": "yfinance",
        }
        for ticker in US + ZA
        for day, close in zip(
            SESSIONS,
            (100 * np.cumprod(1 + rng.normal(0, 0.02, len(SESSIONS)))).tolist(),
            strict=True,
        )
    ]
    quotes = [
        {
            "snapshot_date": FRIDAY,
            "ticker": "US00",
            "expiry": FRIDAY + dt.timedelta(days=28),
            "strike": strike,
            "option_type": kind,
            "underlying_close": 100.0,
            "bid": price - 0.05,
            "ask": price + 0.05,
            "last_price": price,
            "volume": 10,
            "open_interest": 100,
            "implied_volatility": 0.3,
            "in_the_money": False,
            "theo_value": price,
            "delta": 0.5 if kind == "call" else -0.5,
            "gamma": 0.03,
            "theta": -0.04,
            "vega": 0.11,
        }
        for kind, chain in (
            ("call", {90.0: 12.0, 100.0: 5.0, 110.0: 1.5}),
            ("put", {90.0: 1.5, 100.0: 5.0, 110.0: 12.0}),
        )
        for strike, price in chain.items()
    ]
    with engine.begin() as conn:
        conn.execute(
            insert(UniverseMember),
            [
                {"ticker": t, "asset_type": "stock", "exchange": exchange, "active": True}
                for exchange, tickers in (("XNYS", US), ("XJSE", ZA))
                for t in tickers
            ],
        )
        conn.execute(insert(Price), prices)
        conn.execute(insert(OptionQuote), quotes)


@pytest.fixture(scope="module")
def readers(test_db_url: str, dbt_build: Callable[..., None]) -> Iterator[Readers]:
    """Built once. `stg_predictions` is a view, so it follows the scores each test stores."""
    engine = create_engine(test_db_url)
    clear(engine)
    try:
        _seed(engine)
        dbt_build(test_db_url, "stg_predictions +fct_track_record +fct_alpha_beta")
        yield Readers(engine, client(engine))
    finally:
        clear(engine)
        engine.dispose()


# --- Markets drawn at random -----------------------------------------------------------------


@st.composite
def markets(draw: st.DrawFn, mixed: bool = True) -> list[Score]:
    """New York's scores on four days. Each stock-day has one to three versions, except up to two
    stock-days before the newest day that have none. No two scores of a day are equal, because
    the spec leaves their order open. Without `mixed`, a day's newest version scored every stock
    that anyone scored that day."""
    pool = draw(
        st.sampled_from(MISSORTED).map(list)
        | st.lists(st.integers(1, 150).map(str), min_size=2, max_size=3, unique=True)
    )
    unscored = draw(
        st.sets(st.tuples(st.sampled_from(US[2:10]), st.sampled_from(SCORED[:-1])), max_size=2)
    )
    rng = np.random.default_rng(draw(st.integers(0, 2**32 - 1)))
    scores = []
    for day in SCORED:
        top = draw(st.sampled_from(pool))
        usable = pool if mixed else [v for v in pool if int(v) <= int(top)]
        values = iter(((rng.permutation(len(US) * len(pool)) - 15) / 1000).tolist())
        for ticker in US:
            if (ticker, day) in unscored:
                continue
            chosen = draw(st.sets(st.sampled_from(usable), min_size=1))
            for version in sorted(chosen if mixed else chosen | {top}):
                scores.append(Score(ticker, day, version, next(values)))
    return [scores[i] for i in rng.permutation(len(scores))]


@st.composite
def markets_with_superseded(draw: st.DrawFn) -> tuple[list[Score], list[Score]]:
    """A market, and the same one with more scores: each for a stock-day that already has one from
    a higher version, with any value, stored anywhere among the rest."""
    scores = draw(markets())
    counted = newest(scores)
    stored = {(s.ticker, s.date, s.version) for s in scores}
    extra = {}
    for ticker, day in draw(st.sets(st.sampled_from(sorted(counted)), min_size=1, max_size=20)):
        top = int(counted[ticker, day].version)
        if top == 1:
            continue
        version = str(draw(st.integers(1, top - 1)))
        if (ticker, day, version) not in stored:
            value = draw(
                st.floats(-0.1, 0.1) | st.sampled_from([math.nan, math.inf, -math.inf, 1e300])
            )
            extra[ticker, day, version] = Score(ticker, day, version, value)
    assume(extra)
    both = scores + list(extra.values())
    order = np.random.default_rng(draw(st.integers(0, 2**32 - 1))).permutation(len(both))
    return scores, [both[i] for i in order]


def drawn(examples: int) -> Callable[[Any], Any]:
    """Each example is a round trip to Postgres, so there are few of them."""
    return settings(max_examples=examples)


#: Version 9 scored every stock on all four days.
OLDER = [s for day in SCORED for s in everyone(day, "9")]
#: Then version 10 scored every stock too, and disagrees about each.
BOTH = OLDER + [s for day in SCORED for s in everyone(day, "10", best=6)]
#: Or it scored all but the first and the last, which leaves every day mixed.
MIXED = [s for s in BOTH if s.version == "9" or s.ticker not in ("US00", "US11")]


# --- P1: each stock-day's newest version, in the per-stock readers -----------------------------


@pytest.mark.parametrize("versions", MISSORTED[:3], ids="-".join)
@pytest.mark.parametrize("backwards", [False, True], ids=["oldest first", "newest first"])
def test_p1_the_newest_of_two_or_three_versions_is_the_score_shown(
    readers: Readers, versions: tuple[str, ...], backwards: bool
) -> None:
    """P1: "For every stock-day a per-stock reader uses, it uses the score of that stock-day's
    newest version. `GET /signals/history/{ticker}` returns that version beside the score."

    E1 and E2, in the three readers that show the score itself.
    """
    *older, last = versions
    scores = [Score("US00", FRIDAY, v, 0.01) for v in older] + [Score("US00", FRIDAY, last, 0.02)]
    readers.store(scores[::-1] if backwards else scores)

    assert readers.history()["US00"] == [
        {"date": str(FRIDAY), "score": 0.02, "model_version": last}
    ]
    assert readers.idea()["signal"] == 0.02
    rows = {r["ticker"]: r["latest_score"] for r in readers.positions()["rows"]}
    assert rows["US00"] == 0.02


@pytest.mark.parametrize("versions", MISSORTED[:3], ids="-".join)
def test_p1_the_books_hold_what_the_newest_version_chose(
    readers: Readers, versions: tuple[str, ...]
) -> None:
    """P1, for the paper books (E1, E2). The newest version ranks the stocks from US06 on and the
    older ones from US00 on, so the two choose different stocks to own and to be short. Every
    stored day carries the version whose scores it used."""
    *older, last = versions
    readers.store([s for v in older for s in everyone(FRIDAY, v)] + everyone(FRIDAY, last, best=6))
    rows = {r["variant"]: r for r in readers.books()}
    for variant in ("daily", "horizon", "long_only"):
        assert rows[variant]["model_version"] == last, variant
        held = rows[variant]["positions"]
        assert {t for t, w in held.items() if w > 0} == {"US06", "US07", "US08"}, variant
    for variant in ("daily", "horizon"):
        held = rows[variant]["positions"]
        assert {t for t, w in held.items() if w < 0} == {"US03", "US04", "US05"}, variant


@pytest.mark.parametrize("versions", MISSORTED[:3], ids="-".join)
def test_p1_sensitivity_reads_the_newest_version(
    readers: Readers, versions: tuple[str, ...]
) -> None:
    """P1, for `quantpulse sensitivity` (E1, E2): what it says with every version stored is what
    it says with the newest alone, and not what it says with an older one alone."""
    by_version = {
        v: [s for day in SCORED for s in everyone(day, v, best=2 * i)]
        for i, v in enumerate(versions)
    }
    said = {}
    for v, scores in by_version.items():
        readers.store(scores)
        said[v] = readers.sensitivity()
    assert len(set(said.values())) == len(versions), "the versions must disagree to tell them apart"

    readers.store([s for scores in by_version.values() for s in scores])
    assert readers.sensitivity() == said[versions[-1]]


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p1_signal_history_gives_every_days_newest_score_and_version(
    readers: Readers, scores: list[Score]
) -> None:
    """P1: "`GET /signals/history/{ticker}` returns that version beside the score.\""""
    readers.store(scores)
    counted = newest(scores)
    shown = readers.history()
    for ticker in US:
        assert shown[ticker] == [
            {"date": str(day), "score": s.score, "model_version": s.version}
            for day in SCORED
            if (s := counted.get((ticker, day)))
        ], ticker


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p1_the_options_idea_uses_the_newest_versions_score(
    readers: Readers, scores: list[Score]
) -> None:
    """P1, for "`signal` in `GET /options/{ticker}/idea`"."""
    readers.store(scores)
    assert readers.idea()["signal"] == newest(scores)["US00", FRIDAY].score


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p1_each_position_shows_the_newest_versions_score(
    readers: Readers, scores: list[Score]
) -> None:
    """P1, for "`latest_score` in `GET /portfolio/positions`"."""
    readers.store(scores)
    counted = newest(scores)
    shown = {r["ticker"]: r["latest_score"] for r in readers.positions()["rows"]}
    assert shown == {t: counted[t, FRIDAY].score for t in HELD}


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p1_the_books_rank_the_stocks_on_their_newest_scores(
    readers: Readers, scores: list[Score]
) -> None:
    """P1, for the paper books: on every day a book trades it owns the highest and is short the
    lowest of the day's newest scores, whichever version each comes from."""
    readers.store(scores)
    counted = newest(scores)
    rows = readers.books()
    traded = [r for r in rows if r["variant"] != "horizon" or r["date"] == SCORED[0]]
    assert len(traded) == 2 * len(SCORED) + 1
    for row in traded:
        day = {t: s.score for (t, d), s in counted.items() if d == row["date"]}
        assert_follows(row["positions"], day)


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p1_sensitivity_uses_every_stock_days_newest_score(
    readers: Readers, scores: list[Score]
) -> None:
    """P1, for `quantpulse sensitivity`: a market with several versions says what the same market
    says when only the scores that count were ever stored."""
    readers.store(scores)
    said = readers.sensitivity()
    readers.store(list(newest(scores).values()))
    assert said == readers.sensitivity()


# --- P2 and P3: one version for the market's newest day ----------------------------------------

#: E3. "On a market's newest scored day, versions 9 and 10 both scored stocks A and B, and version
#: 9 alone scored C." US05 is C, and version 9 likes it best.
E3 = [
    Score("US00", FRIDAY, "9", 0.01),
    Score("US11", FRIDAY, "9", 0.02),
    Score("US05", FRIDAY, "9", 0.03),
    Score("US00", FRIDAY, "10", 0.005),
    Score("US11", FRIDAY, "10", 0.004),
]


def test_p2_latest_predictions_name_version_10_and_not_9(readers: Readers) -> None:
    """P2: "Each per-market reader names or uses the newest version among all the market's scores
    on its newest scored day." E3: "`/predictions/latest` says version `"10"`"."""
    readers.store(E3)
    assert readers.latest()["model_version"] == "10"


def test_p2_the_status_command_reads_v10(readers: Readers, tmp_path: Path) -> None:
    """P2, with E3: "`quantpulse status` reads `v10`"."""
    readers.store(E3)
    assert readers.status() == (FRIDAY, "10")
    (line,) = [
        line
        for line in printed("status", "--verdict-dir", str(tmp_path)).splitlines()
        if line.startswith("XNYS:")
    ]
    assert re.search(r"\bv10\b", line), line


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p2_the_market_has_the_newest_version_of_its_newest_day(
    readers: Readers, scores: list[Score]
) -> None:
    """P2, for `GET /predictions/latest` and the predictions line of `quantpulse status`."""
    readers.store(scores)
    version = highest(scores, FRIDAY)
    latest = readers.latest()
    assert (latest["date"], latest["model_version"]) == (str(FRIDAY), version)
    assert readers.status() == (FRIDAY, version)


def test_p2_an_older_days_higher_version_is_not_the_newest_days(readers: Readers) -> None:
    """P2: the version comes from the "scores on its newest scored day", so a higher one that
    scored only earlier days is not named."""
    readers.store(everyone(SCORED[2], "10") + everyone(FRIDAY, "9", best=6))
    assert readers.latest()["model_version"] == "9"
    assert readers.status() == (FRIDAY, "9")
    assert model_rank(readers.brief()["US05"]) == (12, 12)


def test_p3_a_stock_only_the_older_version_scored_is_left_out(readers: Readers) -> None:
    """P3: "`GET /predictions/latest` lists exactly the stocks that P2's version scored that day,
    and the brief ranks the stock among exactly those. A stock only an older version scored is in
    neither, as now."

    E3: the list has A and B. "The brief ranks A out of 2, and has no model rank for C."
    """
    readers.store(E3)
    assert readers.latest()["rows"] == [
        {"ticker": "US00", "score": 0.005, "rank": 1},
        {"ticker": "US11", "score": 0.004, "rank": 2},
    ]
    brief = readers.brief()
    assert model_rank(brief["US00"]) == (1, 2)
    assert model_rank(brief["US11"]) == (2, 2)
    assert model_rank(brief["US05"]) is None


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p3_the_list_and_the_brief_rank_exactly_the_newest_versions_stocks(
    readers: Readers, scores: list[Score]
) -> None:
    """P3, on any market."""
    readers.store(scores)
    listed = ranked(scores, FRIDAY)
    assert [(r["ticker"], r["score"], r["rank"]) for r in readers.latest()["rows"]] == [
        (ticker, score, i) for i, (ticker, score) in enumerate(listed, start=1)
    ]
    place = {ticker: (i, len(listed)) for i, (ticker, _) in enumerate(listed, start=1)}
    shown = {ticker: model_rank(brief) for ticker, brief in readers.brief().items()}
    assert shown == {ticker: place.get(ticker) for ticker in BRIEFS}


# --- P4: a superseded score changes nothing ----------------------------------------------------


@pytest.mark.parametrize("reader", READERS)
@drawn(12)
@given(pair=markets_with_superseded())
@example(pair=(list(newest(BOTH).values()), BOTH))
@example(pair=(list(newest(MIXED).values()), MIXED))
def test_p4_a_superseded_score_changes_nothing(
    readers: Readers, reader: str, pair: tuple[list[Score], list[Score]]
) -> None:
    """P4: "Adding a score for a stock-day that already has one from a higher version, or removing
    such a score, leaves the output of every reader in this spec the same, whatever its value and
    the order the rows were stored in. So `quantpulse sensitivity` counts each stock-day once.\""""
    without, with_superseded = pair
    readers.store(without)
    before = getattr(readers, reader)()
    readers.store(with_superseded)
    assert getattr(readers, reader)() == before


# --- P5: the readers agree ---------------------------------------------------------------------


@drawn(20)
@given(scores=markets(mixed=False))
@example(scores=BOTH)
def test_p5_on_a_day_that_is_not_mixed_the_readers_agree(
    readers: Readers, scores: list[Score]
) -> None:
    """P5: "On a day that is not mixed, the paper books, signal history, `stg_predictions` and, on
    the newest scored day, `/predictions/latest` give each stock the same score from the same
    version."

    The books don't show the scores they used, so theirs are read from what they hold.
    """
    readers.store(scores)
    with readers.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT ticker, date, score, model_version FROM analytics.stg_predictions")
        ).all()
    staged = {(r.ticker, r.date): (r.score, r.model_version) for r in rows}
    assert len(rows) == len(staged) == len(newest(scores))

    history = {
        (ticker, dt.date.fromisoformat(p["date"])): (p["score"], p["model_version"])
        for ticker, points in readers.history().items()
        for p in points
    }
    assert history == staged

    latest = readers.latest()
    assert {
        (r["ticker"], FRIDAY): (r["score"], latest["model_version"]) for r in latest["rows"]
    } == {key: row for key, row in staged.items() if key[1] == FRIDAY}

    daily = [r for r in readers.books() if r["variant"] == "daily"]
    assert [r["date"] for r in daily] == SCORED
    for row in daily:
        day = {t: staged[t, d] for t, d in staged if d == row["date"]}
        assert {version for _, version in day.values()} == {row["model_version"]}
        assert_follows(row["positions"], {t: score for t, (score, _) in day.items()})


# --- P6: the version of a day the book trades --------------------------------------------------


def mixed_day(day: dt.date, older: str, newer: str) -> list[Score]:
    """E4: "the older version 9 alone scored the alphabetically first stock, and version 10 every
    other"."""
    return [everyone(day, older)[0], *everyone(day, newer)[1:]]


@pytest.mark.parametrize(
    ("older", "newer"), [("9", "10"), ("3", "27"), ("1", "2")], ids=["9-10", "3-27", "1-2"]
)
def test_p6_a_mixed_day_carries_the_newest_version_and_uses_every_score(
    readers: Readers, older: str, newer: str
) -> None:
    """P6: "On a day a book trades, its snapshot's `model_version` is the newest version among the
    scores P1 gives it for that day. […] The daily and long-only books trade every day."

    E4: "The book uses all their scores", so it owns the first stock, which only the older version
    scored and which has the day's highest score.
    """
    readers.store(mixed_day(FRIDAY, older, newer))
    for row in readers.books():
        assert row["model_version"] == newer, row["variant"]
        assert row["positions"]["US00"] > 0, row["variant"]


def test_p6_the_horizon_book_carries_it_on_each_day_it_trades(readers: Readers) -> None:
    """P6, for the book that trades every 21 days: its first day and its 22nd are both mixed. Which
    version it stores in between is left open."""
    readers.store([s for day in SESSIONS[:25] for s in mixed_day(day, "9", "10")])
    horizon = [r for r in readers.books() if r["variant"] == "horizon"]
    assert len(horizon) == 25
    assert {r["date"]: r["model_version"] for r in horizon if "model_version" in r} == {
        SESSIONS[0]: "10",
        SESSIONS[21]: "10",
    }


@drawn(20)
@given(scores=markets())
@example(scores=MIXED)
def test_p6_a_traded_days_version_is_the_highest_of_its_newest_scores(
    readers: Readers, scores: list[Score]
) -> None:
    """P6, on any market and on every day a book trades."""
    readers.store(scores)
    counted = newest(scores).values()
    want = {d: str(max(int(s.version) for s in counted if s.date == d)) for d in SCORED}
    shown: dict[str, dict[dt.date, str]] = {"daily": {}, "horizon": {}, "long_only": {}}
    for row in readers.books():
        if "model_version" in row:
            shown[row["variant"]][row["date"]] = row["model_version"]
    first = SCORED[0]
    assert shown == {"daily": want, "horizon": {first: want[first]}, "long_only": want}


def promotion(version: str, day: dt.date, exchange: str = "XNYS") -> dict[str, Any]:
    return _run("train", version, day, "promoted", exchange)


def demotion(version: str, day: dt.date) -> dict[str, Any]:
    return _run("demotion", version, day, None, "XNYS")


def _run(
    run_type: str, version: str, day: dt.date, decision: str | None, exchange: str
) -> dict[str, Any]:
    return {
        "run_type": run_type,
        "exchange": exchange,
        "model_version": version,
        "metrics": {},
        "decision": decision,
        "created_at": dt.datetime.combine(day, dt.time(12), tzinfo=dt.UTC),
    }


def test_p6_a_mixed_day_scored_by_a_later_champion_is_backfilled(
    readers: Readers, test_db_url: str, dbt_build: Callable[..., None]
) -> None:
    """P6: "on a mixed day the ticker's name decides the version, and through it whether
    `fct_portfolio_daily` calls the day `live` or `backfilled`."

    E4: "If version 10 was promoted after that day, the day is `backfilled`. Today it would read
    `live`." The day before, which only the champion of the time scored, stays live.
    """
    before = SCORED[2]
    readers.store(
        everyone(before, "9") + mixed_day(FRIDAY, "9", "10"),
        runs=[promotion("9", SCORED[1]), promotion("10", MONDAY)],
    )
    readers.books()
    dbt_build(test_db_url, "+fct_portfolio_daily")
    assert phases(readers) == {before: ("live", "9"), FRIDAY: ("backfilled", "10")}


def test_p6_a_replay_by_a_later_champion_takes_every_day(
    readers: Readers, test_db_url: str, dbt_build: Callable[..., None]
) -> None:
    """P1 and P6, with E6: Johannesburg's version 3 scored its live days, "then version 27 is
    promoted and replayed over the whole history. The books switch to version 27 on all of those
    days, and `fct_portfolio_daily` marks them `backfilled`, because 27 did not exist then."
    """
    promoted = [promotion("3", SCORED[0], "XJSE")]
    live = [s for day in SCORED[1:] for s in everyone(day, "3", tickers=ZA)]
    readers.store(live, promoted)
    readers.books("XJSE")
    dbt_build(test_db_url, "+fct_portfolio_daily")
    assert phases(readers) == dict.fromkeys(SCORED[1:], ("live", "3"))

    replay = [s for day in SCORED[1:] for s in everyone(day, "27", best=6, tickers=ZA)]
    readers.store(live + replay, [*promoted, promotion("27", MONDAY, "XJSE")])
    for row in readers.books("XJSE"):
        if "model_version" in row:
            assert_follows(row["positions"], {s.ticker: s.score for s in replay[: len(ZA)]})
    dbt_build(test_db_url, "+fct_portfolio_daily")
    assert phases(readers) == dict.fromkeys(SCORED[1:], ("backfilled", "27"))


def phases(readers: Readers) -> dict[dt.date, tuple[str, str]]:
    """What `fct_portfolio_daily` says of each day, for the one market that has a book."""
    with readers.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT date, phase, model_version FROM analytics.fct_portfolio_daily")
        ).all()
    assert len({r.date for r in rows}) == len(rows)
    return {r.date: (r.phase, r.model_version) for r in rows}


# --- P7: the numbers only, never the champions -------------------------------------------------


#: E5: "version 10 scored Friday and is withdrawn on Saturday. Version 9 is champion again and
#: re-scores Friday." It then scores Monday.
E5_FRIDAY = everyone(FRIDAY, "10", best=6) + everyone(FRIDAY, "9")
E5_MONDAY = everyone(MONDAY, "9", best=3)
WITHDRAWN = [
    promotion("9", SCORED[0]),
    promotion("10", FRIDAY),
    demotion("10", FRIDAY + dt.timedelta(days=1)),
]


def test_p7_the_withdrawn_version_keeps_the_day_it_scored(readers: Readers) -> None:
    """P7: "After a demotion the withdrawn version still has the higher number, so on a day both
    versions scored, its score stays the one used."

    E5 on Sunday: the newest day is Friday, and every reader still gives version 10's scores.
    """
    readers.store(E5_FRIDAY, WITHDRAWN)
    of_ten = {s.ticker: s.score for s in E5_FRIDAY if s.version == "10"}
    for ticker, points in readers.history().items():
        assert [(p["score"], p["model_version"]) for p in points] == [(of_ten[ticker], "10")]
    assert readers.idea()["signal"] == of_ten["US00"]
    assert {r["ticker"]: r["latest_score"] for r in readers.positions()["rows"]} == {
        t: of_ten[t] for t in HELD
    }
    assert readers.latest()["model_version"] == "10"
    assert {r["ticker"]: r["score"] for r in readers.latest()["rows"]} == of_ten
    assert readers.status() == (FRIDAY, "10")
    assert model_rank(readers.brief()["US05"]) == (12, 12)
    for row in readers.books():
        assert row["model_version"] == "10", row["variant"]
        assert_follows(row["positions"], of_ten)


def test_p7_the_next_day_is_the_older_champions(readers: Readers) -> None:
    """P7, E5: "Friday still shows version 10's scores, and Monday shows version 9's.\""""
    readers.store(E5_FRIDAY + E5_MONDAY, WITHDRAWN)
    for points in readers.history().values():
        assert [(p["date"], p["model_version"]) for p in points] == [
            (str(FRIDAY), "10"),
            (str(MONDAY), "9"),
        ]
    assert readers.latest()["model_version"] == "9"
    assert readers.status() == (MONDAY, "9")
    assert model_rank(readers.brief()["US05"]) == (3, 12)
    daily = {r["date"]: r["model_version"] for r in readers.books() if r["variant"] == "daily"}
    assert daily == {FRIDAY: "10", MONDAY: "9"}


@pytest.mark.parametrize("reader", READERS)
def test_p7_who_is_champion_changes_no_score(readers: Readers, reader: str) -> None:
    """P7: "The order looks at the numbers only, never at `model_runs`." The same scores read the
    same whether version 10 was promoted, was withdrawn, or was never heard of."""
    said = []
    for runs in ([], WITHDRAWN[:1], WITHDRAWN[:2], WITHDRAWN):
        readers.store(BOTH, runs)
        said.append(getattr(readers, reader)())
    assert said == [said[0]] * len(said)

    # And it is version 10 that they read: without its scores each says something else.
    readers.store(OLDER, WITHDRAWN)
    assert getattr(readers, reader)() != said[0]


# --- P8: a version that is not a whole number --------------------------------------------------

REFUSED = ["v3", "3.5", "latest", ""]
#: Every endpoint that chooses between versions, with a second brief: its own stock's versions are
#: whole numbers, and the market it is ranked in has one that isn't.
ENDPOINTS = [
    "/signals/history/US00",
    "/options/US00/idea",
    "/portfolio/positions?exchange=XNYS",
    "/predictions/latest?exchange=XNYS",
    "/research/brief/US00",
    "/research/brief/US05",
]


def with_one(version: str, day: dt.date = FRIDAY, beside: bool = False) -> list[Score]:
    """A market scored by version 10, but for one stock-day: `version` scored that, alone or
    `beside` version 10."""
    scores = [s for d in SCORED for s in everyone(d, "10")]
    if not beside:
        scores = [s for s in scores if (s.ticker, s.date) != ("US00", day)]
    return [*scores, Score("US00", day, version, 0.02)]


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside 10"])
@pytest.mark.parametrize("version", REFUSED, ids=repr)
@pytest.mark.parametrize("path", ENDPOINTS)
def test_p8_an_endpoint_refuses_a_version_that_is_not_a_number(
    readers: Readers, path: str, version: str, beside: bool
) -> None:
    """P8: "A version that is not a whole number is an error, never a guess: a Python reader that
    meets one among the scores it chooses from raises, and stores or returns nothing"."""
    app_errors = TestClient(readers.api.app, raise_server_exceptions=False)
    readers.store(with_one("3", beside=beside))
    readers.hold()
    assert app_errors.get(path).status_code == 200

    readers.store(with_one(version, beside=beside))
    readers.hold()
    assert app_errors.get(path).status_code >= 500


def raises(read: Callable[[], Any]) -> bool:
    """Whether it stops with an error. The spec doesn't say which, so any will do."""
    try:
        read()
    except Exception:
        return True
    return False


@pytest.mark.parametrize("day", [SCORED[0], FRIDAY], ids=["the first day", "the newest day"])
@pytest.mark.parametrize("version", REFUSED, ids=repr)
def test_p8_a_rebuild_refuses_it_and_stores_nothing(
    readers: Readers, version: str, day: dt.date
) -> None:
    """P8, for the paper books. They choose from every day's scores, so one refused version on any
    day stops the rebuild, and the days already stored stay as they were."""
    readers.store(with_one("3", day))
    readers.books()

    for beside in (False, True):
        readers.store(with_one(version, day, beside))
        readers.hold()
        stored = readers.snapshots()
        with Session(readers.engine) as session:
            assert raises(lambda: rebuild_portfolio(readers.engine, session, exchange="XNYS"))
            session.commit()
        assert readers.snapshots() == stored


@pytest.mark.parametrize("version", REFUSED, ids=repr)
def test_p8_signal_history_refuses_it_on_an_older_day(readers: Readers, version: str) -> None:
    """P8: the history chooses from all of a stock's scores, not only its newest."""
    app_errors = TestClient(readers.api.app, raise_server_exceptions=False)
    readers.store(with_one(version, SCORED[0], beside=True))
    assert app_errors.get("/signals/history/US00").status_code >= 500


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside 10"])
@pytest.mark.parametrize("version", REFUSED, ids=repr)
def test_p8_status_refuses_it(readers: Readers, version: str, beside: bool) -> None:
    """P8, for `market_status`."""
    readers.store(with_one("3", beside=beside))
    assert not raises(readers.status)
    readers.store(with_one(version, beside=beside))
    assert raises(readers.status)


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside 10"])
@pytest.mark.parametrize("version", REFUSED, ids=repr)
def test_p8_sensitivity_refuses_it(readers: Readers, version: str, beside: bool) -> None:
    """P8, for `quantpulse sensitivity`: it chooses from every day's scores."""
    for day in (SCORED[0], FRIDAY):
        readers.store(with_one("3", day, beside))
        assert not raises(readers.sensitivity)
        readers.store(with_one(version, day, beside))
        assert raises(readers.sensitivity)


def test_p8_dbt_build_fails_on_it(
    readers: Readers, test_db_url: str, dbt_build: Callable[..., None]
) -> None:
    """P8: "as `dbt build` already fails on one"."""
    readers.store(with_one("3"))
    dbt_build(test_db_url, "stg_predictions")
    readers.store(with_one("v3"))
    with pytest.raises(AssertionError, match="dbt build failed"):
        dbt_build(test_db_url, "stg_predictions")


# --- P9: another market's versions ---------------------------------------------------------------

#: Johannesburg's scores next to New York's: a higher version, New York's own newest version on its
#: newest day, a newer day, and a version P8 refuses. Each market numbers its models from 1, so two
#: markets on the same version is an ordinary day.
ABROAD = {
    "a higher version": [s for d in SCORED for s in everyone(d, "150", tickers=ZA)],
    "the same version on the same day": everyone(FRIDAY, "10", tickers=ZA),
    "a newer day": everyone(MONDAY, "4", tickers=ZA),
    "a refused version": everyone(FRIDAY, "v3", tickers=ZA),
}


@pytest.mark.parametrize("abroad", ABROAD)
@pytest.mark.parametrize("reader", [r for r in READERS if r != "sensitivity"])
def test_p9_another_markets_scores_change_nothing(
    readers: Readers, reader: str, abroad: str
) -> None:
    """P9: "Another market's versions never matter: adding a score for another market's stock
    changes no output, except in `quantpulse sensitivity`, which reads every market together. The
    same goes for a version P8 refuses: it stops only the readers of its own market.\""""
    readers.store(MIXED)
    alone = getattr(readers, reader)()
    readers.store([*ABROAD[abroad], *MIXED])
    assert getattr(readers, reader)() == alone


def test_p9_a_refused_version_stops_its_own_markets_readers(readers: Readers) -> None:
    """P9: "it stops only the readers of its own market. […] `market_status` still answers for the
    others.\""""
    readers.store([*MIXED, *ABROAD["a refused version"]])
    app_errors = TestClient(readers.api.app, raise_server_exceptions=False)
    for path in (
        "/predictions/latest?exchange=XJSE",
        f"/signals/history/{ZA[0]}",
        f"/research/brief/{ZA[0]}",
    ):
        assert app_errors.get(path).status_code >= 500, path
    assert raises(lambda: readers.books("XJSE"))
    assert raises(lambda: market_status(readers.engine, "XJSE"))
    answers = {
        code: market_status(readers.engine, code).predictions_version
        for code in EXCHANGES
        if code != "XJSE"
    }
    assert answers == {**dict.fromkeys(answers), "XNYS": "10"}


def test_p9_the_status_command_stops_at_that_market(
    readers: Readers, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P9: "The `quantpulse status` command prints the markets in turn, so it stops at that
    market.\""""
    readers.store([*MIXED, *ABROAD["a refused version"]])
    capsys.readouterr()
    assert raises(lambda: main(["status", "--verdict-dir", str(tmp_path)]))
    said = capsys.readouterr().out
    printed_markets = [code for code in sorted(EXCHANGES) if f"{code}:" in said]
    assert printed_markets == [code for code in sorted(EXCHANGES) if code < "XJSE"]


# --- P10: versions are text ----------------------------------------------------------------------


def test_p10_versions_are_returned_as_text(readers: Readers) -> None:
    """P10: "Versions are stored and returned as text, as now: `"10"`, not `10`.\""""
    readers.store([s for d in SCORED for s in everyone(d, "10")])
    for row in readers.books():
        assert row.get("model_version", "10") == "10"
    held = readers.get("/portfolio/positions?exchange=XNYS")
    assert held["rows"], "the book holds something"
    assert held["model_version"] == "10"
    assert readers.latest()["model_version"] == "10"
    assert {p["model_version"] for points in readers.history().values() for p in points} == {"10"}
    assert readers.status() == (FRIDAY, "10")


def test_p10_no_versions_column_changes_type(readers: Readers) -> None:
    """P10: "No field, type or table changes.\""""
    with readers.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name, data_type, character_maximum_length "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND column_name = 'model_version'"
            )
        ).all()
    assert {r.table_name: (r.data_type, r.character_maximum_length) for r in rows} == {
        "predictions": ("character varying", 64),
        "portfolio_snapshots": ("character varying", 64),
        "model_runs": ("character varying", 64),
        "option_book_positions": ("character varying", 64),
    }


# --- Not a property of the spec ------------------------------------------------------------------


def test_sensitivity_measures_the_21_days_a_score_forecasts(readers: Readers) -> None:
    """The number is the glossary's, not the spec's. docs/glossary.md, `score`: "The return the
    model predicts for the stock over the next 21 trading days (about a month)."

    `quantpulse sensitivity` compares a score with the return that followed. So a day's scores
    count once 21 sessions have followed it, and after 20 they still change nothing.
    """
    earlier = [s for day in (SCORED[0], SCORED[2]) for s in everyone(day, "10")]
    readers.store(earlier)
    without = readers.sensitivity()

    counts = {}
    for sessions_since in (20, 21):
        # The only scored day of its month, so the sweep trades on it if it can.
        day = SESSIONS[-1 - sessions_since]
        readers.store(earlier + everyone(day, "10"))
        counts[sessions_since] = readers.sensitivity() != without
    assert counts == {20: False, 21: True}
