"""Spec tests for docs/specs/unscored-after-gap.md: a stock left unscored because of a missing day
is listed, not a failure.

`test_pN_...` tests property PN by storing prices and predictions and reading what
`predictions_cover_priced_listings()` says about them. Two kinds share the work:

- Most take one example or one edge that the spec names, with its figures written out.
- The `@given` tests draw whole markets. What the check should say about one is worked out by
  `judge`, which restates the spec's Terms on the same rows and nothing else.

The sessions are New York's up to Tuesday 2026-12-22 unless a test says otherwise, and `ago(5)` is
the one five sessions before it. Each listing has a prediction for the day before too, so a test in
which nobody is scored still has an older session in the table.
"""

import datetime as dt
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, NamedTuple

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from index_return_world import clear
from sqlalchemy import Engine, create_engine, insert, text

from quantpulse.data.calendar import trading_days
from quantpulse.db import Prediction, Price, UniverseMember
from quantpulse.monitoring.status import market_status
from quantpulse.orchestration import assets, catchup

pytestmark = pytest.mark.integration

DAY = dt.date(2026, 12, 22)
NEXT_DAY = dt.date(2026, 12, 23)
#: After DAY, and a session on no exchange.
SATURDAY = dt.date(2026, 12, 26)
THANKSGIVING = dt.date(2026, 11, 26)
#: How many sessions before DAY a listing has traded for, unless a test says otherwise.
HISTORY = 70
#: "for `n` equal to 1, 5, 21 or 63"
STARTS = (1, 5, 21, 63)


# --- Markets as stored -------------------------------------------------------------------------


@cache
def sessions(exchange: str) -> list[dt.date]:
    return trading_days(dt.date(2025, 11, 3), DAY, exchange)


def ago(n: int, exchange: str = "XNYS") -> dt.date:
    """The day `n` places before DAY on the exchange's calendar."""
    return sessions(exchange)[-1 - n]


def ticker(i: int, exchange: str = "XNYS") -> str:
    return f"{exchange[1:]}{i:02d}"


def tickers(numbers: Sequence[int], exchange: str = "XNYS") -> list[str]:
    return [ticker(i, exchange) for i in numbers]


@dataclass(frozen=True)
class Listing:
    ticker: str
    bars: frozenset[dt.date]
    scored: frozenset[dt.date]
    active: bool = True
    version: str = "1"


Market = Sequence[Listing]


def listing(
    i: int,
    *,
    lacks: Collection[int] = (),
    since: int = HISTORY,
    also: Collection[dt.date] = (),
    scored: bool = True,
    on: dt.date = DAY,
    active: bool = True,
    exchange: str = "XNYS",
) -> Listing:
    """A listing with a bar on every session from `since` sessions ago, except those it `lacks`,
    and on the days in `also`. It was scored the day before, and when `scored` also `on` the day."""
    days = {ago(n, exchange) for n in range(since + 1) if n not in lacks}
    yesterday = ago(1, exchange)
    return Listing(
        ticker(i, exchange),
        frozenset(days | set(also)),
        frozenset({yesterday, on} if scored else {yesterday}),
        active,
    )


@pytest.fixture(scope="module")
def db(test_db_url: str) -> Iterator[Engine]:
    engine = create_engine(test_db_url)
    clear(engine)
    try:
        yield engine
    finally:
        clear(engine)
        engine.dispose()


SCORED_AT = dt.datetime(2026, 12, 23, 0, 0, tzinfo=dt.UTC)
BEFORE_SCORING = SCORED_AT - dt.timedelta(hours=1)
AFTER_SCORING = SCORED_AT + dt.timedelta(hours=1)


def store(engine: Engine, markets: Mapping[str, Market], late: Collection[str] = ()) -> None:
    """Replace everything stored with these markets. The bars of the `late` tickers arrived after
    the scoring."""
    members, bars, predictions = [], [], []
    for exchange, market in markets.items():
        for x in market:
            members.append(
                {
                    "ticker": x.ticker,
                    "asset_type": "stock",
                    "exchange": exchange,
                    "active": x.active,
                }
            )
            arrived = AFTER_SCORING if x.ticker in late else BEFORE_SCORING
            bars += [bar(x.ticker, day, arrived) for day in x.bars]
            predictions += [
                {
                    "ticker": x.ticker,
                    "date": day,
                    "model_version": x.version,
                    "score": 0.0,
                    "created_at": SCORED_AT,
                }
                for day in x.scored
            ]
    with engine.begin() as conn:
        for table in ("predictions", "prices", "universe"):
            conn.execute(text(f"DELETE FROM {table}"))
        for model, rows in ((UniverseMember, members), (Price, bars), (Prediction, predictions)):
            if rows:
                conn.execute(insert(model), rows)


def bar(name: str, day: dt.date, arrived: dt.datetime) -> dict[str, Any]:
    price = dict.fromkeys(("open", "high", "low", "close"), 100.0)
    return {
        "ticker": name,
        "date": day,
        **price,
        "volume": 1000,
        "source": "yfinance",
        "ingested_at": arrived,
    }


