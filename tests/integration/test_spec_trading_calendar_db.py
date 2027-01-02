"""Spec tests: stored features on the trading calendar, P17 and P18.

Written from docs/specs/trading-calendar.md alone.

P17 stores made-up markets in the disposable test database, refreshes their features and compares
the stored rows with the plain reference version of the spec in `tests/trading_calendar_world.py`.

P18 stores feature rows of the current version and of the old one on chosen days, and checks what
each production reader answers. The five the spec names are read the way they are used: the API
through its endpoint, `quantpulse status` through the line it prints, the asset check by running
it, and the morning check by running the script itself with `docker_stand_in.py` in docker's place.

The versions are written out here, `v2` for the current and `v1` for the old, so that no test reads
them from the code.
"""

import datetime as dt
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

import quantpulse
from quantpulse.api.app import create_app
from quantpulse.api.deps import engine_dep, session_dep
from quantpulse.data.calendar import EXCHANGES
from quantpulse.data.ingest import BAR_COLUMNS, upsert_prices
from quantpulse.data.universe import UniverseEntry, sync_universe
from quantpulse.db import Feature, ModelRun, Prediction
from quantpulse.features.store import refresh_features
from quantpulse.ml import pipeline, portfolio, registry
from quantpulse.monitoring.drift import run_drift_check
from quantpulse.monitoring.status import market_lines, market_status
from quantpulse.orchestration import assets
from trading_calendar_world import (
    FEATURES,
    ClosedBar,
    Market,
    Stock,
    assert_same_keys,
    assert_values,
    keys_of,
    markets,
    reference_features,
)

pytestmark = pytest.mark.integration

CURRENT, OLD = "v2", "v1"
PROJECT_ROOT = Path(__file__).parents[2]

#: Each example empties the tables itself, so one database can serve all of a test's examples.
ONE_DATABASE = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])


