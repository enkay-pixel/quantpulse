"""Spec tests for docs/specs/outside-information.md: production untouched and the inputs (P1-P9).

Each test quotes the property it checks. Values come from the spec's rules, restated in
`outside_information_world` (the reference functions), or from worked examples E1-E4, never from
running the code under test. Everything is synthetic: no database, no network (P20).
"""

from __future__ import annotations

import ast
import bisect
import datetime as dt
import json
import math
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from outside_information_world import (
    LEVEL_FACTORS,
    NAN,
    bar_frame,
    block_network,
    business_days,
    factors_for,
    features,
    make_world,
    market_bars,
    reference_attention,
    reference_exposures,
    reference_outside_features,
    reference_ranks,
)

from quantpulse.data.calendar import EXCHANGES
from quantpulse.features.engineering import (
    FEATURE_COLUMNS,
    FEATURE_VERSION,
    feature_columns_for,
)

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "quantpulse"
NEW_MODULES = ("quantpulse.features.outside", "quantpulse.ml.outside_information")
TODAYS_COLUMNS = [
    "ret_1",
    "ret_5",
    "ret_21",
    "mom_63",
    "vol_21",
    "vol_63",
    "ma_ratio_21",
    "ma_ratio_63",
    "volume_z_21",
    "ret_5_cs_rank",
    "ret_21_cs_rank",
    "mom_63_cs_rank",
    "ma_ratio_21_cs_rank",
]
DAY = dt.timedelta(days=1)
T = dt.date(2026, 6, 15)
FACTORS = factors_for("XJSE")  # usd ZAR=X, oil BNO, gold GLD, rates ^TNX


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    block_network(monkeypatch)


# ---------------------------------------------------------------- P1: production is untouched
def _package_of(path: Path) -> str:
    return ".".join(path.relative_to(PACKAGE.parent).with_suffix("").parts[:-1])


def _imported_names(path: Path, package: str) -> set[str]:
    """Every module a file imports, relative imports resolved, plus strings naming a module."""
    tree = ast.parse(path.read_text(), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                module = f"{base}.{node.module}" if node.module else base
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names.add(node.value)
    return names


@pytest.mark.source_text
def test_p1_no_production_module_imports_the_study() -> None:
    """P1: "No module under `quantpulse/ml/` (except `outside_information.py`),
    `quantpulse/orchestration/` or `quantpulse/api/` imports `quantpulse.features.outside` or
    `quantpulse.ml.outside_information`."
    """
    files = [
        p
        for folder in ("ml", "orchestration", "api")
        for p in sorted((PACKAGE / folder).rglob("*.py"))
        if p != PACKAGE / "ml" / "outside_information.py"
    ]
    assert len(files) > 20, "the scan found too few modules to mean anything"
    offenders = {
        str(p.relative_to(ROOT)): sorted(
            n for n in _imported_names(p, _package_of(p)) if n.startswith(NEW_MODULES)
        )
        for p in files
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, f"production modules import the study: {offenders}"


def test_p1_the_import_scan_sees_each_form_of_import(tmp_path: Path) -> None:
    """P1, checking the scan itself: absolute, `from` and relative imports, and a module named in
    a string (importlib), are each seen."""
    forms = [
        "import quantpulse.ml.outside_information\n",
        "from quantpulse.features import outside\n",
        "from quantpulse.features.outside import outside_features\n",
        "from . import outside_information\n",
        "from .outside_information import pooled\n",
        "from ..features import outside\n",
        "import importlib\nimportlib.import_module('quantpulse.ml.outside_information')\n",
    ]
    for i, source in enumerate(forms):
        probe = tmp_path / f"probe_{i}.py"
        probe.write_text(source)
        names = _imported_names(probe, "quantpulse.ml")
        assert any(n.startswith(NEW_MODULES) for n in names), f"the scan missed: {source!r}"


def test_p1_feature_set_is_todays() -> None:
    """P1: "`FEATURE_COLUMNS`, `FEATURE_VERSION`, ... and `feature_columns_for` return what they
    return today for every market." Today's values are written out here."""
    features()  # the study's modules are loaded, so a change they make at import shows here
    assert FEATURE_VERSION == "v2"  # since docs/specs/trading-calendar.md, P16
    assert list(FEATURE_COLUMNS) == TODAYS_COLUMNS
    for code in EXCHANGES:
        assert feature_columns_for(code) == TODAYS_COLUMNS, code


PRODUCTION_DIGEST = r"""
import hashlib, json, socket, sys
import numpy as np, pandas as pd

def refuse(*a, **k):
    raise AssertionError("P20: network")
socket.socket.connect = refuse
socket.create_connection = refuse

if sys.argv[1] == "with-study":
    import quantpulse.features.outside  # noqa: F401
    import quantpulse.ml.outside_information  # noqa: F401

from unittest import mock
from quantpulse.data.calendar import EXCHANGES
from quantpulse.features import engineering
from quantpulse.ml import pipeline
from quantpulse.ml.training import TrainConfig

rng = np.random.default_rng(11)
frames = []
for code in EXCHANGES:
    days = pd.bdate_range(end="2026-12-11", periods=140).date
    for i in range(4):
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, len(days))))
        frames.append(pd.DataFrame({"ticker": f"{code}{i}", "date": days, "open": close,
            "high": close, "low": close, "close": close,
            "volume": rng.integers(1000, 9000, len(days)), "exchange": code}))
bars = pd.concat(frames, ignore_index=True)

def digest(frame):
    return hashlib.sha256(frame.to_csv().encode()).hexdigest()

out = {
    "version": engineering.FEATURE_VERSION,
    "columns": list(engineering.FEATURE_COLUMNS),
    "per_market": {c: engineering.feature_columns_for(c) for c in EXCHANGES},
    "features": digest(engineering.compute_features(bars)),
}
for code in EXCHANGES:
    mine = bars[bars["exchange"] == code].reset_index(drop=True)
    with mock.patch.object(pipeline, "load_price_bars", lambda *a, **k: mine.copy()):
        out[f"dataset_{code}"] = digest(pipeline.build_dataset(None, TrainConfig(), code))
print(json.dumps(out))
"""


def _production_digest(mode: str) -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-c", PRODUCTION_DIGEST, mode],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=dict(os.environ),
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, f"{mode} run failed:\n{done.stderr[-3000:]}"
    return dict(json.loads(done.stdout.strip().splitlines()[-1]))


def test_p1_importing_the_study_changes_no_production_output() -> None:
    """P1: "`FEATURE_COLUMNS`, `FEATURE_VERSION`, `compute_features`, `build_dataset` and
    `feature_columns_for` return what they return today for every market."

    Two fresh interpreters build the same synthetic frames for all seven markets, one after
    importing both new modules; every output must be identical.
    """
    plain = _production_digest("plain")
    assert plain["columns"] == TODAYS_COLUMNS
    assert _production_digest("with-study") == plain


# ---------------------------------------------------------------- P2-P4: attention
def views(
    ticker: str, days: dict[dt.date, int], article: str = "Anglo American plc"
) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ticker,
            "date": list(days),
            "article": article,
            "views": list(days.values()),
        }
    )


