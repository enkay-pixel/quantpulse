"""Spec tests for docs/specs/index-return-days.md, against the real dbt build.

`test_pN_...` tests property PN. Two kinds of test share the work:

- The tests that take a `world` compare every row of up to seven markets with the spec's Terms,
  worked out in `index_return_world.py` from the stored prices and books alone.
- The others take one example or one edge that a property names, with its figures written out.

Each world has its own `dbt build`, and P8's exact lines are kept apart from the rest. A model that
takes the square root of a negative number fails the whole build, and only P8 should fail for that.
"""

import datetime as dt
import math
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any

import numpy as np
import pytest
from index_return_world import (
    MARKETS,
    PHASES,
    Built,
    Market,
    World,
    build,
    clear,
    client,
    get,
    in_phases,
    least_squares,
    read,
    store,
    weekdays,
)
from sqlalchemy import Connection, Engine, create_engine, text

pytestmark = pytest.mark.integration


def equals(expected: float) -> Any:
    """The spec's "Equal": to within 1e-9, relative or absolute."""
    return pytest.approx(expected, rel=1e-9, abs=1e-9)


# --- The spec's examples, one market each ---------------------------------------------------

# Thu 2024-07-04 is a holiday in New York. The other markets trade.
MON, TUE, WED, THU, FRI, *NEXT_WEEK = weekdays("2024-07-01", 10)
MON2, TUE2, WED2, THU2, FRI2 = NEXT_WEEK
SAT = FRI + dt.timedelta(days=1)

EXAMPLES = {
    # E3: closed on a day Johannesburg trades. Its last replay day ends on its first live day.
    "XNYS": Market(
        index={MON: 100.0, TUE: 102.0, WED: 101.0, FRI: 104.03, MON2: 103.0, TUE2: 105.0},
        others=[MON, TUE, WED, FRI, MON2, TUE2],
        book={MON: 0.004, TUE: -0.003, WED: 0.01, FRI: 0.002, MON2: -0.006},
        promoted={"1": MON2},
    ),
    # Trades on New York's holiday, has one of its own (Mon 8) that New York trades, and traded on
    # Wed 3, a session its book has no row for. On the same dates its phases are not New York's.
    "XJSE": Market(
        index={MON: 200.0, TUE: 204.0, WED: 210.12, THU: 212.0, FRI: 214.0, TUE2: 216.0},
        others=[MON, TUE, WED, THU, FRI, TUE2],
        book={MON: -0.001, TUE: 0.007, THU: 0.002, FRI: -0.004},
        scored_by={THU: "2", FRI: "2"},
        promoted={"1": TUE, "2": TUE2},
    ),
    # E1.
    "XLON": Market(
        index={MON: 100.0, TUE: 110.0, WED: 99.0, THU: 118.8},
        others=[MON, TUE, WED, THU],
        book={MON: 0.01, TUE: 0.02, WED: -0.01},
    ),
    # E2 and E4: no index close on the third day, when another stock has a bar. All live.
    "XETR": Market(
        index={MON: 50.0, TUE: 51.0, THU: 52.0, FRI: 53.0},
        others=[MON, TUE, WED, THU, FRI],
        book={MON: 0.003, TUE: -0.002, WED: 0.005, THU: 0.001},
        promoted={"1": MON},
    ),
    # The index's newest close, for Mon 8, has not arrived.
    "XPAR": Market(
        index={MON: 80.0, TUE: 81.0, WED: 82.0, THU: 83.0, FRI: 84.0},
        others=[MON, TUE, WED, THU, FRI, MON2],
        book={MON: 0.002, TUE: 0.003, WED: -0.004, THU: 0.005, FRI: 0.006},
        promoted={"1": MON},
    ),
    # Prices from before the book. No index close on the book's first day, Wed 3. On Mon 8 the
    # only bar is one of a ticker that has left the universe's active list.
    "XSWX": Market(
        index={MON: 10.0, TUE: 20.0, THU: 40.0, FRI: 41.0, TUE2: 42.0, WED2: 43.0, THU2: 44.0},
        others=[MON, TUE, WED, THU, FRI, TUE2, WED2, THU2],
        delisted=[MON, WED, MON2],
        book={WED: 0.001, THU: 0.002, FRI: 0.003, MON2: 0.004, TUE2: 0.005, WED2: 0.006},
        promoted={"1": FRI},
    ),
    # No index closes at all.
    "XAMS": Market(index={}, others=[MON, TUE, WED, THU], book={MON: 0.01, TUE: -0.02, WED: 0.03}),
}

# The same database later. New York, London and Frankfurt are as they were.
UNTOUCHED = ("XNYS", "XLON", "XETR")
LATER = EXAMPLES | {
    # A price day and a book day fewer (Tue 2), a Saturday session none of the others has, the
    # book row that was missing on Wed 3, and a week more of both.
    "XJSE": Market(
        index={MON: 200.0, WED: 210.12, THU: 212.0, SAT: 215.0, TUE2: 216.0, FRI2: 220.0},
        others=[MON, WED, THU, FRI, SAT, TUE2, WED2, THU2, FRI2],
        book={MON: -0.001, WED: 0.009, THU: 0.002, FRI: -0.004, SAT: 0.003, TUE2: 0.001},
        promoted={"1": WED},
    ),
    # The late close arrived.
    "XPAR": replace(EXAMPLES["XPAR"], index={**EXAMPLES["XPAR"].index, MON2: 84.84}),
    # Nothing left.
    "XSWX": Market(index={}, book={}),
    # The index closes arrived.
    "XAMS": replace(EXAMPLES["XAMS"], index={MON: 30.0, TUE: 33.0, WED: 31.0, THU: 32.0}),
}


# --- One missing close, at every place it can fall --------------------------------------------

