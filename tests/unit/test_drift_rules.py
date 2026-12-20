"""The drift alarm's documented lines, tested at the lines.

Rules from docs/glossary.md: an input counts as drifted when its shift (`psi`) is above 0.20
(`drifted`), and at 30% or more of the 13 inputs the model is retrained early (`share_drifted`).
The tests in test_drift.py shift every input or none, so either line could move unnoticed.
"""

import datetime as dt

import numpy as np
import pandas as pd
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from quantpulse.features.engineering import FEATURE_COLUMNS
from quantpulse.monitoring.drift import compute_drift, population_stability_index

DAY = dt.date(2026, 1, 5)
# Squares, so that a tenth of the values is not a tenth of the range: the lowest 100 values span
# 0 to 9,801 and the highest 100 span 810,000 to 998,001.
REFERENCE = np.arange(1000.0) ** 2
CALM = [100] * 10
JUST_UNDER = [183, 17, *[100] * 8]  # PSI 0.197
JUST_OVER = [184, 16, *[100] * 8]  # PSI 0.205


def textbook_psi(counts: list[int]) -> float:
    """PSI of recent counts per tenth of the reference, written out from its definition."""
    recent = np.array(counts) / sum(counts)
    return float(sum((p - 0.1) * np.log(p / 0.1) for p in recent))


def recent_values(counts: list[int]) -> np.ndarray:
    """Values with the given count in each tenth of REFERENCE."""
    return np.repeat((np.arange(10) * 100 + 50.0) ** 2, counts)


def inputs(values: np.ndarray, moved: dict[str, np.ndarray] | None = None) -> pd.DataFrame:
    """All 13 model inputs holding `values`, except those given their own in `moved`."""
    return pd.DataFrame({c: (moved or {}).get(c, values) for c in FEATURE_COLUMNS})


# Every tenth keeps at least one value: the definition takes a logarithm, so it has no value at 0.
@given(st.lists(st.integers(1, 400), min_size=10, max_size=10))
@example(CALM)
@example([1, 100, 100, 100, 100, 100, 100, 100, 100, 199])
@example([400, 1, 1, 1, 1, 1, 1, 1, 1, 1])
def test_psi_matches_its_definition_over_tenths_of_the_reference(counts: list[int]) -> None:
    """`psi`: how far an input's recent values have moved, as the population stability index."""
    psi = population_stability_index(REFERENCE, recent_values(counts), bins=10)
    assert psi == pytest.approx(textbook_psi(counts), abs=1e-9)


@pytest.mark.parametrize(("beyond", "end"), [(-1e9, 0), (1e9, 9)], ids=["lower", "higher"])
def test_values_beyond_the_reference_range_still_count_as_moved(beyond: float, end: int) -> None:
    """Half of a middle tenth moves past anything seen before, so it joins the end tenth.

    Dropping such values would hide the part of `psi` that moved furthest.
    """
    values = recent_values(CALM)
    values[500:550] = beyond  # half of the sixth tenth
    counts = [100, 100, 100, 100, 100, 50, 100, 100, 100, 100]
    counts[end] += 50
    psi = population_stability_index(REFERENCE, values, bins=10)
    assert psi == pytest.approx(textbook_psi(counts), abs=1e-9)


def test_an_input_is_drifted_above_020_and_not_below() -> None:
    """`drifted`: whether this input's shift from training is above 0.20."""
    assert textbook_psi(JUST_UNDER) < 0.20 < textbook_psi(JUST_OVER)
    for counts, expected in ((JUST_UNDER, False), (JUST_OVER, True)):
        report = compute_drift(inputs(REFERENCE), inputs(recent_values(counts)), DAY)
        assert [f.drifted for f in report.features] == [expected] * len(FEATURE_COLUMNS)


@pytest.mark.parametrize(("moved", "retrain"), [(0, False), (3, False), (4, True), (13, True)])
def test_thirty_percent_of_the_inputs_is_the_retrain_line(moved: int, retrain: bool) -> None:
    """`share_drifted`: at 30% or more of the 13 inputs, the model is retrained early.

    Three inputs are 23% and four are 31%. Only the inputs that moved are named as drifted.
    """
    names = list(FEATURE_COLUMNS[:moved])
    calm = recent_values(CALM)
    recent = inputs(calm, dict.fromkeys(names, calm + 1e7))
    report = compute_drift(inputs(REFERENCE), recent, DAY)
    assert [f.feature for f in report.features if f.drifted] == names
    assert report.share_drifted == pytest.approx(moved / 13)
    assert report.drifted is retrain