def span(first: dt.date, last: dt.date, value: int) -> dict[dt.date, int]:
    return {first + k * DAY: value for k in range((last - first).days + 1)}


def attention_at(page_views: pd.DataFrame, pairs: list[tuple[str, dt.date]]) -> list[float]:
    keys = pd.DataFrame({"ticker": [p[0] for p in pairs], "date": [p[1] for p in pairs]})
    result = features().attention_log_ratio(page_views, keys)
    assert isinstance(result, pd.Series)
    assert list(result.index) == list(keys.index)
    return [float(v) for v in result]


def e1_views(t: dt.date = T) -> dict[dt.date, int]:
    return {**span(t - 97 * DAY, t - 8 * DAY, 100), **span(t - 7 * DAY, t - DAY, 200)}


def test_p2_example_e1() -> None:
    """E1 / P2: "The baseline days `t - 97` to `t - 8` read 100 views each, and `t - 7` to
    `t - 1` read 200 each. The value is `ln(201 / 101) = 0.6882`.\""""
    [value] = attention_at(views("AGL", e1_views()), [("AGL", T)])
    assert round(value, 4) == 0.6882
    assert value == pytest.approx(math.log(201 / 101), rel=1e-12)


def hand_value(window: list[int], baseline: list[int]) -> float:
    mean = sum(window) / len(window)
    ordered = sorted(baseline)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return math.log((mean + 1) / (median + 1))


@pytest.mark.parametrize("window_days", [5, 4])
def test_p2_window_needs_five_days(window_days: int) -> None:
    """P2: the window "is the views dated `t - 7` to `t - 1` (calendar days), and needs at least
    5 days"."""
    days = span(T - 97 * DAY, T - 8 * DAY, 100)
    days.update({T - k * DAY: 150 + k for k in range(1, window_days + 1)})
    [value] = attention_at(views("AGL", days), [("AGL", T)])
    if window_days < 5:
        assert math.isnan(value)
    else:
        window = [150 + k for k in range(1, window_days + 1)]
        assert value == pytest.approx(hand_value(window, [100] * 90), rel=1e-12)


@pytest.mark.parametrize("baseline_days", [60, 59])
def test_p2_baseline_needs_sixty_days(baseline_days: int) -> None:
    """P2: the baseline "is the views dated `t - 97` to `t - 8`, and needs at least 60 days"."""
    baseline = {T - (8 + k) * DAY: 100 + 3 * k for k in range(baseline_days)}
    days = {**baseline, **span(T - 7 * DAY, T - DAY, 400)}
    [value] = attention_at(views("AGL", days), [("AGL", T)])
    if baseline_days < 60:
        assert math.isnan(value)
    else:
        assert value == pytest.approx(hand_value([400] * 7, list(baseline.values())), rel=1e-12)


def test_p2_window_bounds_are_t_minus_7_and_t_minus_1() -> None:
    """P2: the window is `t - 7` to `t - 1`: `t - 1` and `t - 7` count, `t` and `t - 8` do not."""
    baseline = span(T - 97 * DAY, T - 9 * DAY, 100)
    # Five window days only if both t - 1 and t - 7 count; t and t - 8 carry views that would show.
    days = {
        **baseline,
        T - 8 * DAY: 100,
        T - 7 * DAY: 300,
        T - 5 * DAY: 310,
        T - 3 * DAY: 320,
        T - 2 * DAY: 330,
        T - DAY: 340,
        T: 90_000,
    }
    [value] = attention_at(views("AGL", days), [("AGL", T)])
    assert value == pytest.approx(hand_value([300, 310, 320, 330, 340], [100] * 90), rel=1e-12)


def test_p2_baseline_bounds_are_t_minus_97_and_t_minus_8() -> None:
    """P2: the baseline is `t - 97` to `t - 8`: both ends count, `t - 98` does not."""
    # Sixty baseline days only if both ends count, rising so that the median shows any extra day.
    baseline = {T - 97 * DAY: 1, T - 8 * DAY: 2}
    baseline.update({T - (20 + k) * DAY: 10 + k for k in range(58)})
    days = {**baseline, T - 98 * DAY: 0, **span(T - 7 * DAY, T - DAY, 500)}
    [value] = attention_at(views("AGL", days), [("AGL", T)])
    assert value == pytest.approx(hand_value([500] * 7, list(baseline.values())), rel=1e-12)


START = dt.date(2026, 1, 1)
SPAN = 150