GAP_DAYS = weekdays("2024-07-01", 7)  # book days 0 to 5, and the last one's end date


def with_gaps(closes: dict[int, float | None]) -> Market:
    """Seven sessions and six book days, with these positions' index closes replaced. A position
    given as NaN has no index bar at all."""
    index = {day: closes.get(i, 100.0 + 3 * i) for i, day in enumerate(GAP_DAYS)}
    return Market(
        index={d: c for d, c in index.items() if c is None or not math.isnan(c)},
        others=GAP_DAYS,
        book={d: 0.001 * (i + 1) for i, d in enumerate(GAP_DAYS[:-1])},
        promoted={"1": GAP_DAYS[3]},
    )


NO_BAR = float("nan")
ONE_GAP = {ex: with_gaps({i: NO_BAR}) for i, ex in enumerate(MARKETS)}

# Positions whose close is stored as zero or as null. The prices table and dbt's own tests refuse
# both, so this world is built with the table's rules lifted and without dbt's tests.
NULL_OR_ZERO: dict[str, dict[int, float | None]] = {
    "XNYS": {0: 0.0},
    "XJSE": {3: 0.0},
    "XLON": {6: 0.0},
    "XETR": {0: None},
    "XPAR": {3: None},
    "XSWX": {6: None},
    "XAMS": {2: 0.0, 3: None},
}


# --- Books that follow the index --------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    """A phase in which the book's return is `c + b * index return`, plus `noise`.

    The noise averages zero and has nothing in common with the index, so the line of best fit is
    exactly `c` and `b` whatever its size (root mean square). At 1e-8 it only keeps what the fit
    leaves over clear of zero, where rounding decides its sign. That is P8's subject.

    `lost` are positions in the phase whose index close is missing. The book does something wild
    on the days that costs, and since those days have no row it must not show.
    """

    b: float
    c: float
    noise: float
    days: int
    lost: tuple[int, ...] = ()


LINE = 1e-8
# For the steepest lines. The model gets what is left over by subtracting two sums that grow with
# the slope, so its last digits depend on the order in which the database reads the days. At 1e-8
# that moved the standard error of a slope of -2 by up to 2.5e-9, past the spec's 1e-9.
STEEP_LINE = 1e-7

FITS: dict[str, tuple[Slot, Slot, Slot]] = {
    "XNYS": (Slot(0.6, 4e-4, LINE, 20), Slot(-0.6, -3e-4, LINE, 21), Slot(0.0, 5e-4, LINE, 24)),
    "XJSE": (
        Slot(-2.0, 1e-4, STEEP_LINE, 22),
        Slot(1.7, -8e-4, STEEP_LINE, 20),
        Slot(0.05, 2e-4, LINE, 23),
    ),
    "XLON": (Slot(0.1, 0.0, LINE, 21), Slot(-0.1, 6e-4, LINE, 24), Slot(1.0, -2e-4, LINE, 20)),
    # The first phase loses two days to its own gap and its last day to the next phase's, which
    # leaves exactly 20 rows.
    "XETR": (
        Slot(0.8, 3e-4, LINE, 23, lost=(9,)),
        Slot(-0.3, -5e-4, LINE, 24, lost=(0,)),
        Slot(0.0, 0.0, LINE, 26, lost=(5, 6)),
    ),
    "XPAR": (Slot(0.4, 2e-4, 1e-4, 22), Slot(0.4, 2e-4, 4e-3, 25), Slot(-1.2, -9e-4, 4e-3, 20)),
    "XSWX": (Slot(0.0, 1e-3, 4e-3, 20), Slot(-0.7, 4e-4, 1e-4, 23), Slot(1.0, 0.0, 6e-3, 30)),
    "XAMS": (Slot(0.2, 5e-3, 4e-3, 21), Slot(0.3, -4e-3, 2e-3, 20), Slot(0.0, 1e-4, 1e-4, 22)),
}


def fitted(slots: Sequence[Slot], seed: int) -> Market:
    rng = np.random.default_rng([20241224, seed])
    sizes = [s.days for s in slots]
    days = weekdays("2023-01-02", sum(sizes) + 1)
    closes = np.round(100 * np.cumprod(1 + rng.normal(3e-4, 0.01, len(days))), 2)
    starts = np.cumsum([0, *sizes[:-1]])
    gaps = {days[start + i] for start, slot in zip(starts, slots, strict=True) for i in slot.lost}
    market = Market(
        index={d: float(c) for d, c in zip(days, closes, strict=True) if d not in gaps},
        others=days,
        book={d: float(rng.choice([-0.05, 0.05])) for d in days[:-1]},  # what a lost day keeps
        **in_phases(days[:-1], sizes),
    )
    book = dict(market.book)
    for start, slot in zip(starts, slots, strict=True):
        phase = days[start : start + slot.days]
        rows = [d for d in market.rows() if d in phase]
        x = np.array([market.index_return(d) for d in rows])
        shape = np.column_stack([np.ones_like(x), x])
        noise = rng.normal(size=len(x))
        for _ in range(2):  # twice, so that rounding leaves nothing in common either
            noise -= shape @ np.linalg.lstsq(shape, noise, rcond=None)[0]
        noise *= slot.noise / np.sqrt(np.mean(noise**2))
        book.update(zip(rows, (slot.c + slot.b * x + noise).tolist(), strict=True))
    return replace(market, book=book)


# --- Random markets ---------------------------------------------------------------------------


def random_market(seed: Sequence[int]) -> Market:
    """Holidays, missing index closes, days with only one kind of bar, sessions the book missed,
    and up to three models promoted at any time, each at random."""
    rng = np.random.default_rng(list(seed))
    index: dict[dt.date, float | None] = {}
    others, delisted = [], []
    close = float(rng.uniform(20, 500))
    for day in weekdays("2024-01-01", int(rng.integers(30, 75))):
        close *= 1 + float(rng.normal(0, 0.01))
        if rng.random() < 0.06:
            continue  # a holiday
        kinds = rng.random(3) < (0.93, 0.85, 0.1)
        if kinds[0] or not kinds.any():
            index[day] = round(close, 2)
        if kinds[1]:
            others.append(day)
        if kinds[2]:
            delisted.append(day)
    sessions = sorted({*index, *others, *delisted})
    book = {d: float(rng.normal(3e-4, 0.01)) for d in sessions[:-1] if rng.random() < 0.95}
    promoted = {v: sessions[int(rng.integers(len(sessions)))] for v in "123"[: rng.integers(4)]}
    handover = np.sort(rng.integers(len(sessions), size=2))
    scored_by = {d: str(1 + int(np.sum(handover <= sessions.index(d)))) for d in book}
    return Market(index, book, others, delisted, scored_by, promoted)


# --- The interface ----------------------------------------------------------------------------

# "The columns, their types and the grain of both marts stay as they are", so these are the ones
# they had when the spec was written.
RATIOS = (
    "beta",
    "alpha_daily",
    "alpha_annualized",
    "alpha_std_error_annualized",
    "alpha_t_stat",
    "r_squared",
    "correlation",
    "tracking_error",
    "information_ratio",
)
COLUMNS = {
    "fct_portfolio_vs_benchmark": {
        "date": "date",
        "exchange": "character varying",
        "phase": "text",
        "portfolio_equity": "double precision",
        "benchmark_equity": "double precision",
        "benchmark_daily_return": "double precision",
    },
    "fct_alpha_beta": {
        "exchange": "character varying",
        "phase": "text",
        "n_days": "bigint",
        **dict.fromkeys(RATIOS, "double precision"),
    },
}


# --- The worlds, each built once --------------------------------------------------------------

WORLDS: dict[str, dict[str, Market]] = {
    "examples": EXAMPLES,
    "one gap": ONE_GAP,
    "fits": {ex: fitted(slots, i) for i, (ex, slots) in enumerate(FITS.items())},
    "random 1": {ex: random_market((1, i)) for i, ex in enumerate(MARKETS)},
    "random 2": {ex: random_market((2, i)) for i, ex in enumerate(MARKETS)},
    "random 3": {ex: random_market((3, i)) for i, ex in enumerate(MARKETS)},
}


@pytest.fixture(scope="module")
def engine(test_db_url: str) -> Iterator[Engine]:
    engine = create_engine(test_db_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def built(engine: Engine, dbt_build: Callable[..., None]) -> Callable[[str], World]:
    """A world by name. The first test to ask for one builds it. If that build fails, every test
    that asks fails with dbt's message."""
    done: dict[str, World | str] = {}

    def once(name: str) -> World:
        if name not in done:
            clear(engine)
            try:
                done[name] = build(engine, dbt_build, WORLDS[name])
            except AssertionError as failure:
                done[name] = str(failure)
            finally:
                clear(engine)
        world = done[name]
        if isinstance(world, str):
            pytest.fail(world)
        return world

    return once