# --- What the check says -----------------------------------------------------------------------


class Report(NamedTuple):
    passed: bool
    metadata: dict[str, Any]

    def count(self, exchange: str = "XNYS") -> Any:
        """P2's number, or None when the check gives none."""
        return self.metadata.get(f"{exchange}/unscored_listings")

    def after_gap(self, exchange: str = "XNYS") -> Any:
        """P3's list, or None when the check gives none."""
        return self.metadata.get(f"{exchange}/unscored_after_gap")

    def entries(self, exchange: str = "XNYS") -> list[str]:
        """The market's entries in `short`."""
        return [e for e in self.metadata.get("short", []) if e.startswith(f"{exchange} ")]

    def about(self, exchange: str) -> tuple[Any, Any, list[str]]:
        return self.count(exchange), self.after_gap(exchange), self.entries(exchange)


def check() -> Report:
    result = assets.predictions_cover_priced_listings()
    return Report(result.passed, {k: v.value for k, v in (result.metadata or {}).items()})


def named(entry: str) -> list[str]:
    """The tickers an entry names, in its order."""
    return re.findall(r"\b[A-Z]{3}\d\d\b", entry)


def assert_entry(entry: str, start: str, scored: str, after_gap: int, names: Sequence[str]) -> None:
    """P5's entry: how it starts, the two figures it contains after that, and whom it names."""
    assert entry.startswith(start)
    rest = entry.removeprefix(start)
    assert re.search(rf"(?<!\d){scored} scored\b", rest), entry
    assert re.search(rf"(?<!\d){after_gap} after a gap\b", rest), entry
    assert named(rest) == list(names), entry


# --- What it should say, from the Terms --------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    day: dt.date  # the checked session
    priced: int
    unscored: list[str]
    after_gap: list[str]  # the unscored listings a gap explains

    @property
    def left_out(self) -> list[str]:
        """The unscored listings no gap explains."""
        return [t for t in self.unscored if t not in self.after_gap]

    @property
    def scored(self) -> int:
        return self.priced - len(self.unscored)

    @property
    def passes(self) -> bool:
        """P1, in whole numbers: at most one is left out and at least 80% are scored."""
        return len(self.left_out) <= 1 and 5 * self.scored >= 4 * self.priced


def judge(market: Market, exchange: str) -> Verdict | None:
    """The Terms on one market's rows, or None when P6 skips the market."""
    active = [x for x in market if x.active]
    scored_days = {day for x in market for day in x.scored}
    if not active or not scored_days:
        return None
    day = max(scored_days)
    priced = [x for x in active if day in x.bars]
    unscored = sorted((x for x in priced if day not in x.scored), key=lambda x: x.ticker)
    traded = {d for x in active for d in x.bars}
    days = [d for d in sessions(exchange) if d in traded]
    starts = []
    if day in days:
        k = days.index(day)
        starts = [days[k - n] for n in STARTS if k >= n]
    return Verdict(
        day,
        len(priced),
        [x.ticker for x in unscored],
        [x.ticker for x in unscored if any(d > min(x.bars) and d not in x.bars for d in starts)],
    )


# --- The spec's examples -----------------------------------------------------------------------

EVEN = range(0, 50, 2)
ODD = range(1, 50, 2)


def new_york(
    after_gap: int = 0, back: int = 5, left_out: int = 0, size: int = 50, **about: Any
) -> list[Listing]:
    """The examples' market. Its unscored listings alternate by ticker: the first odd numbers lack
    the bar `back` sessions earlier, and the first even ones are as `about` says."""
    unscored = {i: listing(i, lacks=(back,), scored=False) for i in ODD[:after_gap]}
    unscored |= {i: listing(i, scored=False, **about) for i in EVEN[:left_out]}
    return [unscored.get(i) or listing(i) for i in range(size)]


class Example(NamedTuple):
    market: list[Listing]
    passes: bool
    count: int
    after_gap: list[str]


EXAMPLES = {
    "E1": Example(new_york(7), True, 0, tickers(ODD[:7])),
    "E2": Example(new_york(7, left_out=1), True, 1, tickers(ODD[:7])),
    "E3": Example(new_york(7, left_out=2), False, 2, tickers(ODD[:7])),
    "E4": Example(new_york(10, back=21), True, 0, tickers(ODD[:10])),
    "E5": Example(new_york(11, back=21), False, 0, tickers(ODD[:11])),
    "E6": Example(new_york(left_out=17), False, 17, []),
    "E7": Example(new_york(left_out=2, lacks=(4,)), False, 2, []),
    "E8": Example(new_york(left_out=2, since=3), False, 2, []),
}
each_example = pytest.mark.parametrize("case", EXAMPLES.values(), ids=EXAMPLES)


# --- Markets drawn at random -------------------------------------------------------------------

#: The days a gap is counted from, and their neighbours.
NEAR = [1, 2, 4, 5, 6, 20, 21, 22, 62, 63, 64]
#: Days on no exchange's calendar.
SATURDAYS = [dt.date(2026, 9, 26), dt.date(2026, 11, 21), dt.date(2026, 12, 19)]