@st.composite
def attention_cases(draw: st.DrawFn) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Page views with gaps and article changes (which may revert), and keys in any order."""
    seed = draw(st.integers(0, 2**32 - 1))
    gap = draw(st.sampled_from([0.0, 0.1, 0.35, 0.6]))
    renames = draw(
        st.lists(st.tuples(st.integers(0, SPAN), st.sampled_from(["A", "B", "C"])), max_size=3)
    )
    rng = np.random.default_rng(seed)
    rows = []
    for ticker in ("AAA", "BBB"):
        for k in range(SPAN):
            if rng.random() < gap:
                continue
            article = f"{ticker} A"
            if ticker == "AAA":
                for start, name in sorted(renames):
                    if k >= start:
                        article = f"{ticker} {name}"
            rows.append((ticker, START + k * DAY, article, int(rng.integers(0, 2000))))
    page_views = pd.DataFrame(rows, columns=["ticker", "date", "article", "views"])
    page_views = page_views.iloc[rng.permutation(len(page_views))]
    n = draw(st.integers(1, 10))
    keys = pd.DataFrame(
        {
            "ticker": [str(t) for t in rng.choice(["AAA", "BBB", "ZZZ"], n)],
            "date": [START + int(k) * DAY for k in rng.integers(50, SPAN + 10, n)],
        },
        index=rng.permutation(n) * 7 + 3,
    )
    return page_views, keys


@settings(max_examples=40)
@given(attention_cases())
def test_p2_value_matches_the_rule(case: tuple[pd.DataFrame, pd.DataFrame]) -> None:
    """P2: "The value equals the formula above, for the article rule, the 5-day window minimum
    and the 60-day baseline minimum." The result has keys' index, NaN where there is no value."""
    page_views, keys = case
    result = features().attention_log_ratio(page_views.copy(), keys.copy())
    assert list(result.index) == list(keys.index)
    for idx, ticker, day in zip(keys.index, keys["ticker"], keys["date"], strict=True):
        want = reference_attention(page_views, ticker, day)
        got = float(result.loc[idx])
        assert (math.isnan(got) and math.isnan(want)) or got == pytest.approx(
            want, rel=1e-9, abs=1e-12
        ), (ticker, day, got, want)


def renamed_once() -> pd.DataFrame:
    """AAA's views start on day 20 and its article changes on day 100, after 80 days of the first;
    BBB's views start on day 0 and keep one article."""
    rows = [
        ("AAA", START + k * DAY, "AAA A" if k < 100 else "AAA B", 100 + (7 * k) % 31)
        for k in range(20, SPAN)
    ]
    rows += [("BBB", START + k * DAY, "BBB A", 50 + (5 * k) % 17) for k in range(SPAN)]
    return pd.DataFrame(rows, columns=["ticker", "date", "article", "views"])


@settings(max_examples=10)
@given(page_views=attention_cases().map(lambda case: case[0]), seed=st.integers(0, 2**32 - 1))
@example(page_views=renamed_once(), seed=0)
def test_p2_every_day_of_a_ticker_matches_the_rule(page_views: pd.DataFrame, seed: int) -> None:
    """P2 and P4: the value at `t` uses "the ticker's rows in `page_views` whose `article` equals
    the article of its latest row dated on or before `t - 1`", so each key's value rests on its own
    date alone. One call asks for every day from before each ticker's first row to after its last:
    days with no earlier row, the day after each rename and days with full history, in any order,
    with the first key on a day with no earlier row."""
    rng = np.random.default_rng(seed)
    pairs = [(t, START + k * DAY) for t in ("AAA", "BBB") for k in range(-10, SPAN + 5)]
    rest = [int(i) for i in rng.permutation(len(pairs)) if pairs[i] != ("AAA", START - 10 * DAY)]
    order = [pairs.index(("AAA", START - 10 * DAY)), *rest]
    keys = pd.DataFrame(
        [pairs[i] for i in order],
        columns=["ticker", "date"],
        index=rng.permutation(len(pairs)) * 5 + 11,
    )
    result = features().attention_log_ratio(page_views.copy(), keys.copy())
    assert list(result.index) == list(keys.index)
    wrong = []
    for idx, ticker, day in zip(keys.index, keys["ticker"], keys["date"], strict=True):
        want = reference_attention(page_views, ticker, day)
        got = float(result.loc[idx])
        if not (math.isnan(got) and math.isnan(want)) and got != pytest.approx(
            want, rel=1e-9, abs=1e-12
        ):
            wrong.append((ticker, day, got, want))
    assert not wrong, f"{len(wrong)} of {len(keys)} keys differ from the rule, first {wrong[:3]}"


@st.composite
def attention_perturbations(
    draw: st.DrawFn,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    page_views, _ = draw(attention_cases())
    rng = np.random.default_rng(draw(st.integers(0, 2**32 - 1)))
    t = START + int(rng.integers(60, SPAN)) * DAY
    keys = pd.DataFrame({"ticker": ["AAA", "BBB", "ZZZ"], "date": [t, t, t]})
    late = page_views["date"] >= t
    changed = page_views.copy()
    how = draw(st.sets(st.sampled_from(["views", "article", "drop", "add"]), min_size=1))
    if "views" in how:
        changed.loc[late, "views"] = rng.integers(0, 10**6, int(late.sum()))
    if "article" in how:
        changed.loc[late, "article"] = "Renamed"
    if "drop" in how:
        changed = changed[~(late & (rng.random(len(changed)) < 0.5))]
    if "add" in how:
        extra = pd.DataFrame(
            {
                "ticker": ["AAA", "BBB", "ZZZ"],
                "date": [t, t + 3 * DAY, t + 40 * DAY],
                "article": ["New", "BBB A", "ZZZ"],
                "views": [10**7, 5, 9],
            }
        )
        changed = pd.concat([changed, extra], ignore_index=True)
        changed = changed.drop_duplicates(["ticker", "date"], keep="last")
    return page_views, changed, keys


@settings(max_examples=30)
@given(attention_perturbations())
def test_p3_rows_dated_t_or_later_leave_the_value(
    case: tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame],
) -> None:
    """P3: "Changing, adding or removing any `page_views` row dated `t` or later leaves the value
    at `t` unchanged.\""""
    before, after, keys = case
    assert attention_at(before, list(zip(keys["ticker"], keys["date"], strict=True))) == (
        pytest.approx(
            attention_at(after, list(zip(keys["ticker"], keys["date"], strict=True))),
            rel=1e-12,
            nan_ok=True,
        )
    )


