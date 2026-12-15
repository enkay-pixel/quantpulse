"""Spec tests for docs/specs/outside-information.md: the `quantpulse outside-info` command (P18,
P19, and the parts of P11 and P20 the command carries).

The command runs through `cli.main` with the seams the spec's "Seams for the tests" name replaced:
the study module's `get_engine` and `load_inputs` return a placeholder engine and synthetic frames,
its `fetch_factor_bars` (or the `fetch_daily_bars` that one looks up when called) is a recorder,
and its `train_final_model` is the fit recorder of `outside_information_world`. Nothing reaches a
database or the network (P20).

The command runs every market, so the synthetic world has all seven: XNYS and XJSE with four
origins each, the other five too short for `rolling_origins`. A few runs are shared between tests
(`first_run`, `reuse_run`, `failed_run`), since each runs the whole study.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import math
import os
import pathlib
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

import pandas as pd
import pytest
from outside_information_world import (
    ALL_FACTOR_TICKERS,
    ARMS,
    AS_OF_TEXT,
    CONTRAST_FIELDS,
    SEEDS,
    Fit,
    FitRecorder,
    Refusals,
    World,
    as_dates,
    assert_cells_hold,
    block_network,
    developer_outside_features,
    expected_cells,
    expected_origins,
    expected_summary,
    make_world,
    normal_text,
    offline_study,
    study,
)

from quantpulse import cli
from quantpulse.data.calendar import EXCHANGES

LONG = ("XNYS", "XJSE")  # the markets with origins
CODES = tuple(EXCHANGES)
COMMIT = "0123abc4567def"  # a made-up commit, for QUANTPULSE_COMMIT
ENGINE = mock.sentinel.engine  # what the stubbed get_engine returns; it can reach nothing
MISSING = "GLD"  # the factor series a broken fetch leaves out


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    block_network(monkeypatch)
    monkeypatch.delenv("QUANTPULSE_COMMIT", raising=False)


@functools.cache
def world() -> World:
    return make_world({c: 325 if c in LONG else 150 for c in CODES}, n_stocks=3, seed=4)


_TRUTH: dict[str, pd.DataFrame] = {}


def shared_truth(w: World, code: str) -> pd.DataFrame:
    """The study's own outside features for the command's world, computed once per market."""
    assert w is world()
    if code not in _TRUTH:
        _TRUTH[code] = developer_outside_features(w, code)
    return _TRUTH[code]


@functools.cache
def want_cells() -> pd.DataFrame:
    return expected_cells(world(), CODES, SEEDS, truth=shared_truth)


@dataclass
class Seams:
    """What the stubs saw during one command run."""

    recorder: FitRecorder
    refusals: Refusals = field(default_factory=Refusals)
    loads: list[tuple[Any, Any]] = field(default_factory=list)
    fetches: list[tuple[Any, ...]] = field(default_factory=list)


def fetch_bars(seams: Seams, leave_out: str | None = None) -> Callable[..., pd.DataFrame]:
    """A stand-in for `fetch_daily_bars(tickers, start, end)`, serving the world's factor bars."""

    def fetch(tickers: Any, start: Any, end: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        names = [tickers] if isinstance(tickers, str) else list(tickers)
        seams.fetches.append(tuple(names))
        bars = world().factor_bars
        keep = bars["ticker"].isin(names) & (bars["ticker"] != leave_out)
        return bars[keep].reset_index(drop=True)

    return fetch


@contextlib.contextmanager
def command_seams(
    fail: Callable[[Fit, list[Fit]], BaseException | None] | None = None,
    *,
    replace_fetch_factor_bars: bool = True,
    leave_out: str | None = None,
) -> Iterator[Seams]:
    """The study module's seams, as the spec's "Seams for the tests" describe them."""
    module = study()
    own_fetch_factor_bars = module.fetch_factor_bars
    seams = Seams(FitRecorder(world(), fail=fail, truth=shared_truth))

    def get_engine(*args: Any, **kwargs: Any) -> Any:
        return ENGINE

    def load_inputs(engine: Any, as_of: Any) -> tuple[pd.DataFrame, pd.DataFrame]:
        seams.loads.append((engine, as_of))
        return world().bars.copy(), world().page_views.copy()

    def fetch_factor_bars(start: Any, end: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        seams.fetches.append((start, end))
        return world().factor_bars.copy()

    with offline_study(seams.recorder) as refusals, contextlib.ExitStack() as stack:
        seams.refusals = refusals
        stack.enter_context(mock.patch.object(module, "get_engine", get_engine))
        stack.enter_context(mock.patch.object(module, "load_inputs", load_inputs))
        if replace_fetch_factor_bars:
            stack.enter_context(mock.patch.object(module, "fetch_factor_bars", fetch_factor_bars))
        else:  # the module's own fetch_factor_bars, on a stand-in for the fetch it makes
            own = own_fetch_factor_bars
            stack.enter_context(mock.patch.object(module, "fetch_factor_bars", own))
            fetch = fetch_bars(seams, leave_out)
            stack.enter_context(mock.patch.object(module, "fetch_daily_bars", fetch))
        yield seams


def command(out: pathlib.Path, *args: str) -> None:
    cli.main(["outside-info", "--as-of", AS_OF_TEXT, "--out", str(out), *args])


@dataclass
class Done:
    out: pathlib.Path
    seams: Seams


_RUNS: dict[str, Any] = {}


@pytest.fixture(autouse=True, scope="module")
def _shared_runs_last_one_session() -> Iterator[None]:
    """Mutation testing reruns these tests in forks of the process that ran them clean. A run kept
    from that session would hide every change to the code it ran, so each session starts with
    none."""
    for clear in (_RUNS.clear, _TRUTH.clear, want_cells.cache_clear, world.cache_clear):
        clear()
    yield
    for clear in (_RUNS.clear, _TRUTH.clear, want_cells.cache_clear, world.cache_clear):
        clear()


def first_run(tmp: pytest.TempPathFactory) -> Done:
    """A run into a folder that does not exist yet, with QUANTPULSE_COMMIT unset."""
    if "first" not in _RUNS:
        out = tmp.mktemp("outside-info") / "asof-2026-12-11"
        with command_seams() as seams:
            command(out)
        _RUNS["first"] = Done(out, seams)
    done: Done = _RUNS["first"]
    return done


def reuse_run(tmp: pytest.TempPathFactory) -> Done:
    """A second run into a folder holding only the first run's inputs/factor_bars.csv, with
    QUANTPULSE_COMMIT set."""
    if "reuse" not in _RUNS:
        first = first_run(tmp)
        out = tmp.mktemp("outside-info-reuse")
        (out / "inputs").mkdir()
        shutil.copy(first.out / "inputs" / "factor_bars.csv", out / "inputs" / "factor_bars.csv")
        with mock.patch.dict(os.environ, {"QUANTPULSE_COMMIT": COMMIT}), command_seams() as seams:
            command(out)
        _RUNS["reuse"] = Done(out, seams)
    done: Done = _RUNS["reuse"]
    return done


@dataclass
class Failed:
    out: pathlib.Path
    first_market: str
    error: BaseException
    cells_after_failure: pd.DataFrame
    summary_after_failure: bool
    rerun: Done


def failed_run(tmp: pytest.TempPathFactory) -> Failed:
    """A run whose first fit in its second market with origins raises, then a rerun into the same
    folder with QUANTPULSE_COMMIT set but empty."""
    if "failed" not in _RUNS:
        out = tmp.mktemp("outside-info-failed")

        def fail(fit: Fit, done: list[Fit]) -> BaseException | None:
            if done and fit.market != done[0].market:
                return RuntimeError("a fit in the second market failed")
            return None

        with command_seams(fail) as seams:
            try:
                command(out)
            except (RuntimeError, SystemExit) as exc:
                error: BaseException = exc
            else:
                raise AssertionError("P11: a fit raised and the command finished")
        first_market = seams.recorder.fits[0].market
        cells = pd.read_csv(out / "cells.csv")
        summary_written = (out / "summary.csv").exists()
        with mock.patch.dict(os.environ, {"QUANTPULSE_COMMIT": ""}), command_seams() as again:
            command(out)
        _RUNS["failed"] = Failed(out, first_market, error, cells, summary_written, Done(out, again))
    failed: Failed = _RUNS["failed"]
    return failed


def run_log(done: Done) -> str:
    return (done.out / "run.log").read_text()


# --------------------------------------------------------- P18: what the command refuses and reuses
@pytest.mark.parametrize("dropped", ["--as-of", "--out"])
def test_p18_as_of_and_out_are_required(
    dropped: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P18: "`quantpulse outside-info` requires `--as-of` and `--out`." Without either, the command
    stops at its arguments: nothing is loaded, fetched or fitted."""
    given = {"--as-of": AS_OF_TEXT, "--out": str(tmp_path / "out")}
    argv = ["outside-info"] + [
        part for flag, value in given.items() if flag != dropped for part in (flag, value)
    ]
    with command_seams() as seams, pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code != 0
    assert dropped in capsys.readouterr().err, "the error should name the missing argument"
    assert seams.loads == [] and seams.fetches == [] and seams.recorder.fits == []


def test_p18_refuses_an_out_that_holds_a_summary(tmp_path: pathlib.Path) -> None:
    """P18: "It refuses to run when `--out` already holds a `summary.csv`, so a finished run is
    never silently overwritten." The finished run's files are left as they were."""
    out = tmp_path / "finished"
    out.mkdir()
    (out / "summary.csv").write_text("a finished run's summary\n")
    (out / "cells.csv").write_text("a finished run's cells\n")
    with command_seams() as seams:
        try:
            command(out)
        except AssertionError:
            raise
        except (Exception, SystemExit):  # the spec leaves open how the refusal is raised
            pass
    assert (out / "summary.csv").read_text() == "a finished run's summary\n"
    assert (out / "cells.csv").read_text() == "a finished run's cells\n"
    assert seams.fetches == [] and seams.recorder.fits == []


def test_p18_reuses_saved_factor_bars_without_fetching(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P18: "It reuses `inputs/factor_bars.csv` in `--out` when present, rather than fetching
    again: the fetcher is not called.\""""
    first = first_run(tmp_path_factory)
    assert first.seams.fetches, "the first run, with no saved file, should have fetched"
    again = reuse_run(tmp_path_factory)
    assert again.seams.fetches == []
    assert len(again.seams.recorder.fits) == len(LONG) * 4 * len(SEEDS) * len(ARMS)


def test_p18_a_run_on_saved_factor_bars_matches_the_run_that_wrote_them(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P18: "A run that reuses that file gives the same `cells.csv` and `summary.csv` as the run
    that wrote it (its dates are read back as `datetime.date`, as the fetch returns them).\""""
    first, again = first_run(tmp_path_factory), reuse_run(tmp_path_factory)
    for name in ("cells.csv", "summary.csv"):
        pd.testing.assert_frame_equal(
            pd.read_csv(again.out / name),
            pd.read_csv(first.out / name),
            check_exact=False,
            rtol=1e-12,
            obj=name,
        )


def test_p18_an_empty_factor_series_stops_the_run_before_any_fit(tmp_path: pathlib.Path) -> None:
    """P18: "A factor series that comes back empty makes `fetch_factor_bars` raise, which stops
    the run before any fit: `train_final_model` is not called." The command's own
    `fetch_factor_bars` runs, on a fetcher that returns nothing for one ticker."""
    out = tmp_path / "out"
    with (
        command_seams(replace_fetch_factor_bars=False, leave_out=MISSING) as seams,
        pytest.raises((ValueError, SystemExit)) as exc,
    ):
        command(out)
    assert seams.fetches, "the fetcher was never reached"
    assert seams.recorder.fits == []
    if isinstance(exc.value, ValueError):
        assert isinstance(exc.value, study().EmptyFactorSeries)
        assert MISSING in str(exc.value)
    assert not (out / "summary.csv").exists()


def test_p18_fetch_factor_bars_raises_naming_the_empty_series() -> None:
    """P18 and the Interface: `fetch_factor_bars` "Raises EmptyFactorSeries, naming the ticker,
    when any series comes back empty", and `EmptyFactorSeries` is a `ValueError`."""
    module = study()
    assert issubclass(module.EmptyFactorSeries, ValueError)
    seams = Seams(FitRecorder(world()))
    with pytest.raises(module.EmptyFactorSeries, match=MISSING):
        module.fetch_factor_bars(
            dt.date(2025, 1, 1), dt.date(2026, 12, 11), fetch=fetch_bars(seams, MISSING)
        )


def test_p18_fetch_factor_bars_fetches_every_factor_through_the_modules_fetcher() -> None:
    """The Interface: "fetch=None means this module's fetch_daily_bars, looked up when called", and
    the result holds every market's factors (`USD_TICKERS` and `FACTOR_TICKERS`) in
    `fetch_daily_bars`' long shape."""
    module = study()
    seams = Seams(FitRecorder(world()))
    with mock.patch.object(module, "fetch_daily_bars", fetch_bars(seams)):
        bars = module.fetch_factor_bars(dt.date(2025, 1, 1), dt.date(2026, 12, 11))
    asked = {name for names in seams.fetches for name in names}
    assert asked >= set(ALL_FACTOR_TICKERS)
    assert set(bars["ticker"]) == set(ALL_FACTOR_TICKERS)
    assert {"ticker", "date", "close"} <= set(bars.columns)


def test_p18_fetch_factor_bars_returns_the_bars_from_start_to_end() -> None:
    """The Interface: `fetch_factor_bars(start: dt.date, end: dt.date, fetch=None)` fetches through
    `fetch_daily_bars(tickers, start, end)`, so what it returns covers `start` to `end`. The
    stand-in takes dates, as `fetch_daily_bars` does, and serves only the bars between them."""
    every = world().factor_bars.assign(date=as_dates(world().factor_bars["date"]))
    days = sorted(set(every["date"]))
    start, end = days[10], days[-10]

    def fetch(tickers: Any, first: Any, last: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        if not (isinstance(first, dt.date) and isinstance(last, dt.date)):
            raise TypeError(f"fetch_daily_bars takes dates, not {first!r} and {last!r}")
        lo, hi = pd.Timestamp(first).date(), pd.Timestamp(last).date()
        names = [tickers] if isinstance(tickers, str) else list(tickers)
        keep = every["ticker"].isin(names) & every["date"].between(lo, hi)
        return every[keep].reset_index(drop=True)

    bars = study().fetch_factor_bars(start, end, fetch=fetch)
    got = bars.assign(date=as_dates(bars["date"]))
    for ticker in ALL_FACTOR_TICKERS:
        mine = every[every["ticker"] == ticker]
        want = {d for d in mine["date"] if start <= d <= end}
        assert want, f"the world has no {ticker} bars in the window"
        missing = want - set(got.loc[got["ticker"] == ticker, "date"])
        assert not missing, f"{ticker}: {len(missing)} bars from {start} to {end} not returned"


# ---------------------------------------------------------------- P19: what the command writes
def test_p19_the_run_writes_its_files(tmp_path_factory: pytest.TempPathFactory) -> None:
    """P19: "It writes, into `--out`: `inputs/factor_bars.csv`; `cells.csv` ...; `summary.csv` ...;
    and `run.log`." The saved factor bars are the ones fetched."""
    first = first_run(tmp_path_factory)
    for name in ("inputs/factor_bars.csv", "cells.csv", "summary.csv", "run.log"):
        assert (first.out / name).is_file(), name
    saved = pd.read_csv(first.out / "inputs" / "factor_bars.csv")
    assert set(saved["ticker"]) == set(world().factor_bars["ticker"])


def test_p19_cells_csv_holds_every_cell(tmp_path_factory: pytest.TempPathFactory) -> None:
    """P19: "`cells.csv` (one row per market, origin, seed and arm, with origin date, forward IC
    and holdout IC)\"."""
    first = first_run(tmp_path_factory)
    assert_cells_hold(pd.read_csv(first.out / "cells.csv"), want_cells(), "P19")


def test_p19_cells_hold_when_the_fetch_serves_only_the_window_asked_for(
    tmp_path: pathlib.Path,
) -> None:
    """P19: "`cells.csv` (one row per market, origin, seed and arm, with origin date, forward IC
    and holdout IC)", with P7: "A factor value is its last close dated on or before the date it is
    needed for." The other command tests' fetch returns every factor bar whatever window it is
    asked for. A real fetch serves only `[start, end]`, so here the cells hold only when the
    command asks for a window that reaches every close the rules need."""
    full = world().factor_bars
    days = pd.Series(as_dates(full["date"]))
    with command_seams() as seams:

        def windowed(start: Any, end: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
            seams.fetches.append((start, end))
            keep = ((days >= start) & (days <= end)).to_numpy()
            return full[keep].reset_index(drop=True)

        with mock.patch.object(study(), "fetch_factor_bars", windowed):
            command(tmp_path / "out")
    assert len(seams.fetches) == 1, seams.fetches
    assert_cells_hold(pd.read_csv(tmp_path / "out" / "cells.csv"), want_cells(), "P19")


def csv_matches(actual: Any, expected: Any) -> bool:
    """A value read back from summary.csv against the rule's (None and NaN are written empty)."""
    missing = actual is None or (isinstance(actual, float) and math.isnan(actual)) or actual == ""
    if expected is None:
        return bool(missing)
    if isinstance(expected, bool):
        return str(actual).strip().lower() == str(expected).lower()
    if isinstance(expected, str):
        return str(actual) == expected
    if isinstance(expected, float) and math.isnan(expected):
        return bool(missing) or str(actual).lower() == "nan"
    try:
        value = float(actual)
    except (TypeError, ValueError):
        return False
    if isinstance(expected, int):
        return value == expected
    return math.isclose(value, expected, rel_tol=1e-6, abs_tol=1e-9)


def test_p19_summary_csv_holds_every_contrast_field(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P19: "`summary.csv` (one row per scope, group, role and measure, with every field of
    `Contrast`)\", each as the decision rule gives it."""
    first = first_run(tmp_path_factory)
    summary = pd.read_csv(first.out / "summary.csv")
    assert set(CONTRAST_FIELDS) <= set(summary.columns), set(CONTRAST_FIELDS) - set(summary.columns)
    expected = expected_summary(want_cells(), CODES)
    keys = [tuple(k) for k in summary[["scope", "group", "role", "measure"]].to_numpy()]
    assert len(set(keys)) == len(keys) and set(keys) == set(expected)
    wrong = []
    for key, row in zip(keys, summary.to_dict("records"), strict=True):
        for name, value in expected[key].items():
            if not csv_matches(row[name], value):
                wrong.append(f"{key} {name}: {row[name]!r}, the rule gives {value!r}")
    assert not wrong, "\n".join(wrong[:30])


def test_p19_cells_csv_is_written_as_each_market_finishes(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P19: `cells.csv` is "written as each market finishes, so if a later market fails `cells.csv`
    already holds every finished market's rows." The first fit of the second market with origins
    raises; the first market's rows are in the file, and nothing else is."""
    failed = failed_run(tmp_path_factory)
    assert "second market" in str(failed.error) or isinstance(failed.error, SystemExit)
    finished = want_cells()[want_cells()["market"] == failed.first_market]
    assert len(finished) == 4 * len(SEEDS) * len(ARMS)
    assert_cells_hold(failed.cells_after_failure, finished, "P19")
    assert not failed.summary_after_failure, "a failed run wrote summary.csv"


def test_p19_a_rerun_leaves_each_cell_once(tmp_path_factory: pytest.TempPathFactory) -> None:
    """P19: "A run starts `cells.csv` empty, so a rerun leaves each market, origin, seed and arm in
    it once." The failed run's folder is run again, to the end."""
    failed = failed_run(tmp_path_factory)
    assert len(failed.cells_after_failure) > 0, "the failed run left no rows to rerun over"
    assert_cells_hold(pd.read_csv(failed.out / "cells.csv"), want_cells(), "P19")


def test_p19_run_log_holds_as_of_commit_and_origin_dates(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P19: "`run.log` (as-of, commit, per-market origin dates, seconds)" and "When it is unset ...,
    `run.log` says `commit: unknown` and the run goes on.\""""
    text = run_log(first_run(tmp_path_factory))
    assert AS_OF_TEXT in text
    assert "commit: unknown" in text
    for code in LONG:
        origins = expected_origins(world(), code)
        assert len(origins) == 4, "the case is set up wrong"
        assert code in text
        for origin in origins:
            assert origin.date.isoformat() in text, f"{code} origin {origin.date}"


def test_p19_run_log_names_the_commit(tmp_path_factory: pytest.TempPathFactory) -> None:
    """P19: "The commit is the value of the environment variable `QUANTPULSE_COMMIT`.\""""
    text = run_log(reuse_run(tmp_path_factory))
    assert COMMIT in text
    assert "commit: unknown" not in text


def test_p19_an_empty_commit_is_unknown(tmp_path_factory: pytest.TempPathFactory) -> None:
    """P19: "When it is unset or empty, `run.log` says `commit: unknown` and the run goes on.\""""
    failed = failed_run(tmp_path_factory)
    assert "commit: unknown" in run_log(failed.rerun)
    assert (failed.out / "summary.csv").is_file(), "the run went on"


# ---------------------------------------------------------------- P11, P20 through the command
def test_p11_run_log_names_each_market_without_origins(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P11: a market too short for `rolling_origins` "is a market with no origins: the run goes on
    without it, and `run.log` names it.\""""
    first = first_run(tmp_path_factory)
    text = run_log(first)
    short = [c for c in CODES if c not in LONG]
    assert all(expected_origins(world(), c) == [] for c in short), "the case is set up wrong"
    for code in short:
        assert code in text, code
    assert (first.out / "summary.csv").is_file(), "the run went on"


def test_p20_the_command_reaches_data_only_through_its_seams(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """P20: "Factor bars, prices and page views come through the seams the Interface names." The
    command loads its inputs once through `load_inputs` with the engine `get_engine` gave, and
    calls nothing that reads a database or the network."""
    first = first_run(tmp_path_factory)
    assert first.seams.refusals.calls == []
    assert len(first.seams.loads) == 1
    engine, as_of = first.seams.loads[0]
    assert engine is ENGINE
    assert normal_text(as_of) == AS_OF_TEXT