@st.composite
def markets(draw: st.DrawFn, exchange: str = "XNYS") -> list[Listing]:
    """Up to twelve listings. Any of them may be inactive, new, unscored, or without some bars, and
    there are up to two days on which no active one traded. The newest scored day is usually DAY,
    and some may have a bar for the session after it already.

    A listing's first bar is always on a session: the spec doesn't say what a bar before that, on a
    day off the calendar, would change."""
    mostly = st.sampled_from([True, True, True, False])
    shut = draw(st.sets(st.sampled_from(NEAR), max_size=2))
    on = DAY if draw(mostly) else SATURDAY
    market = []
    for i in range(draw(st.integers(1, 12))):
        active = draw(st.sampled_from([True] * 7 + [False]))
        lacks = draw(st.sets(st.sampled_from(NEAR), max_size=3)) | (shut if active else set())
        priced = draw(st.sampled_from([True] * 7 + [False]))
        if on == DAY and not priced:
            lacks |= {0}
        found = listing(
            i,
            lacks=lacks,
            since=draw(st.sampled_from([HISTORY, HISTORY, HISTORY, *NEAR, 0])),
            scored=draw(mostly),
            on=on,
            active=active,
            exchange=exchange,
        )
        if found.bars:
            extra = draw(st.sets(st.sampled_from([*SATURDAYS, NEXT_DAY])))
            if on == SATURDAY and priced:
                extra |= {SATURDAY}
            extra = {d for d in extra if d > min(found.bars)}
            found = replace(found, bars=found.bars | extra)
        market.append(found)
    return market


def drawn(examples: int) -> Callable[[Any], Any]:
    """Each example is a few round trips to Postgres, so there are not many of them."""
    return settings(max_examples=examples)


#: The night the spec is about, in small: two unscored after a gap and one left out of 16, so 81%
#: were scored and it passes.
SMALL = new_york(2, left_out=1, size=16)
#: A second one left out of 21, so 81% again, and it fails. One more was scored in spite of its gap,
#: and there are days nobody traded.
SHORT = [
    replace(x, bars=x.bars - {ago(3), ago(30)})
    for x in [*new_york(2, back=6, left_out=2, size=20), listing(20, lacks=STARTS)]
]


# --- P1: when it fails -------------------------------------------------------------------------


@each_example
def test_p1_each_example_passes_or_fails_as_the_spec_says(db: Engine, case: Example) -> None:
    """P1: "`predictions_cover_priced_listings` fails when, for some market, either of these holds,
    and passes otherwise". E1 to E8."""
    store(db, {"XNYS": case.market})
    assert check().passed is case.passes


@drawn(40)
@given(st.integers(2, 60).flatmap(lambda n: st.tuples(st.just(n), st.integers(0, n - 1))))
@example((5, 1))  # exactly 80%
@example((5, 2))
@example((10, 2))  # exactly 80%
@example((10, 3))
@example((35, 7))  # exactly 80%
@example((35, 8))
@example((50, 10))  # exactly 80%, E4's share
@example((50, 11))
@example((4, 1))
@example((9, 2))  # 77.8%
@example((11, 2))  # 81.8%
def test_p1_fewer_than_80_percent_scored_fails_whatever_the_reason(
    db: Engine, sizes: tuple[int, int]
) -> None:
    """P1: "fewer than 80% (`catchup.MIN_COVERAGE`) of the priced listings were scored, whatever the
    reason. Exactly 80% passes." A gap explains every unscored listing here, so nothing but the
    share can fail the check."""
    priced, unscored = sizes
    gone = [listing(i, since=6, lacks=(5,), scored=False) for i in range(unscored)]
    store(db, {"XNYS": gone + [listing(i, since=6) for i in range(unscored, priced)]})
    report = check()
    assert report.count() == 0
    assert report.passed is (5 * (priced - unscored) >= 4 * priced)


@pytest.mark.parametrize(("left_out", "passes"), [(0, True), (1, True), (2, False)])
def test_p1_one_listing_may_be_left_out_and_two_may_not(
    db: Engine, left_out: int, passes: bool
) -> None:
    """P1: "more than one unscored listing is not explained by a gap (the allowance of one is
    today's)". Of 50 listings, so the share stays at 96% or more."""
    store(db, {"XNYS": new_york(left_out=left_out)})
    report = check()
    assert report.count() == left_out
    assert report.passed is passes


def test_p1_one_listing_left_out_of_four_fails(db: Engine) -> None:
    """P1: the allowance of one doesn't excuse a market of which 75% was scored."""
    store(db, {"XNYS": new_york(left_out=1, size=4)})
    report = check()
    assert not report.passed
    (entry,) = report.entries()
    start = "XNYS 2026-12-22: 1 listing(s) with a bar not scored"
    assert_entry(entry, start, "3 of 4", after_gap=0, names=["NYS00"])