@pytest.fixture(params=WORLDS)
def world(request: pytest.FixtureRequest, built: Callable[[str], World]) -> World:
    return built(request.param)


@pytest.fixture
def examples(built: Callable[[str], World]) -> World:
    return built("examples")


@dataclass(frozen=True)
class Later:
    before: World
    stored: World  # the later rows are in the raw tables, and the marts are not rebuilt yet
    rebuilt: World
    columns: dict[str, dict[str, str]]  # by mart, each column's type


@pytest.fixture(scope="module")
def later(engine: Engine, dbt_build: Callable[..., None]) -> Later:
    """The examples, then the same database after the other markets changed, before and after the
    marts were rebuilt on top of the old ones."""
    clear(engine)
    before = build(engine, dbt_build, EXAMPLES)
    store(engine, LATER)
    stored = read(engine, LATER)
    rebuilt = build(engine, dbt_build, LATER)
    columns: dict[str, dict[str, str]] = {mart: {} for mart in COLUMNS}
    with engine.connect() as conn:
        for row in conn.execute(
            text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'analytics' ORDER BY table_name, ordinal_position"
            )
        ):
            if row.table_name in columns:
                columns[row.table_name][row.column_name] = row.data_type
    clear(engine)
    return Later(before, stored, rebuilt, columns)


def rows_of(world: World) -> Iterator[tuple[str, Built, Any]]:
    """Every row of the comparison that should be there, so that a row too many or too few fails
    P3's test and not every other one."""
    for exchange, market in world.items():
        expected = set(market.market.rows())
        for row in market.comparison:
            if row["date"] in expected:
                yield f"{exchange} {row['date']}", market, row


# --- P1 ---------------------------------------------------------------------------------------


def test_p1_the_index_return_runs_from_the_book_day_to_its_end_date(world: World) -> None:
    """P1: `benchmark_daily_return` equals the index close on the end date divided by the index
    close on `date`, minus 1. It is never null."""
    assert all(
        r["benchmark_daily_return"] is not None for m in world.values() for r in m.comparison
    )
    seen = 0
    for name, built, row in rows_of(world):
        seen += 1
        assert row["benchmark_daily_return"] == equals(built.market.index_return(row["date"])), name
    assert seen > 10


def test_p1_example_e1(examples: World) -> None:
    """E1: index closes 100, 110, 99 and 118.8 give 0.10, -0.10 and 0.20."""
    returns = [r["benchmark_daily_return"] for r in examples["XLON"].comparison]
    assert returns == [equals(0.10), equals(-0.10), equals(0.20)]


# --- P2 ---------------------------------------------------------------------------------------