def test_p3_example_e1_views_on_t() -> None:
    """E1 / P3: "Changing the views on `t` to 10,000 leaves it at 0.6882 (P3)." A new article
    first seen on `t` is not seen either."""
    days = e1_views()
    [plain] = attention_at(views("AGL", days), [("AGL", T)])
    [busy] = attention_at(views("AGL", {**days, T: 10_000}), [("AGL", T)])
    renamed_on_t = pd.concat([views("AGL", days), views("AGL", {T: 10_000}, "Anglo American")])
    [renamed] = attention_at(renamed_on_t, [("AGL", T)])
    assert round(busy, 4) == 0.6882
    assert busy == pytest.approx(plain, rel=1e-12)
    assert renamed == pytest.approx(plain, rel=1e-12)


def test_p4_example_e2_rename_leaves_23_baseline_days() -> None:
    """E2 / P4: "The article changes to "Anglo American" on `t - 30`. ... the new one has 23
    baseline days (`t - 30` to `t - 8`) and no value.\""""
    old = views("AGL", span(T - 130 * DAY, T - 31 * DAY, 100))
    new = views("AGL", span(T - 30 * DAY, T - DAY, 200), "Anglo American")
    [value] = attention_at(pd.concat([old, new]), [("AGL", T)])
    assert math.isnan(value)


def test_p4_new_article_has_a_value_once_60_baseline_days_exist() -> None:
    """P4: "A ticker whose article changed has no value until 60 baseline days of the new article
    exist." Renamed on day r, the value is missing at r + 66 (59 days) and present at r + 67."""
    r = T - 120 * DAY
    old = views("AGL", span(r - 120 * DAY, r - DAY, 5_000))
    new_days = {r + k * DAY: 100 + (k % 13) for k in range(200)}
    new = views("AGL", new_days, "Anglo American")
    page_views = pd.concat([old, new])
    missing, present = attention_at(page_views, [("AGL", r + 66 * DAY), ("AGL", r + 67 * DAY)])
    assert math.isnan(missing)
    t = r + 67 * DAY
    window = [new_days[t - k * DAY] for k in range(1, 8)]
    baseline = [new_days[d] for d in new_days if t - 97 * DAY <= d <= t - 8 * DAY]
    assert len(baseline) == 60
    assert present == pytest.approx(hand_value(window, baseline), rel=1e-12)


def test_p4_rows_of_another_article_do_not_enter() -> None:
    """P4: "Rows of another article do not enter the value." The article went back and forth:
    alternate baseline days, and one window day, belong to another article, with far more views.
    Only the current article's days count, for the minimums as for the value."""
    days = e1_views()
    current = views("AGL", days)
    # The article went to "Old" for alternate baseline days and came back before t - 1.
    flipped = current.copy()
    odd = flipped["date"].map(lambda d: (T - d).days % 2 == 1) & (flipped["date"] <= T - 8 * DAY)
    flipped.loc[odd, "article"] = "Old"
    flipped.loc[odd, "views"] = 90_000
    [value] = attention_at(flipped, [("AGL", T)])
    kept = flipped[(flipped["article"] == "Anglo American plc")]
    baseline = [
        int(v) for d, v in zip(kept["date"], kept["views"], strict=True) if d <= T - 8 * DAY
    ]
    assert len(baseline) == 45
    assert math.isnan(value), "45 baseline days of the current article are fewer than 60"
    # And with the old article's rows outside the baseline, they do not dilute the window either.
    late = current.copy()
    late.loc[late["date"] == T - 3 * DAY, "article"] = "Old"
    late.loc[late["date"] == T - 3 * DAY, "views"] = 90_000
    [value] = attention_at(late, [("AGL", T)])
    assert value == pytest.approx(hand_value([200] * 6, [100] * 90), rel=1e-12)


# ---------------------------------------------------------------- P5-P7: exposures
def exposure_inputs(
    n: int = 300,
    seed: int = 0,
    factor: str = "usd",
    a: float = 0.001,
    b_m: float = 0.8,
    b_f: float = 1.5,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """A stock S and benchmark B over n sessions, and every factor's bars on the same days.

    S's five-row log return is exactly `a + b_m x market + b_f x (factor's move)`, with the
    factor's move a log return, or a change for ^TNX.
    """
    rng = np.random.default_rng(seed)
    days = business_days(n)
    log_b = np.cumsum(rng.normal(0.0, 0.01, n))
    closes = {}
    for ticker in FACTORS.values():
        if ticker in LEVEL_FACTORS:
            closes[ticker] = 4.0 + np.cumsum(rng.normal(0.0, 0.03, n))
        else:
            closes[ticker] = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, n)))
    driver = closes[FACTORS[factor]]
    term = driver if FACTORS[factor] in LEVEL_FACTORS else np.log(driver)
    log_s = a / 5 * np.arange(n) + b_m * log_b + b_f * term
    bars = pd.concat(
        [
            bar_frame("S", days, 100.0 * np.exp(log_s), exchange="XJSE"),
            bar_frame("B", days, 100.0 * np.exp(log_b), exchange="XJSE"),
        ],
        ignore_index=True,
    )
    factor_bars = pd.concat(
        [bar_frame(t, days, c, source="synthetic") for t, c in closes.items()], ignore_index=True
    )
    return bars, factor_bars


def exposures(bars: pd.DataFrame, factor_bars: pd.DataFrame, benchmark: str = "B") -> pd.DataFrame:
    out = features().factor_exposures(bars.copy(), benchmark, factor_bars.copy(), dict(FACTORS))
    assert {"ticker", "date", "beta_usd", "beta_oil", "beta_gold", "beta_rates"} <= set(out.columns)
    out = out.assign(date=pd.to_datetime(out["date"]).dt.date)
    return out.sort_values(["ticker", "date"]).reset_index(drop=True)