@pytest.mark.parametrize("failing", ["XJSE", "XNYS", "XSWX"])
def test_p1_one_failing_market_fails_the_check(db: Engine, failing: str) -> None:
    """P1: "fails when, for some market, either of these holds". Whichever of three it is."""
    world = {
        exchange: [
            listing(i, scored=exchange != failing or i > 2, exchange=exchange) for i in range(20)
        ]
        for exchange in ("XJSE", "XNYS", "XSWX")
    }
    store(db, world)
    report = check()
    assert not report.passed
    assert {e: report.count(e) for e in world} == {e: 3 if e == failing else 0 for e in world}


@drawn(60)
@given(markets())
@example(SMALL)
@example(SHORT)
def test_p1_fails_exactly_when_the_terms_say(db: Engine, market: list[Listing]) -> None:
    """P1, on drawn markets: "fails when ... either of these holds, and passes otherwise"."""
    store(db, {"XNYS": market})
    verdict = judge(market, "XNYS")
    assert check().passed is (verdict is None or verdict.passes)


def test_p1_inactive_listings_count_neither_way(db: Engine) -> None:
    """Terms: "Apart from the checked session, they count active listings only". Four of five
    active ones are scored, which is 80%; three inactive ones with a bar and no score would make it
    less. Then three of four are, and six inactive ones with a score would make it more."""
    unscored = [listing(i, scored=False, active=False) for i in range(5, 8)]
    store(db, {"XNYS": new_york(left_out=1, size=5) + unscored})
    report = check()
    assert report.passed
    assert report.count() == 1

    scored = [listing(i, active=False) for i in range(4, 10)]
    store(db, {"XNYS": new_york(left_out=1, size=4) + scored})
    report = check()
    assert not report.passed
    (entry,) = report.entries()
    start = "XNYS 2026-12-22: 1 listing(s) with a bar not scored"
    assert_entry(entry, start, "3 of 4", after_gap=0, names=["NYS00"])


def test_p1_a_score_without_a_bar_does_not_raise_the_share(db: Engine) -> None:
    """Terms: "Priced: has a bar on the checked session." The 80% is a share of those. Three of four
    are scored here, and so are six listings that have no bar that day."""
    without_bar = [listing(i, lacks=(0,)) for i in range(4, 10)]
    store(db, {"XNYS": new_york(left_out=1, size=4) + without_bar})
    report = check()
    assert not report.passed
    (entry,) = report.entries()
    start = "XNYS 2026-12-22: 1 listing(s) with a bar not scored"
    assert_entry(entry, start, "3 of 4", after_gap=0, names=["NYS00"])


def test_p1_the_checked_session_may_come_from_an_inactive_listing(db: Engine) -> None:
    """Terms: "the newest session any of the market's listings has a prediction for, active or not".
    Only an inactive one is scored for DAY, so all five active ones were left out of it."""
    store(db, {"XNYS": [listing(i, scored=i == 5, active=i != 5) for i in range(6)]})
    report = check()
    assert not report.passed
    assert report.count() == 5
    (entry,) = report.entries()
    start = "XNYS 2026-12-22: 5 listing(s) with a bar not scored"
    assert_entry(entry, start, "0 of 5", after_gap=0, names=tickers(range(5)))


# --- P2, P3, P4: who is counted, and who is listed apart ---------------------------------------


@each_example
def test_p2_the_number_counts_those_no_gap_explains(db: Engine, case: Example) -> None:
    """P2: "`<exchange>/unscored_listings` stays a number. It counts the unscored listings that no
    gap explains." E1 to E8."""
    store(db, {"XNYS": case.market})
    count = check().count()
    assert type(count) is int
    assert count == case.count


@each_example
def test_p3_the_list_holds_those_a_gap_explains(db: Engine, case: Example) -> None:
    """P3: "`<exchange>/unscored_after_gap` is new. It holds the tickers of the unscored listings a
    gap explains, sorted, and is an empty list when there are none." E1 to E8."""
    store(db, {"XNYS": case.market})
    assert check().after_gap() == case.after_gap


def test_p3_only_a_bar_missing_1_5_21_or_63_sessions_earlier_explains(db: Engine) -> None:
    """Terms: "an unscored listing that, for `n` equal to 1, 5, 21 or 63, has no bar on
    `s[k - n]`". Listing number n lacks the bar n sessions earlier and no other."""
    store(db, {"XNYS": [listing(0), *(listing(n, lacks=(n,), scored=False) for n in range(1, 70))]})
    report = check()
    assert report.after_gap() == ["NYS01", "NYS05", "NYS21", "NYS63"]
    assert report.count() == 65


def test_p3_a_bar_missing_longer_ago_than_63_sessions_explains_nothing(db: Engine) -> None:
    """Terms: 63 is the furthest back that counts. One listing lacks every session from 64 to 269
    back, which takes in half a year and a year, and has its first bar before them."""
    absent = listing(1, since=270, lacks=range(64, 270), scored=False)
    store(db, {"XNYS": [listing(0, since=270), absent, *(listing(i) for i in range(2, 20))]})
    report = check()
    assert report.after_gap() == []
    assert report.count() == 1