def test_p2_the_index_equity_starts_at_the_first_rows_close(world: World) -> None:
    """P2: `benchmark_equity` equals the index close on the end date divided by the index close on
    the `date` of that exchange's first row."""
    seen = 0
    for name, built, row in rows_of(world):
        seen += 1
        market = built.market
        end, first = market.close(market.end_date(row["date"])), market.close(market.rows()[0])
        assert end and first
        assert row["benchmark_equity"] == equals(end / first), name
    assert seen > 10


def test_p2_example_e1(examples: World) -> None:
    """E1: `benchmark_equity` is 1.10, 0.99 and 1.188. The first row reads 1 plus its return."""
    rows = examples["XLON"].comparison
    assert [r["benchmark_equity"] for r in rows] == [equals(1.10), equals(0.99), equals(1.188)]
    assert rows[0]["benchmark_equity"] == equals(1 + rows[0]["benchmark_daily_return"])


def test_p2_the_base_is_the_first_rows_day_not_the_first_book_day_or_price(
    examples: World,
) -> None:
    """P2: "the `date` of that exchange's first row". Zurich's prices start two days before its
    book, and its first book day has no index close, so its first row is Thu 4, at 40."""
    first, *_, last = examples["XSWX"].comparison
    assert (first["date"], first["benchmark_equity"]) == (THU, equals(41.0 / 40.0))
    assert (last["date"], last["benchmark_equity"]) == (WED2, equals(44.0 / 40.0))


# --- P3 ---------------------------------------------------------------------------------------


def test_p3_a_row_exactly_when_the_index_has_both_closes(world: World) -> None:
    """P3: "The comparison has a row for a book day exactly when the index has a close on both that
    day and its end date." """
    for exchange, built in world.items():
        assert [r["date"] for r in built.comparison] == built.market.rows(), exchange


@pytest.mark.parametrize("position", range(len(GAP_DAYS)))
def test_p3_a_missing_close_costs_the_day_before_it_and_its_own(
    built: Callable[[str], World], position: int
) -> None:
    """P3: "A session with no index close therefore removes two days, the one before it and itself."
    The first and the last book day are included on the same terms: position 0 is the first book
    day, 5 the last, and 6 the last one's end date."""
    rows = built("one gap")[MARKETS[position]].comparison
    lost = {GAP_DAYS[position], GAP_DAYS[position - 1]} if position else {GAP_DAYS[0]}
    assert [r["date"] for r in rows] == [d for d in GAP_DAYS[:-1] if d not in lost]


def test_p3_no_return_is_taken_across_a_missing_close(built: Callable[[str], World]) -> None:
    """P3: "no return is ever taken across it". The closes are 100, 103, 106 ... 118, and a step
    over a gap would read 6 points instead of 3."""
    for exchange, market in built("one gap").items():
        for row in market.comparison:
            i = GAP_DAYS.index(row["date"])
            assert row["benchmark_daily_return"] == equals(3 / (100 + 3 * i)), (exchange, i)


def test_p3_the_first_and_the_last_book_day_have_a_row(examples: World) -> None:
    """P3: "The first and the last book day are included on the same terms." In E1 every close is
    there, so there are as many rows as book days."""
    assert [r["date"] for r in examples["XLON"].comparison] == [MON, TUE, WED]


def test_p3_example_e2(examples: World) -> None:
    """E2: no index close on the third of five days. Rows for the first and the fourth only, and
    the fourth's `benchmark_equity` is the fifth's close over the first's."""
    rows = examples["XETR"].comparison
    assert [r["date"] for r in rows] == [MON, THU]
    fourth = rows[1]
    assert fourth["benchmark_equity"] == equals(53.0 / 50.0)
    assert fourth["benchmark_daily_return"] == equals(53.0 / 52.0 - 1)


def test_p3_a_late_newest_close_adds_its_row_once_it_arrives(later: Later) -> None:
    """P3: "When the index's newest close arrives late, the newest book day has no row until it
    arrives and the marts are rebuilt." """
    before, after = later.before["XPAR"], later.rebuilt["XPAR"]
    assert [r["date"] for r in before.comparison] == [MON, TUE, WED, THU]
    assert [r["date"] for r in after.comparison] == [MON, TUE, WED, THU, FRI]
    assert after.row(FRI)["benchmark_daily_return"] == equals(84.84 / 84.0 - 1)


def test_p3_a_session_without_a_book_row_is_still_an_end_date(examples: World) -> None:
    """The end date is "the exchange's first market date after `t`", whether or not the book has a
    row on it. Johannesburg's Tue 2 ends on Wed 3, which its book missed, not on Thu 4."""
    assert examples["XJSE"].row(TUE)["benchmark_daily_return"] == equals(210.12 / 204.0 - 1)


def test_p3_a_bar_of_any_ticker_makes_a_market_date(examples: World) -> None:
    """A market date is one with "at least one bar" in `stg_prices`, whose tickers need not be
    active. Zurich's Mon 8 has only a delisted one's, so it is the end date of Fri 5 and has no
    index close: both days go, and Fri 5 does not end on Tue 9."""
    assert [r["date"] for r in examples["XSWX"].comparison] == [THU, TUE2, WED2]