def empty(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE prices, features, predictions, model_runs, universe CASCADE"))


# ---- P17
def store_bars(engine: Engine, bars: pd.DataFrame) -> None:
    rows = [
        [b.ticker, b.date, b.close, b.close, b.close, b.close, b.volume, "yfinance"]
        for b in bars.itertuples()
    ]
    with Session(engine) as session, session.begin():
        upsert_prices(session, pd.DataFrame(rows, columns=BAR_COLUMNS))


def store_markets(engine: Engine, stored: Sequence[Market]) -> pd.DataFrame:
    """The markets' listings and bars, and the bars as one frame."""
    empty(engine)
    entries = [
        UniverseEntry(stock.name, "stock", exchange=str(market.code))
        for market in stored
        for stock in market.stocks
    ]
    with Session(engine) as session, session.begin():
        sync_universe(session, entries)
    bars = pd.concat([market.bars() for market in stored], ignore_index=True)
    store_bars(engine, bars)
    return bars


def store_old_rows(engine: Engine, bars: pd.DataFrame) -> None:
    """An old row for each stock's every third bar, some on days that have a current row and some
    on days that do not, with values no refresh would compute."""
    rows = [
        Feature(ticker=t, date=d, feature_version=OLD, values={"ret_1": float(i), "gone": 1.0})
        for i, (t, d) in enumerate(keys_of(bars))
        if i % 3 == 0
    ]
    with Session(engine) as session, session.begin():
        session.add_all(rows)


def old_rows(engine: Engine) -> dict[tuple[str, dt.date], tuple[Any, ...]]:
    """Every stored old row, with the number of the transaction that last wrote it."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT ticker, date, values, created_at, xmin::text FROM features "
                "WHERE feature_version = :v"
            ),
            {"v": OLD},
        ).all()
    return {(r[0], r[1]): tuple(r[2:]) for r in rows}


def current_rows(engine: Engine) -> pd.DataFrame:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT ticker, date, values FROM features WHERE feature_version = :v"),
            {"v": CURRENT},
        ).all()
    for row in rows:
        assert sorted(row[2]) == sorted(FEATURES)
    return pd.DataFrame(
        [[row[0], row[1], *(row[2][name] for name in FEATURES)] for row in rows],
        columns=["ticker", "date", *FEATURES],
    )


def assert_stored(engine: Engine, bars: pd.DataFrame) -> None:
    """The current rows are exactly those of P1 to P6 for these bars."""
    want, stored = reference_features(bars), current_rows(engine)
    assert_same_keys(keys_of(stored), want)
    assert_values(stored, want, FEATURES)


#: A gap, bars on a closed day, a closure the calendar library does not know, days on which a whole
#: market has no bar, and a market too young for a row, side by side.
SEVERAL_MARKETS = (
    Market(
        "XLON",
        (Stock("AAA.L"), Stock("GAP.L", missing=frozenset({70, 71}), seed=1)),
        start=dt.date(2023, 7, 3),
    ),
    Market(
        "XPAR",
        (Stock("AAA.PA", seed=2), Stock("BBB.PA", seed=3)),
        start=dt.date(2023, 7, 3),
        closed=(ClosedBar(dt.date(2023, 12, 25)),),
    ),
    Market(
        "XJSE",
        (Stock("AAA.JO", seed=4), Stock("BBB.JO", missing=frozenset({90}), seed=5)),
        start=dt.date(2023, 7, 3),
        closed=(ClosedBar(dt.date(2023, 12, 15), change=1.04, volume=2_000_000),),
    ),
    Market(
        "XNYS",
        (Stock("AAA", seed=6), Stock("BBB", seed=7)),
        start=dt.date(2023, 7, 3),
        absent=frozenset({75, 76}),
    ),
    Market("XSWX", (Stock("NEW.SW", seed=8),), days=20, start=dt.date(2023, 12, 1)),
)


@st.composite
def several_markets(draw: st.DrawFn) -> tuple[Market, ...]:
    codes = draw(st.permutations(sorted(EXCHANGES)))[: draw(st.integers(1, 3))]
    return tuple(draw(markets(codes=(code,), days=(66, 90), tag=code)) for code in codes)


@settings(ONE_DATABASE, max_examples=8)
@given(stored=several_markets())
@example(stored=SEVERAL_MARKETS)
def test_p17_the_refresh_stores_the_spec_s_rows_and_leaves_the_old_ones(
    db_engine: Engine, stored: tuple[Market, ...]
) -> None:
    """P17: "`refresh_features` with `v2` stores the rows of P1-P6 for every market with active
    listings, and leaves every stored `v1` row as it was." """
    bars = store_markets(db_engine, stored)
    store_old_rows(db_engine, bars)
    before = old_rows(db_engine)
    assert before

    refresh_features(db_engine, CURRENT)

    assert_stored(db_engine, bars)
    assert old_rows(db_engine) == before


def test_p17_a_market_with_no_active_listing_gets_no_rows(db_engine: Engine) -> None:
    """P17: "for every market with active listings". The other markets get theirs as usual."""
    bars = store_markets(db_engine, SEVERAL_MARKETS)
    store_old_rows(db_engine, bars)
    before = old_rows(db_engine)
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE universe SET active = false WHERE exchange = 'XJSE'"))

    refresh_features(db_engine, CURRENT)

    assert_stored(db_engine, bars[bars["exchange"] != "XJSE"])
    assert old_rows(db_engine) == before


def test_p17_a_bar_that_arrives_late_is_stored_with_the_next_refresh(db_engine: Engine) -> None:
    """P17 with P13's "a bar that arrives late repairs the rows it had left out": the rows a gap
    left out are stored by the first refresh after the missing bars arrive."""
    held = SEVERAL_MARKETS[0]
    whole = replace(held, stocks=tuple(replace(s, missing=frozenset()) for s in held.stocks)).bars()
    bars = store_markets(db_engine, [held])
    assert len(whole) == len(bars) + 2
    refresh_features(db_engine, CURRENT)
    assert_stored(db_engine, bars)

    store_bars(db_engine, whole)
    refresh_features(db_engine, CURRENT)

    assert_stored(db_engine, whole)


# ---- P18: what is stored, and what each reader should answer
FIRST_DAY = dt.date(2024, 7, 1)
SPAN = 50  # days a drawn market's rows fall on: longer than the scoring check looks back
LOOK_BACK = 30  # days the check looks back from the newest feature date for dates never scored
LAG_ALLOWED = 4  # days predictions may be behind the features before the check calls it stale


def day(k: int) -> dt.date:
    return FIRST_DAY + dt.timedelta(days=k)


@dataclass(frozen=True)
class Stored:
    """The days one market has rows on, counted from FIRST_DAY."""

    current: frozenset[int] = frozenset()
    old: frozenset[int] = frozenset()
    scored: frozenset[int] = frozenset()

    @property
    def latest(self) -> dt.date | None:
        """The market's stored-feature date: its newest current row, whatever the old ones say."""
        return day(max(self.current)) if self.current else None

    @property
    def unscored(self) -> int:
        """Current feature dates in the window that no prediction covers."""
        since = max(self.current) - LOOK_BACK
        return sum(k >= since and k not in self.scored for k in self.current)


def stored(current: Sequence[int], old: Sequence[int], scored: Sequence[int]) -> Stored:
    return Stored(frozenset(current), frozenset(old), frozenset(scored))


#: An old row newer than every current one, which moves the newest date.
OLD_IS_NEWER = stored([30, 31, 32], [30, 31, 32, 40], [30, 31, 32])
#: Old rows on dates without current ones, inside the window, which look like dates never scored.
OLD_BETWEEN = stored([20, 25, 32], [21, 22, 26], [20, 25, 32])
#: Only old rows, as on the evening of the deploy before the first refresh.
ONLY_OLD = stored([], [30, 31, 32], [30, 31, 32])
#: An old row far ahead, which moves the window past a date that really was not scored.
OLD_HIDES_A_HOLE = stored([5, 10, 12], [49], [5, 12])
#: Old and current rows on the same dates, as after the first refresh.
BOTH = stored([30, 31, 32], [30, 31, 32], [30, 31, 32])
NAMED: dict[str, Stored] = {
    "XNYS": OLD_IS_NEWER,
    "XJSE": OLD_BETWEEN,
    "XLON": ONLY_OLD,
    "XPAR": OLD_HIDES_A_HOLE,
    "XETR": BOTH,
    "XSWX": stored([30], [], [30]),
    "XAMS": stored([], [], []),
}

days_stored = st.frozensets(st.integers(0, SPAN - 1), max_size=6)
layouts = st.dictionaries(
    st.sampled_from(sorted(EXCHANGES)),
    st.builds(Stored, current=days_stored, old=days_stored, scored=days_stored),
    min_size=1,
    max_size=3,
)


def store_layout(engine: Engine, layout: Mapping[str, Stored]) -> None:
    """The layout without its old rows. Two listings a market, and the rows on either of them."""
    empty(engine)
    names = {code: (f"A.{code}", f"B.{code}") for code in layout}
    with Session(engine) as session, session.begin():
        sync_universe(
            session,
            [UniverseEntry(t, "stock", exchange=code) for code, ts in names.items() for t in ts],
        )
    add_features(engine, CURRENT, {code: held.current for code, held in layout.items()})
    with Session(engine) as session, session.begin():
        session.add_all(
            Prediction(ticker=names[code][k % 2], date=day(k), model_version="1", score=0.01)
            for code, held in layout.items()
            for k in held.scored
        )


def add_features(engine: Engine, version: str, days: Mapping[str, frozenset[int]]) -> None:
    values = dict.fromkeys(FEATURES, 0.5)
    with Session(engine) as session, session.begin():
        session.add_all(
            Feature(
                ticker=f"{'AB'[k % 2]}.{code}", date=day(k), feature_version=version, values=values
            )
            for code, ks in days.items()
            for k in ks
        )


def add_old_rows(engine: Engine, layout: Mapping[str, Stored]) -> None:
    add_features(engine, OLD, {code: held.old for code, held in layout.items()})


# ---- P18: the API and `quantpulse status`
@pytest.fixture
def client(db_engine: Engine) -> TestClient:
    def session() -> Iterator[Session]:
        with Session(db_engine) as opened:
            yield opened

    app = create_app()
    app.dependency_overrides[engine_dep] = lambda: db_engine
    app.dependency_overrides[session_dep] = session
    return TestClient(app)


def api_dates(client: TestClient, codes: Sequence[str]) -> dict[str, str | None]:
    answers = {}
    for code in codes:
        response = client.get("/freshness", params={"exchange": code})
        assert response.status_code == 200, response.text
        answers[code] = response.json()["latest_feature_date"]
    return answers


@settings(ONE_DATABASE, max_examples=25)
@given(layout=layouts)
@example(layout=NAMED)
def test_p18_the_api_s_feature_date_ignores_old_rows(
    db_engine: Engine, client: TestClient, layout: dict[str, Stored]
) -> None:
    """P18: "the API's `latest_feature_date`". "With a stored `v1` row newer than every `v2` row, or
    on a date without `v2` rows, each gives the answer it gives without that row." With no `v2`
    row the date "reads as empty"."""
    want = {code: held.latest and str(held.latest) for code, held in layout.items()}
    store_layout(db_engine, layout)
    assert api_dates(client, list(layout)) == want
    add_old_rows(db_engine, layout)
    assert api_dates(client, list(layout)) == want


def status_dates(engine: Engine, codes: Sequence[str]) -> dict[str, tuple[dt.date | None, str]]:
    """The feature date in each market's status, and as its first line prints it."""
    answers = {}
    for code in codes:
        status = market_status(engine, code)
        printed = re.findall(r"\| features (\S+) \|", market_lines(status)[0])
        assert len(printed) == 1, market_lines(status)[0]
        answers[code] = (status.features, printed[0])
    return answers


@settings(ONE_DATABASE, max_examples=25)
@given(layout=layouts)
@example(layout=NAMED)
def test_p18_the_status_feature_date_ignores_old_rows(
    db_engine: Engine, layout: dict[str, Stored]
) -> None:
    """P18: "the feature date in `quantpulse status`", with and without `v1` rows."""
    want = {code: (held.latest, str(held.latest)) for code, held in layout.items()}
    store_layout(db_engine, layout)
    assert status_dates(db_engine, list(layout)) == want
    add_old_rows(db_engine, layout)
    assert status_dates(db_engine, list(layout)) == want


# ---- P18: the `predictions_are_current` check
@pytest.fixture
def check(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict[str, Any]]:
    """Run the check on the test database: whether it passed, and its metadata as plain values."""
    monkeypatch.setattr(assets, "get_engine", lambda: db_engine)
    monkeypatch.setattr(assets, "get_session", lambda: Session(db_engine))

    def run() -> dict[str, Any]:
        result: Any = assets.predictions_are_current()
        values = {key: item.value for key, item in (result.metadata or {}).items()}
        return {"passed": result.passed, **values}

    return run


def named_stale(answer: Mapping[str, Any], code: str) -> bool:
    return any(code in line for line in answer.get("stale", []))


@settings(ONE_DATABASE, max_examples=40)
@given(layout=layouts)
@example(layout=NAMED)
@example(layout={"XNYS": OLD_IS_NEWER})
@example(layout={"XNYS": OLD_BETWEEN})
@example(layout={"XNYS": OLD_HIDES_A_HOLE})
@example(layout={"XNYS": ONLY_OLD, "XETR": BOTH})
def test_p18_the_predictions_check_ignores_old_rows(
    db_engine: Engine, check: Callable[[], dict[str, Any]], layout: dict[str, Stored]
) -> None:
    """P18: "the two queries behind the `predictions_are_current` check" read only `v2` rows, so it
    "gives the answer it gives without" the `v1` ones. The lag and the number of dates never scored
    are worked out here from the days stored."""
    store_layout(db_engine, layout)
    without_old = check()
    add_old_rows(db_engine, layout)
    assert check() == without_old

    stale = set()
    for code, held in layout.items():
        if not held.scored:
            continue  # no predictions and never a champion: nothing is owed yet
        if held.latest is None:
            stale.add(code)
            continue
        lag = (held.latest - day(max(held.scored))).days
        assert without_old[f"{code}/lag_days"] == lag
        assert without_old[f"{code}/unscored_days"] == held.unscored
        if lag > LAG_ALLOWED or held.unscored:
            stale.add(code)
    assert {code for code in layout if named_stale(without_old, code)} == stale
    assert without_old["passed"] is not bool(stale)


@pytest.mark.parametrize("promoted", [True, False])
@pytest.mark.parametrize("old", [[], [30, 31, 32], [45]], ids=["none", "same days", "newer"])
def test_p18_a_market_with_predictions_and_no_current_rows_is_stale(
    db_engine: Engine, check: Callable[[], dict[str, Any]], old: list[int], promoted: bool
) -> None:
    """P18: "A market with predictions and no `v2` rows is reported by `predictions_are_current` as
    stale; the check does not raise." Whatever old rows it has, whether or not a model was ever
    promoted there, and beside a market that is up to date and is not named."""
    layout = {"XLON": stored([], old, [30, 31, 32]), "XETR": BOTH}
    store_layout(db_engine, layout)
    add_old_rows(db_engine, layout)
    if promoted:
        with Session(db_engine) as session, session.begin():
            session.add(ModelRun(run_type="train", exchange="XLON", decision="promoted"))

    answer = check()

    assert answer["passed"] is False
    assert named_stale(answer, "XLON") and not named_stale(answer, "XETR")
    assert (answer["XETR/lag_days"], answer["XETR/unscored_days"]) == (0, 0)


# ---- P18: the morning check's script
SCRIPT = PROJECT_ROOT / "scripts" / "check-daily-pipeline.sh"


def printed_by_the_script(
    folder: Path, database: str, version_in_the_package: str | None = None
) -> dict[str, str]:
    """Run a copy of the script and return the feature date it prints for each market.

    The copy differs in one line, the folder it works in. `docker` and `osascript` are stand-ins,
    found first on the path. `version_in_the_package` replaces the package's `FEATURE_VERSION` for
    every program the script runs in a container.
    """
    source = SCRIPT.read_text()
    assert not re.search(r"\bPATH=|/docker\b", source), "the script would reach the real docker"
    source, replaced = re.subn(r"(?m)^REPO=.*$", f'REPO="{folder}"', source)
    assert replaced == 1
    script = folder / SCRIPT.name
    script.write_text(source)

    programs = folder / "bin"
    programs.mkdir()
    stand_in = Path(__file__).with_name("docker_stand_in.py")
    for name, body in {
        "docker": f'exec "{sys.executable}" -I "{stand_in}" "$@"',
        "osascript": "exit 0",
    }.items():
        (programs / name).write_text(f"#!/bin/sh\n{body}\n")
        (programs / name).chmod(0o755)

    package = Path(quantpulse.__file__).parents[1]
    python_path = [str(package)]
    if version_in_the_package is not None:
        # Python imports a module of this name at every start, before the program itself.
        (folder / "patched").mkdir()
        (folder / "patched" / "sitecustomize.py").write_text(
            "import quantpulse.features\n"
            "import quantpulse.features.engineering\n"
            f"quantpulse.features.FEATURE_VERSION = {version_in_the_package!r}\n"
            f"quantpulse.features.engineering.FEATURE_VERSION = {version_in_the_package!r}\n"
        )
        python_path.insert(0, str(folder / "patched"))

    problems = folder / "problems"
    problems.touch()
    environment = {
        **os.environ,
        "DATABASE_URL": database,
        "HOME": str(folder),
        "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": os.pathsep.join(python_path),
        "STAND_IN_PROBLEMS": str(problems),
    }
    assert shutil.which("docker", path=environment["PATH"]) == str(programs / "docker")
    ran = subprocess.run(
        ["bash", str(script)], env=environment, capture_output=True, text=True, timeout=120
    )
    said = f"{ran.stdout}\n{ran.stderr}"
    assert problems.read_text() == "", f"{problems.read_text()}\n{said}"
    # Whether it reports a stall (exit 1) depends on today's date, which is not what is read here.
    assert ran.returncode in (0, 1), said
    lines = re.findall(r"(?m)^\s+(X[A-Z]{3})\b.*\| features (\S+) \|", ran.stdout)
    assert len(lines) == len(dict(lines)) == len(EXCHANGES), said
    return dict(lines)


def test_p18_the_morning_check_prints_the_current_feature_date(
    db_engine: Engine, test_db_url: str, tmp_path: Path
) -> None:
    """P18: "the feature date printed by `scripts/check-daily-pipeline.sh`", with an old row newer
    than every current one, old rows between them, and old rows only ("none")."""
    store_layout(db_engine, NAMED)
    add_old_rows(db_engine, NAMED)
    want = {code: str(held.latest or "none") for code, held in NAMED.items()}
    assert printed_by_the_script(tmp_path, test_db_url) == want


def test_p18_the_morning_check_takes_the_version_from_the_package(
    db_engine: Engine, test_db_url: str, tmp_path: Path
) -> None:
    """P18: the script "takes the version from the package rather than a copy of it". With another
    version in the package of the container it asks, it prints that version's dates."""
    store_layout(db_engine, NAMED)
    add_old_rows(db_engine, NAMED)
    other = {"XNYS": 35, "XJSE": 10, "XPAR": 20, "XAMS": 1}
    add_features(db_engine, "v-other", {code: frozenset({k}) for code, k in other.items()})
    want = {code: str(day(other[code])) if code in other else "none" for code in EXCHANGES}
    assert printed_by_the_script(tmp_path, test_db_url, "v-other") == want


# ---- P18: the readers that filtered before
@pytest.fixture
def champion(monkeypatch: pytest.MonkeyPatch) -> None:
    """A champion that forecasts the same for every row."""
    monkeypatch.setattr(
        registry, "load_champion", lambda exchange=None: (object(), SimpleNamespace(version="7"))
    )
    monkeypatch.setattr(registry, "predict_with", lambda booster, frame: np.zeros(len(frame)))


@pytest.mark.usefixtures("champion")
@pytest.mark.parametrize("score", [pipeline.score_latest, portfolio.score_history])
@pytest.mark.parametrize(
    "held", [OLD_IS_NEWER, OLD_BETWEEN, ONLY_OLD, BOTH], ids=["newer", "between", "only", "both"]
)
def test_p18_scoring_reads_only_current_rows(
    db_engine: Engine, score: Callable[..., int], held: Stored
) -> None:
    """P18: "Every production reader of stored features reads only `FEATURE_VERSION` rows": nightly
    scoring and the replay write predictions for the current rows and no others."""
    layout = {"XNYS": replace(held, scored=frozenset())}
    store_layout(db_engine, layout)
    add_old_rows(db_engine, layout)
    with Session(db_engine) as session, session.begin():
        score(db_engine, session, exchange="XNYS")
    with db_engine.connect() as conn:
        rows = conn.execute(text("SELECT ticker, date FROM predictions")).all()
    assert sorted(map(tuple, rows)) == sorted((f"{'AB'[k % 2]}.XNYS", day(k)) for k in held.current)


def test_p18_the_drift_check_reads_only_current_rows(db_engine: Engine) -> None:
    """P18: "Every production reader": the drift report is the one it gives without the old rows,
    dated at the newest current row."""
    store_layout(db_engine, {"XNYS": Stored()})
    rng = np.random.default_rng(3)

    def rows(version: str, ks: range, shift: float) -> list[Feature]:
        return [
            Feature(
                ticker=ticker,
                date=day(k),
                feature_version=version,
                values={name: float(rng.normal(shift)) for name in FEATURES},
            )
            for k in ks
            for ticker in ("A.XNYS", "B.XNYS")
        ]

    reports = []
    for added in (rows(CURRENT, range(80), 0.0), rows(OLD, range(40, 95), 5.0)):
        with Session(db_engine) as session, session.begin():
            session.add_all(added)
        with Session(db_engine) as session:
            reports.append(run_drift_check(db_engine, session, exchange="XNYS"))
            session.rollback()
    assert reports[0].asof == day(79)
    assert len(reports[0].features) == len(FEATURES)
    assert reports[1] == reports[0]