def test_p3_a_day_before_the_first_bar_is_not_a_gap(db: Engine) -> None:
    """Terms: "where `s[k - n]` is after the listing's first bar". Listing number n has its first
    bar n sessions earlier and every one since."""
    store(db, {"XNYS": [listing(99), *(listing(n, since=n, scored=False) for n in range(70))]})
    report = check()
    assert report.after_gap() == []
    assert report.count() == 70


def test_p3_a_young_listing_can_have_a_gap(db: Engine) -> None:
    """Terms, the other side of the first bar: the missing day is the session right after it. The
    listings with odd numbers are as young and lack nothing."""
    young = [listing(n, since=n + 1, lacks=(n,), scored=False) for n in STARTS]
    whole = [listing(n + 1, since=n + 1, scored=False) for n in STARTS]
    store(db, {"XNYS": [listing(0), *young, *whole]})
    report = check()
    assert report.after_gap() == ["NYS01", "NYS05", "NYS21", "NYS63"]
    assert report.count() == 4


@pytest.mark.parametrize("back_since", [0, 62], ids=["back today", "back 62 sessions ago"])
def test_p3_a_first_bar_before_a_long_absence_still_counts(db: Engine, back_since: int) -> None:
    """Terms: "the listing's first bar" is its first ever. These traded for five sessions, stopped
    for weeks, and came back, so the bar 63 sessions earlier is missing and not too early."""
    away = range(back_since + 1, 90)
    store(
        db,
        {
            "XNYS": [
                listing(i, since=94, lacks=away if i in (3, 4) else (), scored=i not in (3, 4))
                for i in range(20)
            ]
        },
    )
    report = check()
    assert report.after_gap() == ["NYS03", "NYS04"]
    assert report.count() == 0


@pytest.mark.parametrize("trader", [0, 49], ids=["a scored one", "an unscored one"])
def test_p3_a_day_on_which_one_listing_traded_explains_the_others(db: Engine, trader: int) -> None:
    """Terms: a session is a day "on which at least one of the market's active listings has a bar".
    One has here, scored or not, and the other 49 lack it. P1 still fails: 10 of 50 were scored."""
    market = [listing(i, lacks=() if i == trader else (5,), scored=i < 10) for i in range(50)]
    store(db, {"XNYS": market})
    report = check()
    assert report.after_gap() == tickers([i for i in range(10, 50) if i != trader])
    assert report.count() == (trader == 49)
    assert not report.passed


@pytest.mark.parametrize(("since", "wrapped"), [(40, 22), (12, 8)])
def test_p3_a_market_with_a_short_history_has_no_earlier_sessions(
    db: Engine, since: int, wrapped: int
) -> None:
    """Terms: `s[k - n]` is one of the market's sessions, so an `n` that reaches back past the first
    one explains nothing. Counted from the other end of the list instead, 63 before the last of 41
    sessions is the one 22 before it, and 21 before the last of 13 is the one 8 before it."""
    lacks = {1: (5,), 2: (wrapped,)}
    market = [
        listing(i, since=since, lacks=lacks.get(i, ()), scored=i not in lacks) for i in range(20)
    ]
    store(db, {"XNYS": market})
    report = check()
    assert report.after_gap() == ["NYS01"]
    assert report.count() == 1


def test_p3_days_are_counted_from_the_checked_session_not_the_newest_bar(db: Engine) -> None:
    """Terms: "The checked session is `s[k]`." The next session's bars are stored already and not
    scored yet. Counted from that one, the bar 4 sessions back would be 5 back, and the one 5 back
    would be 6."""
    lacks = {1: (5,), 2: (4,), 3: (20,), 4: (21,)}
    market = [
        listing(i, lacks=lacks.get(i, ()), also=(NEXT_DAY,), scored=i not in lacks)
        for i in range(30)
    ]
    store(db, {"XNYS": market})
    report = check()
    assert report.after_gap() == ["NYS01", "NYS04"]
    assert report.count() == 2


@pytest.mark.parametrize("shut", [1, 3, 5])
@pytest.mark.parametrize("delisted", [False, True], ids=["no bar at all", "an inactive one's bar"])
def test_p3_a_day_nobody_traded_explains_nothing_and_is_not_counted(
    db: Engine, shut: int, delisted: bool
) -> None:
    """E9: "A weekday on the calendar on which no active listing has a bar ... is not a session. It
    explains nothing, and the days before it are counted as if it were not there."

    With that day left out, the day 6 places back on the calendar is 5 sessions earlier. An
    inactive listing's bar doesn't make it a session."""
    unscored = {1: (shut, 6), 2: (shut,), 3: (shut, 4), 4: (shut, 7)}
    market = [
        listing(i, lacks=unscored.get(i, (shut,)), scored=i not in unscored) for i in range(30)
    ]
    if delisted:
        market.append(listing(30, scored=False, active=False))
    store(db, {"XNYS": market})
    report = check()
    assert report.after_gap() == ["NYS01"]
    assert report.count() == 3