def test_p3_a_null_or_zero_close_counts_as_missing(
    engine: Engine, dbt_build: Callable[..., None]
) -> None:
    """Terms: "A null or zero close counts as missing." So each costs the days a missing bar costs,
    and P1 and P2 hold on the rest.

    The table refuses both and dbt's own tests refuse a null, so the rules are lifted for this one
    build in the disposable database, and put back.
    """
    markets = {ex: with_gaps(closes) for ex, closes in NULL_OR_ZERO.items()}
    clear(engine)
    with engine.begin() as conn:
        rule: str = conn.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'prices'::regclass AND conname = 'ck_prices_prices_positive'"
            )
        ).scalar_one()
        conn.execute(text("ALTER TABLE prices DROP CONSTRAINT ck_prices_prices_positive"))
        conn.execute(text("ALTER TABLE prices ALTER close DROP NOT NULL"))
    try:
        world = build(engine, dbt_build, markets, command="run")
    finally:
        clear(engine)
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE prices ALTER close SET NOT NULL"))
            conn.execute(
                text(f"ALTER TABLE prices ADD CONSTRAINT ck_prices_prices_positive {rule}")
            )

    for exchange, gaps in NULL_OR_ZERO.items():
        lost = {i - step for i in gaps for step in (0, 1)}
        kept = [i for i in range(6) if i not in lost]
        rows = world[exchange].comparison
        assert [r["date"] for r in rows] == [GAP_DAYS[i] for i in kept], exchange
        for i, row in zip(kept, rows, strict=True):
            end, first = 103.0 + 3 * i, 100.0 + 3 * kept[0]
            assert row["benchmark_daily_return"] == equals(3 / (100 + 3 * i)), exchange
            assert row["benchmark_equity"] == equals(end / first), exchange


# --- P4 ---------------------------------------------------------------------------------------


def test_p4_phase_and_portfolio_equity_are_the_daily_marts(world: World) -> None:
    """P4: "Each row's `phase` and `portfolio_equity` equal `fct_portfolio_daily`'s `phase` and
    `equity` for the same `date` and `exchange`." """
    seen = set()
    for name, built, row in rows_of(world):
        daily = built.daily[row["date"]]
        assert row["phase"] == daily["phase"], name
        assert row["portfolio_equity"] == equals(daily["equity"]), name
        seen.add(row["phase"])
    assert len(seen) > 1


def test_p4_a_days_phase_is_its_own_not_its_end_dates(examples: World) -> None:
    """P4: the phase is the one of `date`. New York's Fri 5 is its last replay day, and ends on
    Mon 8, the day its first model was promoted."""
    assert examples["XNYS"].row(FRI)["phase"] == "replay"
    assert examples["XNYS"].row(MON2)["phase"] == "live"


# --- P5 ---------------------------------------------------------------------------------------


def test_p5_n_days_counts_the_comparisons_rows(world: World) -> None:
    """P5: "For each exchange and phase, the decomposition's `n_days` is the number of rows the
    comparison has for it." """
    for exchange, built in world.items():
        n_days = {r["phase"]: r["n_days"] for r in built.decomposition}
        for phase in PHASES:
            rows = [r for r in built.comparison if r["phase"] == phase]
            assert n_days.get(phase, 0) == len(rows), (exchange, phase)


def test_p5_the_first_book_day_counts_and_a_gap_costs_two(built: Callable[[str], World]) -> None:
    """P5 with P3, on days counted by hand. Frankfurt's 23 replay days lose two to a gap of their
    own and one to the live phase's first day, which has no index close either."""
    fits = built("fits")
    assert {p: fits["XNYS"].fit(p)["n_days"] for p in PHASES} == {
        "replay": 20,
        "live": 21,
        "backfilled": 24,
    }
    assert {p: fits["XETR"].fit(p)["n_days"] for p in PHASES} == {
        "replay": 20,
        "live": 23,
        "backfilled": 23,
    }


# --- P6 ---------------------------------------------------------------------------------------

ON_A_LINE = [
    pytest.param(exchange, phase, slot, id=f"b={slot.b}-{exchange}-{phase}")
    for exchange, slots in FITS.items()
    for phase, slot in zip(PHASES, slots, strict=True)
    if slot.noise in (LINE, STEEP_LINE)
]


@pytest.mark.parametrize(("exchange", "phase", "slot"), ON_A_LINE)
def test_p6_beta_and_alpha_are_the_books_own(
    built: Callable[[str], World], exchange: str, phase: str, slot: Slot
) -> None:
    """P6: a book that returns `c + b * index return` has `beta` equal to `b` and
    `alpha_annualized` equal to `252 * c + (b - 1) * 0.04`, to within 1e-6, for negative, zero and
    positive `b`. When `b` is at least 0.1 in size, `r_squared` is 1 to within 1e-6."""
    fit = built("fits")[exchange].fit(phase)
    assert fit["beta"] == pytest.approx(slot.b, rel=0, abs=1e-6)
    alpha = 252 * slot.c + (slot.b - 1) * 0.04
    assert fit["alpha_annualized"] == pytest.approx(alpha, rel=0, abs=1e-6)
    if abs(slot.b) >= 0.1:
        assert fit["r_squared"] == pytest.approx(1.0, rel=0, abs=1e-6)


# --- P7 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("exchange", UNTOUCHED)
def test_p7_a_change_in_other_markets_changes_no_row_of_this_one(
    later: Later, exchange: str
) -> None:
    """P7: "adding or removing prices or book days of one exchange changes no row of another." """
    before, after = later.before[exchange], later.rebuilt[exchange]
    assert before.comparison, "nothing to compare"
    assert after.comparison == before.comparison
    assert after.decomposition == before.decomposition
    assert after.curve == before.curve


def test_p7_the_changed_markets_did_change(later: Later) -> None:
    """The test above says nothing if the other markets' rows stayed as they were."""
    for exchange in set(MARKETS) - set(UNTOUCHED):
        assert later.rebuilt[exchange].comparison != later.before[exchange].comparison, exchange