def beta(frame: pd.DataFrame, ticker: str, day: dt.date, factor: str) -> float:
    rows = frame[(frame["ticker"] == ticker) & (frame["date"] == day)]
    assert len(rows) == 1, f"one row for {ticker} on {day}, found {len(rows)}"
    return float(rows[f"beta_{factor}"].iloc[0])


def test_p5_example_e3() -> None:
    """E3 / P5: "300 rows where the stock's return is exactly `0.001 + 0.8 x market + 1.5 x usd`
    ... `beta_usd` at the last row is 1.5 to within `1e-9`.\""""
    bars, factor_bars = exposure_inputs()
    last = max(bars["date"])
    assert abs(beta(exposures(bars, factor_bars), "S", last, "usd") - 1.5) <= 1e-9


@settings(max_examples=25)
@given(
    factor=st.sampled_from(sorted(FACTORS)),
    a=st.floats(-0.01, 0.01),
    b_m=st.floats(-2.0, 2.0),
    b_f=st.floats(-3.0, 3.0),
    seed=st.integers(0, 2**16),
)
@example(factor="rates", a=0.0, b_m=1.0, b_f=-2.0, seed=1)
@example(factor="gold", a=0.002, b_m=0.0, b_f=0.5, seed=2)
def test_p5_exact_relation_gives_the_slope(
    factor: str, a: float, b_m: float, b_f: float, seed: int
) -> None:
    """P5: "On data where the stock's return is exactly `a + b_m x market + b_f x factor` with
    regressors that are not collinear, the exposure equals `b_f` to within `1e-9`.\""""
    bars, factor_bars = exposure_inputs(n=260, seed=seed, factor=factor, a=a, b_m=b_m, b_f=b_f)
    out = exposures(bars, factor_bars)
    days = sorted(bars["date"].unique())
    for day in (days[205], days[230], days[-1]):
        assert abs(beta(out, "S", day, factor) - b_f) <= 1e-9, (factor, day)


@st.composite
def late_changes(
    draw: st.DrawFn,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, dt.date]:
    seed = draw(st.integers(0, 2**16))
    bars, factor_bars = exposure_inputs(n=240, seed=seed, factor="oil", b_f=0.7)
    days = sorted(bars["date"].unique())
    t = days[draw(st.integers(200, 239))]
    rng = np.random.default_rng(seed + 1)
    new_bars, new_factors = bars.copy(), factor_bars.copy()
    what = draw(
        st.sets(st.sampled_from(["stock", "benchmark", "factor", "add", "drop"]), min_size=1)
    )
    for ticker, kind in (("S", "stock"), ("B", "benchmark")):
        if kind in what:
            rows = (new_bars["ticker"] == ticker) & (new_bars["date"] >= t)
            new_bars.loc[rows, "close"] *= rng.uniform(0.5, 2.0, int(rows.sum()))
    late = new_factors["date"] >= t
    if "factor" in what:
        new_factors.loc[late, "close"] *= rng.uniform(0.5, 2.0, int(late.sum()))
    if "drop" in what:
        new_factors = new_factors[~(late & (rng.random(len(new_factors)) < 0.5))]
    if "add" in what:
        weekend = t + dt.timedelta(days=(5 - t.weekday()) % 7)  # a Saturday on or after t
        extra = [bar_frame(f, [weekend], np.array([77.0]), source="x") for f in FACTORS.values()]
        new_factors = pd.concat([new_factors, *extra], ignore_index=True)
    return bars, factor_bars, new_bars, new_factors, t


@settings(max_examples=10)
@given(late_changes())
def test_p6_values_dated_t_or_later_leave_the_exposure(
    case: tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, dt.date],
) -> None:
    """P6: "Changing any stock, benchmark or factor value dated `t` or later leaves the exposure
    at `t` unchanged." Checked at every row dated up to `t`, for every factor."""
    bars, factor_bars, new_bars, new_factors, t = case
    before, after = exposures(bars, factor_bars), exposures(new_bars, new_factors)
    before, after = before[before["date"] <= t], after[after["date"] <= t]
    assert len(before) == len(after) > 0
    for name in FACTORS:
        np.testing.assert_allclose(
            after[f"beta_{name}"].to_numpy(dtype=float),
            before[f"beta_{name}"].to_numpy(dtype=float),
            rtol=1e-9,
            atol=1e-12,
            err_msg=f"beta_{name} at or before {t}",
        )