@pytest.mark.parametrize(
    ("exchange", "closed", "back"),
    [
        ("XNYS", dt.date(2026, 12, 19), 5),  # a Saturday
        ("XNYS", THANKSGIVING, 21),
        ("XJSE", dt.date(2026, 12, 16), 5),  # a public holiday there and nowhere else
        ("XJSE", dt.date(2026, 11, 4), 63),  # local elections, declared seven weeks before
    ],
)
def test_p3_bars_on_a_day_off_the_calendar_do_not_make_it_a_session(
    db: Engine, exchange: str, closed: dt.date, back: int
) -> None:
    """E9: "The same goes for a day off the calendar that has bars." All but one listing have a bar
    on it. Counted, it would move every day before it by one place."""
    at, off_by_one = ago(back, exchange), ago(back - 1, exchange)
    assert at < closed, "the day must lie among the sessions that are counted"
    lacks = {1: (back,), 2: (back - 1,)}
    market = [
        listing(
            i,
            lacks=lacks.get(i, ()),
            also=() if i == 3 else (closed,),
            scored=i not in (1, 2, 3),
            exchange=exchange,
        )
        for i in range(30)
    ]
    assert at not in market[1].bars and off_by_one not in market[2].bars
    store(db, {exchange: market})
    report = check()
    assert report.after_gap(exchange) == [ticker(1, exchange)]
    assert report.count(exchange) == 2


def test_p3_a_checked_session_off_the_calendar_explains_nothing(db: Engine) -> None:
    """Terms: "If it is not one of these dates, no gap explains anything." The market was scored for
    a Saturday, on which every listing has a bar. Seven unscored ones lack days that would explain
    them on any session."""
    lacks = (0, *STARTS, 4, 20, 62)
    store(
        db,
        {
            "XNYS": [
                listing(
                    i, lacks=lacks if i < 7 else (), also=(SATURDAY,), scored=i >= 7, on=SATURDAY
                )
                for i in range(50)
            ]
        },
    )
    report = check()
    assert report.after_gap() == []
    assert report.count() == 7
    assert not report.passed


def test_p3_a_market_without_a_single_session_explains_nothing(db: Engine) -> None:
    """Terms: "If it is not one of these dates, no gap explains anything." Here there are no such
    dates at all: every bar the market has is on one Saturday, for which it was scored. Two of its
    20 listings were left out, and the check fails with an entry that names them."""
    market = [listing(i, scored=i > 1, on=SATURDAY) for i in range(20)]
    store(db, {"XNYS": [replace(x, bars=frozenset({SATURDAY})) for x in market]})
    report = check()
    assert report.after_gap() == []
    assert report.count() == 2
    assert not report.passed
    (entry,) = report.entries()
    start = "XNYS 2026-12-26: 2 listing(s) with a bar not scored"
    assert_entry(entry, start, "18 of 20", after_gap=0, names=["NYS00", "NYS01"])


def test_p3_a_missing_bar_that_arrives_explains_nothing_any_more(db: Engine) -> None:
    """E10: "In E1 the seven bars are stored later, and the check runs again before the stocks are
    scored. They are no longer explained, so the count is 7 and the check fails.\""""
    store(db, {"XNYS": EXAMPLES["E1"].market})
    assert check().passed

    with db.begin() as conn:
        conn.execute(insert(Price), [bar(t, ago(5), AFTER_SCORING) for t in tickers(ODD[:7])])
    report = check()
    assert not report.passed
    assert report.count() == 7
    assert report.after_gap() == []


def test_p3_a_listing_without_a_bar_on_the_day_is_not_listed(db: Engine) -> None:
    """Terms: "Unscored: priced, with no prediction for the checked session." Two listings have
    neither a bar nor a prediction that day, and one of them lacks the bar 5 sessions earlier."""
    lacks = {1: (0, 5), 2: (0,), 3: (5,)}
    store(
        db,
        {"XNYS": [listing(i, lacks=lacks.get(i, ()), scored=i == 0 or i > 3) for i in range(20)]},
    )
    report = check()
    assert report.after_gap() == ["NYS03"]
    assert report.count() == 0


@drawn(60)
@given(markets())
@example(SMALL)
@example(SHORT)
def test_p3_the_list_is_what_the_terms_say(db: Engine, market: list[Listing]) -> None:
    """P2 and P3 on drawn markets: the number and the list follow from the stored rows."""
    store(db, {"XNYS": market})
    verdict = judge(market, "XNYS")
    report = check()
    if verdict is None:
        assert (report.count(), report.after_gap()) == (None, None)
    else:
        assert report.after_gap() == verdict.after_gap
        assert report.count() == len(verdict.left_out)


@drawn(40)
@given(markets())
@example(SMALL)
@example(SHORT)
def test_p4_the_number_and_the_list_add_up_to_the_unscored(
    db: Engine, market: list[Listing]
) -> None:
    """P4: "P2's count and the length of P3's list add up to the number of unscored listings. A
    scored listing is in neither, whatever days it lacks.\""""
    store(db, {"XNYS": market})
    verdict = judge(market, "XNYS")
    report = check()
    if verdict is not None:
        scored = {x.ticker for x in market if verdict.day in x.scored}
        listed = report.after_gap()
        assert listed is not None
        assert report.count() + len(listed) == len(verdict.unscored)
        assert scored.isdisjoint(listed)