def test_p7_example_e3_a_holiday_in_one_market_only(examples: World) -> None:
    """E3: New York is closed on Thu 4, a day Johannesburg trades. New York's Wed 3 ends on its
    next trading day, Fri 5, and its row is there. Johannesburg's Fri 5 ends on Tue 9, across a
    Monday on which New York traded and it did not."""
    assert examples["XNYS"].row(WED)["benchmark_daily_return"] == equals(104.03 / 101.0 - 1)
    assert examples["XJSE"].row(FRI)["benchmark_daily_return"] == equals(216.0 / 214.0 - 1)
    assert examples["XJSE"].row(THU)["benchmark_daily_return"] == equals(214.0 / 212.0 - 1)


# --- P8 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["fits", "random 1", "random 2", "random 3"])
def test_p8_above_zero_the_standard_error_and_t_are_the_textbooks(
    built: Callable[[str], World], name: str
) -> None:
    """P8: above zero, `alpha_std_error_annualized` and `alpha_t_stat` "are what they are today,
    and `alpha_t_stat` is alpha over its standard error".

    Today's figures are the least-squares intercept's, so they are compared with that, worked out
    from the residuals. A line with 1e-8 or 1e-7 of noise is not a line: what it leaves over is far
    above what rounding can do, and it keeps its standard error and its t.
    """
    seen = 0
    for exchange, market in built(name).items():
        for row in market.decomposition:
            days = market.row_days(row["phase"])
            where = f"{exchange} {row['phase']}, {len(days)} days"
            if len(days) < 20:
                continue
            seen += 1
            fit = least_squares(
                [market.market.book[d] for d in days],
                [market.market.index_return(d) for d in days],
            )
            assert row["alpha_std_error_annualized"] == equals(fit.standard_error), where
            assert row["alpha_t_stat"] == equals(
                row["alpha_annualized"] / row["alpha_std_error_annualized"]
            ), where
            if fit.standard_error > 1e-4:  # below it, rounding reaches the ninth digit of t
                assert row["alpha_t_stat"] == equals(fit.t), where
    assert seen > 3


# The residual as P8 writes it, for many books at once and with the days fed to it in many orders.
# Which side of zero an exact line lands on is rounding, so it can depend on the order in which the
# model happens to read the rows, and on the machine.
RESIDUAL = text("""
    with points as (
        select book, i, y - 0.04 / 252 as rp, x - 0.04 / 252 as rb
        from unnest(cast(:book as int[]), cast(:i as int[]), cast(:y as float8[]),
                    cast(:x as float8[])) as t (book, i, y, x)
    ),
    orders as (
        select ord, i, pos
        from unnest(cast(:ord as int[]), cast(:day as int[]), cast(:pos as int[]))
            as t (ord, i, pos)
    )
    select book, ord,
        regr_syy(rp, rb order by pos)
        - regr_sxy(rp, rb order by pos) * regr_sxy(rp, rb order by pos)
        / regr_sxx(rp, rb order by pos) as residual
    from points inner join orders using (i)
    group by book, ord
    order by book, ord
""")


def residuals(conn: Connection, books: np.ndarray, x: np.ndarray, orders: np.ndarray) -> np.ndarray:
    """One row for each book (the days' returns) and one column for each order of the days."""
    m, n = books.shape
    rows = conn.execute(
        RESIDUAL,
        {
            "book": np.repeat(np.arange(m), n).tolist(),
            "i": np.tile(np.arange(n), m).tolist(),
            "y": books.ravel().tolist(),
            "x": np.tile(x, m).tolist(),
            "ord": np.repeat(np.arange(len(orders)), n).tolist(),
            "day": orders.ravel().tolist(),
            "pos": np.tile(np.arange(n), len(orders)).tolist(),
        },
    )
    return np.array([r.residual for r in rows]).reshape(m, len(orders))


@dataclass(frozen=True)
class ExactLine:
    """A phase whose book is `c + b * index return` with nothing added."""

    b: float
    c: float
    side: str  # of zero: what P8's residual rounds to


SIDES: dict[str, Callable[[np.ndarray], np.ndarray]] = {
    # Books whose residual is there in every order (column 0 is date order).
    "below": lambda r: (r < 0).all(axis=1),
    "at": lambda r: (r[:, 0] == 0) & (r <= 0).all(axis=1),
    "above": lambda r: (r > 0).all(axis=1),
}

# An index that moves on one day of the phase only: the other days are all alike, so there are
# just as many different orders as days, and the side can be checked in every one of them.
ONE_MOVE = {
    "XNYS": ("below", "at", "above"),
    "XJSE": ("above", "below", "at"),
    "XLON": ("at", "above", "below"),
    "XETR": ("below", "above", "at"),
}
# An index that goes back and forth between two closes. The book is then on a line with the index
# return of the day before as well, which is the one the model read until this change.
BACK_AND_FORTH = ("XPAR", "XSWX")
# A book that earns the same every day, whatever the index does: b = 0.
FLAT = "XAMS"
SIZES = (20, 21, 24)