def gappy_inputs(
    seed: int, factor_gap: float, bench_gap: float
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Three stocks and a benchmark with missing sessions; factors on their own, gappier calendars,
    some trading on weekends, and one that starts late."""
    rng = np.random.default_rng(seed)
    days = business_days(300)
    frames = []
    for ticker in ("B", "S1", "S2", "S3"):
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.015, len(days))))
        keep = np.ones(len(days), dtype=bool)
        if ticker == "B":
            keep = rng.random(len(days)) >= bench_gap
        elif ticker == "S3":
            keep = rng.random(len(days)) >= 0.05
        frames.append(
            bar_frame(
                ticker,
                [d for d, k in zip(days, keep, strict=True) if k],
                close[keep],
                exchange="XJSE",
            )
        )
    calendar = [days[0] + k * DAY for k in range((days[-1] - days[0]).days + 1)]
    factor_frames = []
    for i, ticker in enumerate(FACTORS.values()):
        if ticker in LEVEL_FACTORS:
            close = 4.0 + np.cumsum(rng.normal(0.0, 0.03, len(calendar)))
        else:
            close = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, len(calendar))))
        weekday = np.array([d.weekday() < 5 for d in calendar])
        keep = (weekday | (rng.random(len(calendar)) < 0.1)) & (
            rng.random(len(calendar)) >= factor_gap
        )
        if i == 2:
            keep &= np.arange(len(calendar)) >= 40
        factor_frames.append(
            bar_frame(
                ticker,
                [d for d, k in zip(calendar, keep, strict=True) if k],
                close[keep],
                source="x",
            )
        )
    return pd.concat(frames, ignore_index=True), pd.concat(factor_frames, ignore_index=True)


def assert_matches_reference(bars: pd.DataFrame, factor_bars: pd.DataFrame) -> None:
    """Row by row against the rule; a bar row the result leaves out counts as a missing value."""
    got = exposures(bars, factor_bars)
    assert not got.duplicated(["ticker", "date"]).any(), "one row per ticker and date"
    want = reference_exposures(bars, "B", factor_bars, FACTORS)
    merged = want.merge(got, on=["ticker", "date"], how="outer", suffixes=("", "_got"))
    assert len(merged) == len(want), "the result has rows for dates the bars do not hold"
    assert want[[f"beta_{k}" for k in FACTORS]].notna().any().all(), "the case has no values"
    for name in FACTORS:
        g = merged[f"beta_{name}_got"].to_numpy(dtype=float)
        w = merged[f"beta_{name}"].to_numpy(dtype=float)
        assert (np.isnan(g) == np.isnan(w)).all(), f"beta_{name}: missing on different rows"
        np.testing.assert_allclose(g, w, rtol=1e-7, atol=1e-9, err_msg=f"beta_{name}")


@settings(max_examples=6)
@given(
    seed=st.integers(0, 2**16),
    factor_gap=st.sampled_from([0.0, 0.1, 0.3]),
    bench_gap=st.sampled_from([0.0, 0.03, 0.12]),
)
@example(seed=0, factor_gap=0.3, bench_gap=0.12)
def test_p7_matches_the_rule_on_gappy_calendars(
    seed: int, factor_gap: float, bench_gap: float
) -> None:
    """P7: "A factor value is its last close dated on or before the date it is needed for. A
    factor bar dated later is never used. `^TNX` enters as a change, every other factor as a log
    return. Fewer than 200 complete pairs, or collinear regressors, give a missing value, never an
    error." Compared, row by row, with the rule written out in `reference_exposures`."""
    assert_matches_reference(*gappy_inputs(seed, factor_gap, bench_gap))


def test_p7_factor_value_is_the_last_close_on_or_before() -> None:
    """P7: "A factor value is its last close dated on or before the date it is needed for. A
    factor bar dated later is never used." The gold fund trades only on Mondays, Wednesdays and
    Saturdays here, and the stock follows F(d) taken as the last close on or before d exactly."""
    rng = np.random.default_rng(5)
    days = business_days(300)
    calendar = [days[0] - 3 * DAY + k * DAY for k in range((days[-1] - days[0]).days + 4)]
    gold_days = [d for d in calendar if d.weekday() in (0, 2, 5)]
    gold = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, len(gold_days))))
    f_at = np.array([gold[bisect.bisect_right(gold_days, d) - 1] for d in days])
    log_b = np.cumsum(rng.normal(0.0, 0.01, len(days)))
    log_s = 0.0004 * np.arange(len(days)) + 0.9 * log_b + 1.25 * np.log(f_at)
    bars = pd.concat(
        [
            bar_frame("S", days, 100.0 * np.exp(log_s), exchange="XJSE"),
            bar_frame("B", days, 100.0 * np.exp(log_b), exchange="XJSE"),
        ]
    )
    others = [
        bar_frame(t, calendar, 50.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(calendar)))))
        for t in FACTORS.values()
        if t != "GLD"
    ]
    factor_bars = pd.concat([bar_frame("GLD", gold_days, gold), *others])
    out = exposures(bars, factor_bars)
    assert abs(beta(out, "S", days[-1], "gold") - 1.25) <= 1e-9
    assert abs(beta(out, "S", days[250], "gold") - 1.25) <= 1e-9


def test_p7_tnx_enters_as_a_change() -> None:
    """P7: "`^TNX` enters as a change, every other factor as a log return." A stock built on the
    yield's change has the slope exactly; the same stock read through log returns would not."""
    bars, factor_bars = exposure_inputs(n=300, seed=9, factor="rates", b_f=-0.04)
    assert abs(beta(exposures(bars, factor_bars), "S", max(bars["date"]), "rates") + 0.04) <= 1e-9
    as_price = factor_bars.assign(ticker=factor_bars["ticker"].replace({"^TNX": "TNX"}))
    wrong = reference_exposures(bars, "B", as_price, {**FACTORS, "rates": "TNX"})
    assert abs(beta(wrong, "S", max(bars["date"]), "rates") + 0.04) > 1e-6, "the check can fail"


def test_p7_value_needs_200_complete_pairs() -> None:
    """P7: "Fewer than 200 complete pairs ... give a missing value." Every session present: the
    row 204 places from the start has 199 pairs before it and no value; row 205 has 200 and one."""
    bars, factor_bars = exposure_inputs(n=300, seed=3)
    days = sorted(bars["date"].unique())
    out = exposures(bars, factor_bars)
    for name in FACTORS:
        assert math.isnan(beta(out, "S", days[204], name)), name
        assert not math.isnan(beta(out, "S", days[205], name)), name
    assert abs(beta(out, "S", days[205], "usd") - 1.5) <= 1e-9


@pytest.mark.parametrize(("gap", "has_value"), [(46, False), (45, True)])
def test_p7_window_is_250_pairs_with_200_complete(gap: int, has_value: bool) -> None:
    """P7: the exposure uses "the ticker's last 250 pairs ending at the row before `t`" and is
    missing "with fewer than 200 complete pairs". A run of 45 sessions without a benchmark bar,
    inside the window, breaks the 50 pairs that start or end in it, leaving 200 complete; 46
    sessions leave 199."""
    bars, factor_bars = exposure_inputs(n=300, seed=4)
    days = sorted(bars["date"].unique())
    hole = set(days[100 : 100 + gap])
    bars = bars[~((bars["ticker"] == "B") & bars["date"].isin(hole))]
    value = beta(exposures(bars, factor_bars), "S", days[-1], "usd")
    if has_value:
        assert abs(value - 1.5) <= 1e-9
    else:
        assert math.isnan(value)