def test_p4_a_scored_listing_is_in_neither_whatever_it_lacks(db: Engine) -> None:
    """P4: "A scored listing is in neither, whatever days it lacks." Ten lack all four days a gap is
    counted from, and were scored all the same: five of them by another model version."""
    market = [listing(i, lacks=STARTS if i < 10 else ()) for i in range(20)]
    market[:5] = [replace(x, version="2") for x in market[:5]]
    store(db, {"XNYS": market})
    report = check()
    assert report.passed
    assert report.count() == 0
    assert report.after_gap() == []


# --- P5: the entry of a market that fails ------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "unscored", "scored", "after_gap", "names"),
    [
        ("E3", 9, "41 of 50", 7, tickers(EVEN[:2])),
        ("E5", 11, "39 of 50", 11, []),
        ("E6", 17, "33 of 50", 0, tickers(EVEN[:8])),
    ],
)
def test_p5_the_entry_says_how_many_why_and_who(
    db: Engine, case: str, unscored: int, scored: str, after_gap: int, names: list[str]
) -> None:
    """P5: "An entry starts `<exchange> <date>: <u> listing(s) with a bar not scored`, where `u` is
    all the unscored listings, explained or not. After that it contains `<s> of <p> scored` ... and
    `<g> after a gap` ... It names no listing a gap explains." E3, E5 and E6."""
    store(db, {"XNYS": EXAMPLES[case].market})
    (entry,) = check().metadata["short"]
    start = f"XNYS 2026-12-22: {unscored} listing(s) with a bar not scored"
    assert_entry(entry, start, scored, after_gap, names)


@pytest.mark.parametrize("left_out", [7, 8, 9])
def test_p5_the_entry_names_the_first_eight(db: Engine, left_out: int) -> None:
    """P5: "It names the listings no gap explains, sorted by ticker: all of them up to eight, and
    only the first eight when there are more." Nine others are unscored after a gap."""
    store(db, {"XNYS": new_york(9, left_out=left_out)})
    (entry,) = check().entries()
    start = f"XNYS 2026-12-22: {9 + left_out} listing(s) with a bar not scored"
    assert_entry(entry, start, f"{41 - left_out} of 50", 9, tickers(EVEN[:left_out][:8]))


def test_p5_each_failing_market_has_one_entry_and_a_passing_one_none(db: Engine) -> None:
    """P5: "`short` has one entry for each market that fails and none for a market that passes."
    New York fails on both counts at once, and still has one entry."""
    store(
        db,
        {
            "XNYS": new_york(7, left_out=9),
            "XJSE": [listing(i, scored=i > 0, exchange="XJSE") for i in range(20)],
            "XLON": [listing(i, scored=i > 1, exchange="XLON") for i in range(20)],
        },
    )
    report = check()
    assert len(report.metadata["short"]) == 2
    new, lon = report.entries("XNYS"), report.entries("XLON")
    assert (len(new), len(lon)) == (1, 1)
    start = "XNYS 2026-12-22: 16 listing(s) with a bar not scored"
    assert_entry(new[0], start, "34 of 50", 7, tickers(EVEN[:8]))
    start = "XLON 2026-12-22: 2 listing(s) with a bar not scored"
    assert_entry(lon[0], start, "18 of 20", 0, ["LON00", "LON01"])


@pytest.mark.parametrize("case", ["E1", "E2", "E4"])
def test_p5_there_is_no_short_when_every_market_passes(db: Engine, case: str) -> None:
    """P5: "When no market fails, `short` is absent, as today.\""""
    store(db, {"XNYS": EXAMPLES[case].market})
    assert "short" not in check().metadata


@drawn(60)
@given(markets())
@example(SMALL)
@example(SHORT)
def test_p5_the_entry_follows_from_the_terms(db: Engine, market: list[Listing]) -> None:
    """P5 on drawn markets, every figure and name in it."""
    store(db, {"XNYS": market})
    verdict = judge(market, "XNYS")
    report = check()
    if verdict is None or verdict.passes:
        assert "short" not in report.metadata
        return
    (entry,) = report.metadata["short"]
    start = f"XNYS {verdict.day}: {len(verdict.unscored)} listing(s) with a bar not scored"
    scored = f"{verdict.scored} of {verdict.priced}"
    assert_entry(entry, start, scored, len(verdict.after_gap), verdict.left_out[:8])


# --- P6: markets with nothing to judge ---------------------------------------------------------


@pytest.mark.parametrize("why", ["no predictions", "no active listing", "no listing"])
def test_p6_a_market_with_nothing_to_judge_is_skipped(db: Engine, why: str) -> None:
    """P6: "A market with no predictions, or with no active listing, is skipped, as today: it has no
    entry under any of these names." New York beside it is judged as ever."""
    market = [listing(i, scored=i > 5, lacks=(5,), exchange="XJSE") for i in range(20)]
    if why == "no predictions":
        market = [replace(x, scored=frozenset()) for x in market]
    elif why == "no active listing":
        market = [replace(x, active=False) for x in market]
    else:
        market = []
    store(db, {"XJSE": market, "XNYS": EXAMPLES["E1"].market})
    report = check()
    assert report.passed
    assert not [k for k in report.metadata if k.startswith("XJSE/")]
    assert report.after_gap() == EXAMPLES["E1"].after_gap