def random_lines(rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """200 values of `b` between 0.1 and 2 in size, and of `c`."""
    return rng.uniform(0.1, 2, 200) * rng.choice([-1, 1], 200), rng.normal(0, 5e-4, 200)


def one_move(
    conn: Connection, rng: np.random.Generator, n: int, level: float, side: str
) -> tuple[ExactLine, list[float], np.ndarray]:
    """A line whose residual is on the wanted side of zero in every order of the days: about one in
    a hundred is. With it, the `n` closes that follow `level` and the index's returns.

    The index moves by a whole number of 1024ths, which a float holds exactly. So its return is the
    same number to the last digit however the model works it out, and so is the residual's side.
    """
    move = int(rng.integers(n))
    # Order k has the day of the move in place k. Date order comes first.
    others = np.delete(np.arange(n), move)
    places = [move, *(k for k in range(n) if k != move)]
    orders = np.array([np.insert(others, k, move) for k in places])
    for _ in range(200):
        x = np.zeros(n)
        x[move] = rng.choice([-1, 1]) * rng.integers(10, 52) / 1024
        after = float(level * (1 + x[move]))
        b, c = random_lines(rng)
        hits = np.flatnonzero(SIDES[side](residuals(conn, c[:, None] + b[:, None] * x, x, orders)))
        if len(hits):
            line = ExactLine(float(b[hits[0]]), float(c[hits[0]]), side)
            return line, [level] * move + [after] * (n - move), x
    pytest.fail(f"no exact line whose residual is {side} zero in every order")


def back_and_forth(
    conn: Connection, rng: np.random.Generator, x: np.ndarray, day_before: np.ndarray
) -> ExactLine:
    """A line whose residual is below zero in date order, against the index's own return and
    against the day before's."""
    dates = np.arange(len(x))[None, :]
    for _ in range(200):
        b, c = random_lines(rng)
        books = c[:, None] + b[:, None] * x
        below = (residuals(conn, books, x, dates) < 0) & (
            residuals(conn, books, day_before, dates) < 0
        )
        hits = np.flatnonzero(below[:, 0])
        if len(hits):
            return ExactLine(float(b[hits[0]]), float(c[hits[0]]), "below in date order")
    pytest.fail("no exact line whose residual is below zero against both days' returns")


def exact_lines(conn: Connection) -> tuple[dict[str, Market], dict[str, list[ExactLine]]]:
    """Seven markets of three phases, every phase's book exactly on a line."""
    days = weekdays("2023-01-02", sum(SIZES) + 1)
    closes: dict[str, list[float]] = {}
    books: dict[str, list[float]] = {}
    lines: dict[str, list[ExactLine]] = {}

    for seed, (exchange, sides) in enumerate(ONE_MOVE.items()):
        rng = np.random.default_rng([8, seed])
        closes[exchange], books[exchange], lines[exchange] = [128.0], [], []
        for n, side in zip(SIZES, sides, strict=True):
            line, after, x = one_move(conn, rng, n, closes[exchange][-1], side)
            closes[exchange] += after
            books[exchange] += (line.c + line.b * x).tolist()
            lines[exchange].append(line)

    for seed, exchange in enumerate(BACK_AND_FORTH):
        rng = np.random.default_rng([88, seed])
        closes[exchange] = [100.0, 101.3 + seed] * (len(days) // 2)
        moves = np.array([end / start - 1 for start, end in pairwise(closes[exchange])])
        books[exchange], lines[exchange] = [], []
        for n in SIZES:
            start = len(books[exchange])
            x = moves[start : start + n]
            line = back_and_forth(conn, rng, x, np.where(x == moves[0], moves[1], moves[0]))
            books[exchange] += (line.c + line.b * x).tolist()
            lines[exchange].append(line)

    rng = np.random.default_rng(888)
    closes[FLAT] = np.round(100 * np.cumprod(1 + rng.normal(0, 0.01, len(days))), 2).tolist()
    lines[FLAT] = [ExactLine(0.0, c, "flat") for c in (4e-4, 0.0, -0.0013)]
    books[FLAT] = [line.c for line, n in zip(lines[FLAT], SIZES, strict=True) for _ in range(n)]

    markets = {
        exchange: Market(
            index=dict(zip(days, closes[exchange], strict=True)),
            others=days,
            book=dict(zip(days[:-1], books[exchange], strict=True)),
            **in_phases(days[:-1], SIZES),
        )
        for exchange in lines
    }
    return markets, lines


@pytest.fixture(scope="module")
def exact(
    engine: Engine, dbt_build: Callable[..., None]
) -> Callable[[], list[tuple[str, ExactLine, dict[str, Any]]]]:
    """Every exact line with the decomposition's row for it, from a whole `dbt build`. If the build
    fails, every test that asks fails with dbt's message."""
    clear(engine)
    with engine.connect() as conn:
        markets, lines = exact_lines(conn)
    try:
        world: World | str = build(engine, dbt_build, markets, select=None)
    except AssertionError as failure:
        world = str(failure)
    finally:
        clear(engine)

    def once() -> list[tuple[str, ExactLine, dict[str, Any]]]:
        if isinstance(world, str):
            pytest.fail(world)
        return [
            (f"{exchange} {phase}: {line}", line, world[exchange].fit(phase))
            for exchange in lines
            for phase, line in zip(PHASES, lines[exchange], strict=True)
        ]

    return once


ExactLines = Callable[[], list[tuple[str, ExactLine, dict[str, Any]]]]


def test_p8_the_build_succeeds_on_exact_lines(exact: ExactLines) -> None:
    """P8: "Where P6's fit leaves nothing over, the build still succeeds, and
    `alpha_std_error_annualized` is between 0 and 1e-6." And on whatever side of zero the residual
    came out, the standard error is 0 exactly when the t-statistic is null."""
    fits = exact()
    assert len(fits) == len(MARKETS) * len(PHASES)
    for name, _, fit in fits:
        error, t = fit["alpha_std_error_annualized"], fit["alpha_t_stat"]
        assert error is not None, name
        assert 0 <= error <= 1e-6, name
        assert (error == 0) == (t is None), name


@pytest.mark.parametrize("side", ["below", "at"])
def test_p8_at_zero_or_below_the_standard_error_is_zero_and_t_is_null(
    exact: ExactLines, side: str
) -> None:
    """P8: with a residual "at zero or below, `alpha_std_error_annualized` is 0 and `alpha_t_stat`
    is null"."""
    fits = [(name, fit) for name, line, fit in exact() if line.side == side]
    assert len(fits) == 4
    for name, fit in fits:
        assert (fit["alpha_std_error_annualized"], fit["alpha_t_stat"]) == (0, None), name


def test_p8_just_above_zero_both_are_still_there(exact: ExactLines) -> None:
    """P8: "above zero, both are what they are today, and `alpha_t_stat` is alpha over its standard
    error." However small the residual is: here it is a rounding error."""
    fits = [(name, fit) for name, line, fit in exact() if line.side == "above"]
    assert len(fits) == 4
    for name, fit in fits:
        error = fit["alpha_std_error_annualized"]
        assert error > 0, name
        assert fit["alpha_t_stat"] == equals(fit["alpha_annualized"] / error), name


def test_p6_on_an_exact_line(exact: ExactLines) -> None:
    """P6, for books that are `c + b * index return` to the last digit. It shares P8's build, so it
    fails with it."""
    for name, line, fit in exact():
        assert fit["beta"] == pytest.approx(line.b, rel=0, abs=1e-6), name
        alpha = 252 * line.c + (line.b - 1) * 0.04
        assert fit["alpha_annualized"] == pytest.approx(alpha, rel=0, abs=1e-6), name
        if abs(line.b) >= 0.1:
            assert fit["r_squared"] == pytest.approx(1.0, rel=0, abs=1e-6), name


# --- P9 ---------------------------------------------------------------------------------------


def test_p9_every_book_day_is_a_point_with_its_phase(world: World) -> None:
    """P9: "`GET /portfolio/equity-curve` returns every book day with the `phase` that
    `fct_portfolio_daily` gives it, whether or not the comparison has a row for that day." """
    without_a_row = 0
    for exchange, built in world.items():
        expected = [(str(d), built.daily[d]["phase"]) for d in sorted(built.market.book)]
        assert [(p["date"], p["phase"]) for p in built.curve["points"]] == expected, exchange
        without_a_row += len(expected) - len(built.market.rows())
    assert without_a_row, "every book day has an index value here"


def test_p9_the_index_value_is_the_comparisons_or_null(world: World) -> None:
    """P9: "`benchmark_equity` is the comparison's for that day, and null where the comparison has
    no row." """
    for exchange, built in world.items():
        index = {str(r["date"]): r["benchmark_equity"] for r in built.comparison}
        for point in built.curve["points"]:
            value = index.get(point["date"])
            where = (exchange, point["date"])
            if value is None:
                assert point["benchmark_equity"] is None, where
            else:
                assert point["benchmark_equity"] == equals(value), where


def test_p9_example_e4_a_live_day_without_an_index_value_keeps_its_phase(examples: World) -> None:
    """E4: four points, all with phase `live`, and `benchmark_equity` null on the second and the
    third."""
    points = examples["XETR"].curve["points"]
    assert [p["date"] for p in points] == [str(d) for d in (MON, TUE, WED, THU)]
    assert [p["phase"] for p in points] == ["live"] * 4
    assert [p["benchmark_equity"] for p in points] == [
        equals(51.0 / 50.0),
        None,
        None,
        equals(53.0 / 50.0),
    ]


def test_p9_a_book_day_stored_since_the_last_build_is_a_point(later: Later) -> None:
    """P9: "returns every book day". Johannesburg's book gained days that neither mart has yet, so
    they have no phase and no index value. The days the marts do have keep theirs."""
    points = {p["date"]: p for p in later.stored["XJSE"].curve["points"]}
    assert list(points) == [str(d) for d in (MON, WED, THU, FRI, SAT, TUE2)]
    for day in (WED, SAT, TUE2):
        assert (points[str(day)]["phase"], points[str(day)]["benchmark_equity"]) == (None, None)
    assert [points[str(d)]["phase"] for d in (MON, THU, FRI)] == [
        "replay",
        "backfilled",
        "backfilled",
    ]


def test_p9_before_the_marts_are_built_both_are_null(db_engine: Engine) -> None:
    """P9: "Before the marts are first built, both are null on every day, as now." """
    store(db_engine, {"XETR": EXAMPLES["XETR"]})
    points = get(client(db_engine), "/portfolio/equity-curve", "XETR")["points"]
    assert [p["date"] for p in points] == [str(d) for d in (MON, TUE, WED, THU)]
    assert {(p["phase"], p["benchmark_equity"]) for p in points} == {(None, None)}


# --- Interface --------------------------------------------------------------------------------


def test_interface_both_marts_keep_their_columns_and_types(later: Later) -> None:
    """Interface: "The columns, their types and the grain of both marts stay as they are"."""
    assert later.columns == COLUMNS


def test_interface_both_marts_keep_their_grain(world: World) -> None:
    """Interface: one row for each date and exchange, and one for each exchange and phase."""
    for exchange, built in world.items():
        dates = [r["date"] for r in built.comparison]
        phases = [r["phase"] for r in built.decomposition]
        assert len(dates) == len(set(dates)), exchange
        assert len(phases) == len(set(phases)), exchange


def test_interface_the_endpoints_keep_their_fields(built: Callable[[str], World]) -> None:
    """Interface: "and so do the fields of `GET /portfolio/equity-curve` and
    `GET /portfolio/alpha-beta`". The second gives the decomposition's rows as they are."""
    for market in built("fits").values():
        assert set(market.curve) == {"points", "total_return", "max_drawdown", "sharpe"}
        for point in market.curve["points"]:
            assert set(point) == {
                "date",
                "equity",
                "daily_return",
                "turnover",
                "phase",
                "benchmark_equity",
                "horizon_equity",
            }
        assert set(market.alpha_beta) == {"phases"}
        served = {p["phase"]: p for p in market.alpha_beta["phases"]}
        assert set(served) == set(PHASES)
        for phase, stats in served.items():
            fit = market.fit(phase)
            assert set(stats) == {"phase", "n_days", *RATIOS}
            assert stats["n_days"] == fit["n_days"]
            for ratio in RATIOS:
                expected = None if fit[ratio] is None else equals(fit[ratio])
                assert stats[ratio] == expected, (phase, ratio)