def test_p7_zero_variance_regressor_gives_missing_not_an_error() -> None:
    """P7: "collinear regressors give a missing value, never an error"; collinear includes
    "either has zero variance over its complete pairs". A flat gold fund leaves gold missing and
    the other factors present; a flat benchmark leaves every factor missing."""
    bars, factor_bars = exposure_inputs(n=300, seed=6)
    last = max(bars["date"])
    flat_gold = factor_bars.copy()
    flat_gold.loc[flat_gold["ticker"] == "GLD", "close"] = 1800.0
    out = exposures(bars, flat_gold)
    assert math.isnan(beta(out, "S", last, "gold"))
    assert abs(beta(out, "S", last, "usd") - 1.5) <= 1e-9
    flat_market = bars.copy()
    flat_market.loc[flat_market["ticker"] == "B", "close"] = 100.0
    out = exposures(flat_market, factor_bars)
    for name in FACTORS:
        assert math.isnan(beta(out, "S", last, name)), name


def gold_inputs(ratio: float, from_row: int, before: str) -> tuple[pd.DataFrame, pd.DataFrame, Any]:
    """`exposure_inputs` with GLD's closes multiplied by `ratio` each session from `from_row` on,
    starting from a power of two. Before that, GLD has random-walk closes (`before="walk"`) or no
    bars at all (`before="none"`)."""
    bars, factor_bars = exposure_inputs(n=300, seed=6)
    rows = factor_bars.index[factor_bars["ticker"] == "GLD"]
    closes = factor_bars.loc[rows, "close"].to_numpy().copy()
    k = np.arange(len(closes) - from_row, dtype=float)
    closes[from_row:] = 2.0 ** round(math.log2(closes[from_row])) * ratio**k
    factor_bars.loc[rows, "close"] = closes
    if before == "none":
        factor_bars = factor_bars.drop(rows[:from_row]).reset_index(drop=True)
    return bars, factor_bars, max(bars["date"])


@pytest.mark.parametrize(
    ("ratio", "from_row", "before"),
    [
        (2.0, 0, "walk"),  # constant over the whole series
        (0.5, 40, "walk"),  # constant over the last window only, below the earlier moves
        (2.0, 40, "walk"),  # constant over the last window only, above the earlier moves
        (2.0, 70, "none"),  # the last window also holds incomplete pairs (no GLD close yet)
    ],
)
def test_p7_constant_nonzero_factor_moves_give_a_missing_exposure(
    ratio: float, from_row: int, before: str
) -> None:
    """P7: "collinear regressors give a missing value, never an error"; collinear includes
    "either has zero variance over its complete pairs". Closes that double (or halve) every
    session make every five-row log return exactly +-ln 32, so gold's moves have zero variance
    over the last row's window while not being zero. Unlike flat closes (0/0 above), their mean
    is not exactly ln 32 in floating point, so only the zero-variance rule makes gold missing. The
    other factors' fits are untouched."""
    bars, factor_bars, last = gold_inputs(ratio, from_row, before)
    out = exposures(bars, factor_bars)
    assert math.isnan(beta(out, "S", last, "gold"))
    assert abs(beta(out, "S", last, "usd") - 1.5) <= 1e-9


@pytest.mark.parametrize(
    ("noise", "sign", "collinear"),
    [(0.03, 1.0, True), (0.03, -1.0, True), (0.06, 1.0, False), (0.06, -1.0, False)],
)
def test_p7_correlation_of_0_999_is_collinear(noise: float, sign: float, collinear: bool) -> None:
    """P7 and the spec's definition: regressors are "collinear" when "the absolute Pearson
    correlation between them is at least 0.999". Gold here follows the market, or its mirror
    image, plus a little noise: just above 0.999 the exposure is missing, just below it is not."""
    rng = np.random.default_rng(108)  # not 8: that would redraw the benchmark's own moves
    bars, factor_bars = exposure_inputs(n=300, seed=8)
    log_b = np.log(bars[bars["ticker"] == "B"].sort_values("date")["close"].to_numpy())
    log_gold = sign * log_b + noise * np.cumsum(rng.normal(0.0, 0.01, len(log_b)))
    factor_bars = factor_bars.copy()
    factor_bars.loc[factor_bars["ticker"] == "GLD", "close"] = 50.0 * np.exp(log_gold)
    pairs = range(49, 299)  # the last row's 250 pairs
    r = np.corrcoef(
        [log_b[s] - log_b[s - 5] for s in pairs], [log_gold[s] - log_gold[s - 5] for s in pairs]
    )
    assert (abs(r[0, 1]) >= 0.999) == collinear, f"the case is set up wrong: r = {r[0, 1]}"
    assert 0.995 < abs(r[0, 1]) < 0.9999, f"the case is not near the threshold: r = {r[0, 1]}"
    value = beta(exposures(bars, factor_bars), "S", max(bars["date"]), "gold")
    assert math.isnan(value) == collinear


# ---------------------------------------------------------------- P8: the placebo shuffle
def blocks(frame: pd.DataFrame, columns: list[str]) -> dict[Any, Counter[tuple[Any, ...]]]:
    """Per date, the multiset of each row's values of `columns`, a missing value as None."""
    out: dict[Any, Counter[tuple[Any, ...]]] = {}
    for _, row in frame.iterrows():
        block = tuple(None if pd.isna(row[c]) else float(row[c]) for c in columns)
        out.setdefault(row["date"], Counter())[block] += 1
    return out


@st.composite
def frames_to_shuffle(draw: st.DrawFn) -> pd.DataFrame:
    value = st.one_of(st.just(NAN), st.integers(-8, 8).map(lambda v: v / 4))
    rows: list[dict[str, Any]] = []
    for d in range(draw(st.integers(1, 4))):
        for _ in range(draw(st.integers(1, 6))):
            rows.append(
                {
                    "ticker": f"T{len(rows)}",
                    "date": START + d * DAY,
                    "a": draw(value),
                    "b": draw(value),
                    "c": draw(st.integers(0, 99)),
                }
            )
    frame = pd.DataFrame(rows)
    order = draw(st.permutations(range(len(frame))))
    frame = frame.iloc[list(order)]
    frame.index = [5 * i + 2 for i in range(len(frame))][::-1]
    return frame