def test_p6_a_market_without_a_bar_on_the_day_passes_with_nothing_listed(db: Engine) -> None:
    """P6: "A market that has both, but no priced listing on its checked session, passes with 0 and
    an empty list." Half of its listings were scored for a day on which none has a bar."""
    store(db, {"XNYS": [listing(i, lacks=(0, 1, 5), scored=i < 10) for i in range(20)]})
    report = check()
    assert report.passed
    assert report.count() == 0
    assert report.after_gap() == []


# --- P7: markets don't affect each other -------------------------------------------------------


def beside(what: str, exchange: str) -> list[Listing]:
    """Another market, and what about it could reach New York's figures."""
    if what == "trades when New York does not":
        return [listing(i, exchange=exchange) for i in range(20)]
    if what == "has a newer scored session":
        return [listing(i, also=(NEXT_DAY,), on=NEXT_DAY, exchange=exchange) for i in range(20)]
    if what == "lacks the same days and was not scored":
        return [listing(i, lacks=(3, 6), scored=i > 15, exchange=exchange) for i in range(20)]
    return [listing(i, scored=i > 15, active=False, exchange=exchange) for i in range(20)]


@pytest.mark.parametrize("other", ["XJSE", "XSWX"])
@pytest.mark.parametrize(
    "what",
    [
        "trades when New York does not",
        "has a newer scored session",
        "lacks the same days and was not scored",
        "has no active listing",
    ],
)
def test_p7_another_market_changes_nothing(db: Engine, what: str, other: str) -> None:
    """P7: "Markets don't affect each other. Adding bars, gaps or predictions in one changes no
    value of another."

    No New York listing has a bar three places back on the calendar, so the day six places back is
    5 sessions earlier. The other market, which comes before New York by name or after it, trades
    on that day and on Thanksgiving."""
    unscored = {1: (3, 6), 2: (3, 6), 3: (3, 6), 4: (3, 5), 5: (3, 22), 6: (3, 21)}
    market = [listing(i, lacks=unscored.get(i, (3,)), scored=i not in unscored) for i in range(20)]
    store(db, {"XNYS": market})
    alone = check()
    assert alone.after_gap() == ["NYS01", "NYS02", "NYS03", "NYS05"]
    assert alone.count() == 2
    assert len(alone.entries()) == 1

    store(db, {"XNYS": market, other: beside(what, other)})
    assert check().about("XNYS") == alone.about("XNYS")


@drawn(40)
@given(st.fixed_dictionaries({e: markets(e) for e in ("XJSE", "XNYS", "XSWX")}))
def test_p7_each_market_is_judged_on_its_own_rows(
    db: Engine, world: dict[str, list[Listing]]
) -> None:
    """P7 on three drawn markets at once: each has the values its own rows give it, and the check
    passes when all three do."""
    store(db, world)
    report = check()
    passes = []
    for exchange, market in world.items():
        verdict = judge(market, exchange)
        if verdict is None:
            assert report.about(exchange) == (None, None, [])
            continue
        passes.append(verdict.passes)
        assert report.count(exchange) == len(verdict.left_out), exchange
        assert report.after_gap(exchange) == verdict.after_gap, exchange
        assert len(report.entries(exchange)) == (not verdict.passes), exchange
    assert report.passed is all(passes)


# --- P8: what must not change ------------------------------------------------------------------


@each_example
def test_p8_unscored_listings_still_returns_them_all(db: Engine, case: Example) -> None:
    """P8: "`catchup.unscored_listings` returns what it returns today, explained or not. So
    `quantpulse status` and the late-bars re-score don't change." E1 to E8, and what the status
    command names."""
    store(db, {"XNYS": case.market})
    everyone = [x.ticker for x in case.market if DAY not in x.scored]
    assert catchup.unscored_listings(DAY, "XNYS") == everyone
    assert market_status(db, "XNYS").unscored == tuple(everyone)


def test_p8_a_late_bar_is_scored_again_after_a_gap_too(db: Engine) -> None:
    """P8, for the late-bars re-score: a listing whose bar arrived after the scoring is asked for
    again, whether or not it also lacks a day. One whose bar was there in time is not."""
    late = ["NYS00", "NYS01", "NYS03"]  # the first was left out, the others lack a day
    store(db, {"XNYS": new_york(7, left_out=2)}, late=late)
    assert catchup.unscored_listings(DAY, "XNYS", late=True) == late
    assert catchup.rescore_candidate("XNYS") == (DAY, late)


# --- Interface ---------------------------------------------------------------------------------


def test_interface_the_check_stays_non_blocking() -> None:
    """Interface: "The check stays non-blocking.\""""
    (spec,) = assets.predictions_cover_priced_listings.check_specs
    assert spec.blocking is False