@settings(max_examples=60)
@given(frame=frames_to_shuffle(), seed=st.integers(0, 2**31 - 1))
def test_p8_shuffle_moves_blocks_within_dates(frame: pd.DataFrame, seed: int) -> None:
    """P8: "`permute_within_date(frame, columns, seed)` moves each date's rows' values of `columns`
    together, as one block per row, to other rows of the same date. Per date, the multiset of
    value blocks (missing included) is unchanged. The other columns are unchanged, the same seed
    gives the same result, and the input frame is not modified.\""""
    original = frame.copy(deep=True)
    out = features().permute_within_date(frame, ["a", "b"], seed)
    pd.testing.assert_frame_equal(frame, original)
    assert sorted(out.index) == sorted(frame.index), "the same rows come back"
    out = out.loc[frame.index]
    pd.testing.assert_frame_equal(out[["ticker", "date", "c"]], frame[["ticker", "date", "c"]])
    assert blocks(out, ["a", "b"]) == blocks(frame, ["a", "b"])
    again = features().permute_within_date(frame, ["a", "b"], seed).loc[frame.index]
    pd.testing.assert_frame_equal(again, out)


def test_p8_example_e4() -> None:
    """E4 / P8: "On a date with rows A `(0.1, 0.2)`, B `(0.5, nan)` and C `(0.9, 0.4)`, a shuffle
    gives each row one of the three pairs, each pair used once. Rows of other dates are untouched."
    And the shuffle does shuffle: over twenty seeds it gives more than one arrangement."""
    frame = pd.DataFrame(
        {
            "ticker": ["A", "B", "C", "D"],
            "date": [START, START, START, START + DAY],
            "x": [0.1, 0.5, 0.9, 0.3],
            "y": [0.2, NAN, 0.4, 0.6],
        }
    )
    pairs = {(0.1, 0.2), (0.5, None), (0.9, 0.4)}
    seen = set()
    for seed in range(20):
        out = features().permute_within_date(frame, ["x", "y"], seed).loc[frame.index]
        got = [
            (float(x), None if pd.isna(y) else float(y))
            for x, y in zip(out["x"].iloc[:3], out["y"].iloc[:3], strict=True)
        ]
        assert set(got) == pairs and len(got) == 3, got
        assert (float(out["x"].iloc[3]), float(out["y"].iloc[3])) == (0.3, 0.6)
        seen.add(tuple(got))
    assert len(seen) > 1, "every seed gave the same arrangement: nothing is shuffled"


# ---------------------------------------------------------------- P9: ranks
def ranked_column(out: pd.DataFrame, column: str) -> pd.Series:
    """The rank of `column`: in `<column>_cs_rank` when the result adds that column, else in
    place."""
    name = f"{column}_cs_rank" if f"{column}_cs_rank" in out.columns else column
    return out[name]


@st.composite
def frames_to_rank(draw: st.DrawFn) -> pd.DataFrame:
    value = st.one_of(st.just(NAN), st.integers(-4, 4).map(lambda v: v / 8))
    rows = [
        {"ticker": f"T{i}", "date": START + d * DAY, "u": draw(value), "v": draw(value)}
        for d in range(draw(st.integers(1, 3)))
        for i in range(draw(st.integers(1, 7)))
    ]
    frame = pd.DataFrame(rows)
    frame.index = list(draw(st.permutations([3 * i + 1 for i in range(len(frame))])))
    return frame


@settings(max_examples=60)
@given(frames_to_rank())
@example(
    pd.DataFrame(
        {"ticker": ["A", "B", "C"], "date": [START] * 3, "u": [0.5, NAN, 0.5], "v": [NAN] * 3}
    )
)
def test_p9_rank_is_the_percentile_among_the_dates_rows(frame: pd.DataFrame) -> None:
    """P9: "`rank_within_date` gives each value its percentile rank among that date's rows, in
    `(0, 1]`, and leaves missing values missing.\""""
    out = features().rank_within_date(frame.copy(), ["u", "v"])
    assert sorted(out.index) == sorted(frame.index)
    out = out.loc[frame.index]
    want = reference_ranks(frame, ["u", "v"])
    for col in ("u", "v"):
        got = ranked_column(out, col).to_numpy(dtype=float)
        expected = want[col].to_numpy(dtype=float)
        assert (np.isnan(got) == frame[col].isna().to_numpy()).all(), "missing stays missing"
        present = got[~np.isnan(got)]
        assert ((present > 0) & (present <= 1)).all()
        np.testing.assert_allclose(got, expected, rtol=0, atol=1e-12)


def test_p9_outside_features_are_ranked_within_the_market() -> None:
    """P9 with P2 and the exposures rule, through `outside_features`: each column is the rank,
    among the market's tickers on that date, of the attention value and of each exposure."""
    world = make_world({"XJSE": 260}, n_stocks=3, after=5, seed=12)
    cut = world.cut()
    got = features().outside_features(
        market_bars(cut, "XJSE"), cut.page_views, cut.factor_bars, "XJSE"
    )
    want = reference_outside_features(world, "XJSE")
    columns = [c for c in want.columns if c not in ("ticker", "date")]
    got = got.assign(date=pd.to_datetime(got["date"]).dt.date)
    merged = want.merge(
        got, on=["ticker", "date"], how="left", suffixes=("", "_got"), indicator=True
    )
    assert (merged["_merge"] == "both").all(), "a bar row has no outside features"
    assert len(got) == len(want)
    assert want["beta_usd_cs_rank"].notna().any() and want["attention_cs_rank"].notna().any()
    for col in columns:
        np.testing.assert_allclose(
            merged[f"{col}_got"].to_numpy(dtype=float),
            merged[col].to_numpy(dtype=float),
            rtol=0,
            atol=1e-12,
            err_msg=col,
        )
