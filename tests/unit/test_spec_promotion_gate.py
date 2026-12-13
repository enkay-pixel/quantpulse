"""Spec tests for the promotion gate, properties P1-P10 and the defaults in P14.

Written from docs/specs/promotion-gate.md alone. Each test is named for the property it
checks, and builds its inputs so that only the rule under test can decide. `spec_verdict`
restates the spec's Terms with P6 and P8, so the "if and only if" properties are checked over
random inputs as well as on the boundaries pinned with `@example`.

A test that needs a rule decision the code may not implement yet names it in its failure
message: decision 1 (a champion whose IC is NaN is judged as first), decision 3 (a NaN in any
of the candidate's metrics blocks it), decision 4 (a Sharpe of exactly the floor clears it) and
decision 5 (a champion whose Sharpe is NaN means the candidate must clear the first-champion
floor instead of the veto).
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import assume, event, example, given
from hypothesis import strategies as st

from quantpulse.ml.promotion import PromotionDecision, PromotionPolicy, decide_promotion

SHARPE, IC, DD = "holdout_sharpe", "holdout_ic", "holdout_max_drawdown"
NAN = float("nan")

#: The spec's defaults (Terms and P14), written out here so no test reads them from the code.
SPEC_DEFAULTS: dict[str, float] = {
    "min_ic_improvement": 0.006,
    "max_drawdown_floor": -0.35,
    "min_ic": 0.0,
    "max_sharpe_regression": 0.50,
    "min_first_sharpe": 0.0,
}


class _Missing:
    """A metric left out of its dict, which the spec counts as NaN."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()


def metric_dict(values: dict[str, Any]) -> dict[str, float]:
    return {key: v for key, v in values.items() if v is not MISSING}


def policy_from(**fields: float) -> PromotionPolicy:
    """A policy with the spec's defaults in every field not given."""
    return PromotionPolicy(**{**SPEC_DEFAULTS, **fields})


@dataclass(frozen=True)
class Case:
    """One call to the gate: `decide_promotion(candidate, champion, policy, baseline=...)`."""

    candidate: dict[str, float]
    champion: dict[str, float] | None
    policy: PromotionPolicy | None
    baseline: dict[str, float] | None


def decide(case: Case) -> PromotionDecision:
    # Copies, so a gate that modified its inputs could not change the case being reported;
    # P10 checks that separately.
    return decide_promotion(
        copy.deepcopy(case.candidate),
        copy.deepcopy(case.champion),
        case.policy,
        baseline=copy.deepcopy(case.baseline),
    )


# --- The spec's rules, restated -------------------------------------------------------------


@dataclass(frozen=True)
class Rules:
    margin: float
    floor: float
    min_ic: float
    regression: float
    first_sharpe: float


def rules(policy: PromotionPolicy | None) -> Rules:
    """The policy's values, or the spec's defaults when it is None (Interface)."""
    fields = (
        SPEC_DEFAULTS if policy is None else {name: getattr(policy, name) for name in SPEC_DEFAULTS}
    )
    return Rules(
        margin=fields["min_ic_improvement"],
        floor=fields["max_drawdown_floor"],
        min_ic=fields["min_ic"],
        regression=fields["max_sharpe_regression"],
        first_sharpe=fields["min_first_sharpe"],
    )


def value(metrics: dict[str, float] | None, key: str) -> float:
    """A missing key counts as NaN (Terms)."""
    return NAN if metrics is None else metrics.get(key, NAN)


def clears_veto(sharpe: float, champion_sharpe: float, regression: float) -> bool:
    """`sharpe >= champion_sharpe - regression`, decided in exact arithmetic.

    The spec pins how the IC margins round (boundaries are built as `ic + margin` in floating
    point), but not how the veto does. A case within a few ulps of the veto line, short of an
    exact tie, is discarded rather than given a guessed answer."""
    gap = Fraction(sharpe) - Fraction(champion_sharpe) + Fraction(regression)
    scale = max(abs(sharpe), abs(champion_sharpe), abs(regression))
    if gap != 0 and abs(gap) <= 4 * math.ulp(scale):
        assume(False)
    return gap >= 0


def spec_verdict(case: Case) -> bool:
    """Whether the spec promotes this case: the Terms, with P6 and P8."""
    r = rules(case.policy)
    sharpe, ic, dd = (value(case.candidate, key) for key in (SHARPE, IC, DD))
    # Passes the floors.
    if any(math.isnan(x) for x in (sharpe, ic, dd)) or ic < r.min_ic or dd < r.floor:
        return False
    # Clears the baseline. The margin sum is taken in floating point, as the spec builds it.
    if case.baseline is not None:
        baseline_ic = value(case.baseline, IC)
        if math.isnan(baseline_ic) or ic < baseline_ic + r.margin:
            return False
    champion_ic = value(case.champion, IC)
    if math.isnan(champion_ic):  # judged as first (P6)
        return sharpe >= r.first_sharpe
    if ic < champion_ic + r.margin:  # P7
        return False
    champion_sharpe = value(case.champion, SHARPE)
    if math.isnan(champion_sharpe):  # decision 5
        return sharpe >= r.first_sharpe
    return clears_veto(sharpe, champion_sharpe, r.regression)


# --- Strategies -------------------------------------------------------------------------------

# Finite floats only (infinities are out of scope), kept below 1e300 so that a value plus a
# margin cannot overflow to infinity.
SMALL = st.floats(-3.0, 3.0, allow_nan=False, allow_infinity=False)
WIDE = st.floats(-1e300, 1e300, allow_nan=False, allow_infinity=False)
FINITE = st.one_of(SMALL, WIDE)
# Multiples of 1/1024 below 2**30: sums and differences of three of them are exact, so a
# value built on the veto line is exactly on it.
STEP = 1 / 1024
GRID = st.integers(-(2**40), 2**40).map(lambda k: k * STEP)
NUMBER = st.one_of(FINITE, GRID)
UNMEASURED = st.sampled_from([NAN, MISSING])
ANY_VALUE = st.one_of(NUMBER, UNMEASURED)

POLICIES = st.one_of(
    st.none(),
    NUMBER.map(lambda m: policy_from(min_ic_improvement=m)),
    st.builds(
        PromotionPolicy,
        min_ic_improvement=NUMBER,
        max_drawdown_floor=NUMBER,
        min_ic=NUMBER,
        max_sharpe_regression=NUMBER,
        min_first_sharpe=NUMBER,
    ),
)

#: The champion as the gate sees it:
#: "none"       the market has no champion;
#: "nan_ic"     its IC is NaN or missing, so the candidate is judged as first (decision 1);
#: "measured"   its IC and Sharpe are both measured;
#: "nan_sharpe" its IC is measured and its Sharpe is NaN or missing (decision 5).
ALL_KINDS = ("none", "nan_ic", "measured", "nan_sharpe")
#: The kinds whose handling the decisions do not change.
SETTLED_KINDS = ("none", "measured")


def number(x: Any) -> float:
    return NAN if x is MISSING else float(x)


def up(x: float) -> float:
    return math.nextafter(x, math.inf)


def down(x: float) -> float:
    return math.nextafter(x, -math.inf)


def near(draw: Callable[..., Any], anchors: Sequence[float]) -> float:
    """A free value, or one exactly on a boundary, or the float either side of it."""
    usable = [a for a in anchors if math.isfinite(a)]
    how = draw(st.sampled_from(("free", "on", "above", "below")) if usable else st.just("free"))
    if how == "free":
        return float(draw(NUMBER))
    anchor = draw(st.sampled_from(usable))
    return {"on": anchor, "above": up(anchor), "below": down(anchor)}[how]


def highest_addend(target: float, margin: float) -> float:
    """A value x with `x + margin <= target` in floating point, as close as rounding allows."""
    x = target - margin
    while x + margin > target:
        x = down(x)
    return x


@st.composite
def gate_case(
    draw: Callable[..., Any],
    kinds: Sequence[str],
    *,
    measured_candidate: bool = True,
    finite_only: bool = False,
) -> Case:
    """A random case whose candidate values sit near the rules' boundaries, so that both
    verdicts are common. Metrics the spec says play no part are drawn freely."""
    kind = draw(st.sampled_from(kinds))
    policy = draw(POLICIES)
    r = rules(policy)
    other = NUMBER if finite_only else ANY_VALUE

    baseline = None
    baseline_ic = NAN
    if draw(st.booleans()):
        raw = draw(NUMBER if finite_only else st.one_of(NUMBER, UNMEASURED))
        baseline_ic = number(raw)
        baseline = metric_dict({IC: raw, SHARPE: draw(other), DD: draw(other)})

    champion = None
    champion_ic = champion_sharpe = NAN
    if kind != "none":
        raw_ic = draw(UNMEASURED) if kind == "nan_ic" else draw(NUMBER)
        sharpe_values = {
            "nan_ic": ANY_VALUE,  # plays no part when judged as first (P6)
            "measured": NUMBER,
            "nan_sharpe": UNMEASURED,
        }[kind]
        raw_sharpe = draw(sharpe_values)
        champion_ic, champion_sharpe = number(raw_ic), number(raw_sharpe)
        champion = metric_dict({IC: raw_ic, SHARPE: raw_sharpe, DD: draw(other)})

    sharpe = near(draw, [r.first_sharpe, champion_sharpe - r.regression])
    ic = near(draw, [r.min_ic, baseline_ic + r.margin, champion_ic + r.margin])
    dd = near(draw, [r.floor])
    values: dict[str, Any] = {SHARPE: sharpe, IC: ic, DD: dd}
    if not measured_candidate:
        values = {key: draw(st.one_of(st.just(v), UNMEASURED)) for key, v in values.items()}
    return Case(metric_dict(values), champion, policy, baseline)


EDGES = (None, "min_ic", "floor", "baseline", "champion", "first_sharpe", "veto")


@st.composite
def boundary_case(
    draw: Callable[..., Any],
    edge: str | None,
    *,
    below: bool = False,
    kinds: Sequence[str] = SETTLED_KINDS,
    baseline_given: bool | None = None,
    finite_only: bool = False,
) -> Case:
    """A case where every rule passes, except that the rule `edge` sits exactly on its
    boundary (which passes) or, with `below`, one step under it (which does not).

    With `edge=None` every rule passes, many of them with equality."""
    assert edge in EDGES
    kind = draw(st.sampled_from(kinds))
    assert edge not in ("champion", "veto") or kind in ("measured", "nan_sharpe")
    assert edge != "veto" or kind == "measured"
    assert edge != "first_sharpe" or kind != "measured"
    other = NUMBER if finite_only else ANY_VALUE
    measured_ic = kind in ("measured", "nan_sharpe")
    margin = draw(NUMBER)
    with_baseline = edge == "baseline" or (
        draw(st.booleans()) if baseline_given is None else baseline_given
    )

    # Candidate IC. On a margin edge it is built as the spec builds it: `ic + margin`.
    baseline_ic = champion_ic = NAN
    if edge == "baseline":
        baseline_ic = draw(NUMBER)
        ic = baseline_ic + margin
    elif edge == "champion":
        champion_ic = draw(NUMBER)
        ic = champion_ic + margin
    else:
        ic = draw(NUMBER)
    if below and edge in ("baseline", "champion"):
        ic = down(ic)
    if with_baseline and edge != "baseline":
        baseline_ic = min(draw(NUMBER), highest_addend(ic, margin))
    if measured_ic and edge != "champion":
        champion_ic = min(draw(NUMBER), highest_addend(ic, margin))

    def threshold(at: float, on_edge: bool) -> float:
        if on_edge:
            return up(at) if below else at
        return min(draw(NUMBER), at)

    min_ic = threshold(ic, edge == "min_ic")
    dd = draw(NUMBER)
    floor = threshold(dd, edge == "floor")

    sharpe = draw(GRID)
    if kind == "measured":
        regression = draw(GRID)
        gap = 0.0 if edge == "veto" else abs(draw(GRID))
        if edge == "veto" and below:
            gap = -STEP
        champion_sharpe: Any = sharpe + regression - gap  # exact on the grid
        first_sharpe = draw(NUMBER)  # plays no part against a measured champion (P8)
    else:
        regression = draw(NUMBER)  # plays no part when judged as first, or by decision 5
        first_sharpe = threshold(sharpe, edge == "first_sharpe")
        champion_sharpe = draw(UNMEASURED) if kind == "nan_sharpe" else draw(other)

    champion = None
    if kind != "none":
        raw_ic = draw(UNMEASURED) if kind == "nan_ic" else champion_ic
        champion = metric_dict({IC: raw_ic, SHARPE: champion_sharpe, DD: draw(other)})
    baseline = None
    if with_baseline:
        baseline = metric_dict({IC: baseline_ic, SHARPE: draw(other), DD: draw(other)})
    policy = PromotionPolicy(
        min_ic_improvement=margin,
        max_drawdown_floor=floor,
        min_ic=min_ic,
        max_sharpe_regression=regression,
        min_first_sharpe=first_sharpe,
    )
    return Case({SHARPE: sharpe, IC: ic, DD: dd}, champion, policy, baseline)


def well_formed(decision: PromotionDecision) -> None:
    """P10's shape, which holds for every decision whatever its verdict."""
    assert isinstance(decision, PromotionDecision), f"P10: returned {type(decision).__name__}"
    assert type(decision.promote) is bool, f"P10: promote is {type(decision.promote).__name__}"
    assert isinstance(decision.reason, str), f"P10: reason is {type(decision.reason).__name__}"
    assert decision.reason != "", "P10: the reason is empty"


def expect(case: Case, promote: bool, why: str) -> None:
    """Check the case against the spec's rules first (a failure there is the test's own
    mistake), then against the gate."""
    assert spec_verdict(case) is promote, f"test construction: the spec does not say {promote}"
    decision = decide(case)
    well_formed(decision)
    assert decision.promote is promote, (
        f"{why}: expected {'promotion' if promote else 'rejection'}, "
        f"got {'promotion' if decision.promote else 'rejection'} ({decision.reason!r})"
    )


# --- The spec's Examples table ------------------------------------------------------------------
# Every policy field but the margin is the default. The margins are the table's own inputs to
# the pure rule, not read as any market's value.


def table_row(
    candidate: tuple[float, float, float],
    champion: tuple[float, float] | None,
    baseline_ic: float,
    margin: float,
) -> Case:
    sharpe, ic, dd = candidate
    return Case(
        {SHARPE: sharpe, IC: ic, DD: dd},
        None if champion is None else {SHARPE: champion[0], IC: champion[1]},
        policy_from(min_ic_improvement=margin),
        {IC: baseline_ic},
    )


TABLE: dict[str, tuple[Case, bool, str]] = {
    "E1": (table_row((-0.8, 0.05, -0.10), (1.0, NAN), 0.00, 0.006), False, "decision 1"),
    "E2": (table_row((0.3, 0.05, -0.10), (1.0, NAN), 0.00, 0.006), True, "decision 1"),
    "E3": (table_row((0.5, 0.05, -0.35), None, 0.00, 0.006), True, "decision 2"),
    "E4": (table_row((0.5, 0.05, NAN), None, 0.00, 0.006), False, "decision 3"),
    "E5": (table_row((0.0, 0.05, -0.10), None, 0.00, 0.006), True, "decision 4"),
    "E6": (table_row((0.75, 0.05, -0.10), (1.2, 0.03), 0.00, 0.026), False, "IC margin"),
    "E7": (table_row((0.5, 0.06, -0.10), (1.2, 0.03), 0.00, 0.026), False, "the veto"),
    "E8": (table_row((0.75, 0.06, -0.10), (1.2, 0.03), 0.00, 0.026), True, "the veto"),
    "E9": (table_row((-0.3, 0.06, -0.10), (0.1, 0.03), 0.00, 0.026), True, "no floor"),
    "E10": (table_row((-0.2, 0.06, -0.10), (NAN, 0.03), 0.00, 0.026), False, "decision 5"),
    "E11": (table_row((0.0, 0.06, -0.10), (NAN, 0.03), 0.00, 0.026), True, "decisions 4 and 5"),
}


def worked_example(name: str, prop: str) -> None:
    case, promote, about = TABLE[name]
    expect(case, promote, f"{prop} worked example {name} ({about})")


GOOD = {SHARPE: 0.5, IC: 0.05, DD: -0.10}
MEASURED_CHAMPION = {SHARPE: 1.2, IC: 0.03}
#: Clears MEASURED_CHAMPION's margin and veto with room to spare.
GOOD_VS_CHAMPION = {SHARPE: 0.75, IC: 0.06, DD: -0.10}


def with_policy(case: Case, **fields: float) -> Case:
    """The same case with some policy fields changed and the rest kept."""
    policy = case.policy if case.policy is not None else policy_from()
    return replace(case, policy=replace(policy, **fields))


# --- P1 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("unmeasured", [NAN, MISSING], ids=["nan", "missing"])
@pytest.mark.parametrize("metric", [SHARPE, IC, DD])
@given(
    case=st.one_of(
        boundary_case(None, kinds=ALL_KINDS),
        gate_case(ALL_KINDS, measured_candidate=False),
    )
)
@example(case=TABLE["E3"][0])
@example(case=Case(GOOD, None, None, None))
@example(case=TABLE["E8"][0])
def test_p1_a_candidate_with_an_unmeasured_metric_is_never_promoted(
    metric: str, unmeasured: Any, case: Case
) -> None:
    candidate = metric_dict({**case.candidate, metric: unmeasured})
    decision = decide(replace(case, candidate=candidate))
    assert not decision.promote, (
        f"P1 (decision 3): a candidate whose {metric} is {unmeasured!r} was promoted "
        f"({decision.reason!r})"
    )


def test_p1_worked_example_e4() -> None:
    worked_example("E4", "P1")


# --- P2 -------------------------------------------------------------------------------------


@given(case=boundary_case("min_ic", below=True))
@example(case=Case({**GOOD, IC: down(0.0)}, None, None, None))
@example(case=Case({**GOOD, IC: -0.01}, None, None, {IC: -0.02}))
def test_p2_an_ic_below_min_ic_is_rejected(case: Case) -> None:
    expect(case, False, "P2: IC below min_ic")


@given(case=boundary_case("min_ic"))
@example(case=Case({**GOOD, IC: 0.0}, None, None, None))
@example(case=Case({**GOOD, IC: 0.0}, {SHARPE: 0.5, IC: -0.01}, None, {IC: -0.01}))
def test_p2_an_ic_exactly_at_min_ic_is_not_a_reason_to_reject(case: Case) -> None:
    expect(case, True, "P2: IC exactly at min_ic")


# --- P3 -------------------------------------------------------------------------------------


@given(case=boundary_case("floor", below=True))
@example(case=Case({**GOOD, DD: down(-0.35)}, None, None, {IC: 0.0}))
@example(case=Case({**GOOD_VS_CHAMPION, DD: down(-0.35)}, MEASURED_CHAMPION, None, None))
def test_p3_a_drawdown_below_the_floor_is_rejected(case: Case) -> None:
    expect(case, False, "P3: drawdown below max_drawdown_floor")


@given(case=boundary_case("floor"))
@example(case=TABLE["E3"][0])
@example(case=Case({**GOOD_VS_CHAMPION, DD: -0.35}, MEASURED_CHAMPION, None, None))
def test_p3_a_drawdown_exactly_at_the_floor_is_not_a_reason_to_reject(case: Case) -> None:
    expect(case, True, "P3 (decision 2): drawdown exactly at max_drawdown_floor")


def test_p3_worked_example_e3() -> None:
    worked_example("E3", "P3")


# --- P4 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("unmeasured", [NAN, MISSING], ids=["nan", "missing"])
@given(case=boundary_case(None, baseline_given=True))
@example(case=TABLE["E3"][0])
@example(case=TABLE["E8"][0])
def test_p4_a_baseline_whose_ic_is_unmeasured_blocks_the_candidate(
    unmeasured: Any, case: Case
) -> None:
    assert case.baseline is not None
    baseline = metric_dict({**case.baseline, IC: unmeasured})
    expect(replace(case, baseline=baseline), False, f"P4: baseline IC {unmeasured!r}")


# --- P5 -------------------------------------------------------------------------------------


@given(case=boundary_case("baseline", below=True))
@example(case=Case({**GOOD, IC: down(0.0 + 0.006)}, None, None, {IC: 0.0}))
@example(case=Case({**GOOD, IC: down(0.03 + 0.006)}, None, None, {IC: 0.03}))
@example(
    case=Case(
        {**GOOD, IC: down(0.04 + 0.02)},
        {SHARPE: 0.5, IC: 0.0},
        policy_from(min_ic_improvement=0.02),
        {IC: 0.04},
    )
)
def test_p5_an_ic_below_the_baseline_plus_the_margin_is_rejected(case: Case) -> None:
    expect(case, False, "P5: IC below baseline IC + margin")


# 0.03 + 0.006 and 0.04 + 0.02 round down in floating point, so `ic - baseline_ic >= margin`
# would reject where `ic >= baseline_ic + margin` (the spec's construction) does not.
@given(case=boundary_case("baseline"))
@example(case=Case({**GOOD, IC: 0.0 + 0.006}, None, None, {IC: 0.0}))
@example(case=Case({**GOOD, IC: 0.03 + 0.006}, None, None, {IC: 0.03}))
@example(
    case=Case(
        {**GOOD, IC: 0.04 + 0.02},
        {SHARPE: 0.5, IC: 0.0},
        policy_from(min_ic_improvement=0.02),
        {IC: 0.04},
    )
)
def test_p5_an_ic_exactly_at_the_baseline_plus_the_margin_is_not_a_reason_to_reject(
    case: Case,
) -> None:
    expect(case, True, "P5: IC exactly at baseline IC + margin")


# --- P6 -------------------------------------------------------------------------------------


@given(case=gate_case(("none",)))
@example(case=TABLE["E3"][0])
@example(case=TABLE["E5"][0])
def test_p6_with_no_champion_the_floors_the_baseline_and_the_sharpe_floor_decide(
    case: Case,
) -> None:
    promote = spec_verdict(case)
    event(f"spec verdict: {'promote' if promote else 'reject'}")
    expect(case, promote, "P6: judged as first (no champion)")


@given(case=gate_case(("nan_ic",)))
@example(case=TABLE["E1"][0])
@example(case=TABLE["E2"][0])
@example(case=Case({**GOOD, SHARPE: down(0.0)}, {SHARPE: 2.0}, None, {IC: 0.0}))
def test_p6_a_champion_whose_ic_is_unmeasured_is_judged_as_first(case: Case) -> None:
    promote = spec_verdict(case)
    event(f"spec verdict: {'promote' if promote else 'reject'}")
    expect(case, promote, "P6 (decision 1): champion IC unmeasured, judged as first")


@given(case=boundary_case("first_sharpe", kinds=("none",)))
@example(case=TABLE["E5"][0])
@example(case=Case({**GOOD, SHARPE: 0.0}, None, None, None))
def test_p6_a_sharpe_exactly_at_min_first_sharpe_clears_the_floor(case: Case) -> None:
    expect(case, True, "P6 (decision 4): Sharpe exactly at min_first_sharpe")


@given(case=boundary_case("first_sharpe", below=True, kinds=("none",)))
@example(case=Case({**GOOD, SHARPE: down(0.0)}, None, None, {IC: 0.0}))
@example(case=Case({**GOOD, SHARPE: -0.8}, None, None, None))
def test_p6_a_sharpe_below_min_first_sharpe_is_rejected(case: Case) -> None:
    expect(case, False, "P6: Sharpe below min_first_sharpe")


@pytest.mark.parametrize("name", ["E1", "E2", "E5"])
def test_p6_worked_examples(name: str) -> None:
    worked_example(name, "P6")


# --- P7 -------------------------------------------------------------------------------------


@given(case=boundary_case("champion", below=True, kinds=("measured", "nan_sharpe")))
@example(case=Case({**GOOD_VS_CHAMPION, IC: down(0.03 + 0.006)}, MEASURED_CHAMPION, None, None))
@example(case=Case({**GOOD, IC: down(0.05 + 0.006)}, {SHARPE: 0.5, IC: 0.05}, None, {IC: 0.0}))
def test_p7_an_ic_below_the_champion_plus_the_margin_is_rejected(case: Case) -> None:
    expect(case, False, "P7: IC below champion IC + margin")


# 0.03 + 0.006 and 0.05 + 0.006 round down in floating point (see P5).
@given(case=boundary_case("champion", kinds=("measured",)))
@example(case=Case({**GOOD_VS_CHAMPION, IC: 0.03 + 0.006}, MEASURED_CHAMPION, None, None))
@example(case=Case({**GOOD, IC: 0.05 + 0.006}, {SHARPE: 0.5, IC: 0.05}, None, {IC: 0.0}))
@example(
    case=Case(
        {**GOOD_VS_CHAMPION, IC: 0.03 + 0.02},
        MEASURED_CHAMPION,
        policy_from(min_ic_improvement=0.02),
        {IC: 0.0},
    )
)
def test_p7_an_ic_exactly_at_the_champion_plus_the_margin_is_not_a_reason_to_reject(
    case: Case,
) -> None:
    expect(case, True, "P7: IC exactly at champion IC + margin")


def test_p7_worked_example_e6() -> None:
    worked_example("E6", "P7")


# --- P8 -------------------------------------------------------------------------------------


@given(case=gate_case(("measured",)))
@example(case=TABLE["E8"][0])
@example(case=TABLE["E9"][0])
def test_p8_against_a_measured_champion_the_margin_and_the_veto_decide(case: Case) -> None:
    promote = spec_verdict(case)
    event(f"spec verdict: {'promote' if promote else 'reject'}")
    expect(case, promote, "P8: against a champion with a measured IC and Sharpe")


@given(case=gate_case(("nan_sharpe",)))
@example(case=TABLE["E10"][0])
@example(case=TABLE["E11"][0])
def test_p8_against_a_champion_whose_sharpe_is_unmeasured_the_first_floor_replaces_the_veto(
    case: Case,
) -> None:
    promote = spec_verdict(case)
    event(f"spec verdict: {'promote' if promote else 'reject'}")
    expect(case, promote, "P8 (decision 5): champion Sharpe unmeasured, floor instead of veto")


@given(case=boundary_case("veto", kinds=("measured",)))
@example(case=Case({**GOOD, SHARPE: 1.0, IC: 0.06}, {SHARPE: 1.5, IC: 0.03}, None, None))
@example(case=Case({**GOOD, SHARPE: -0.5, IC: 0.06}, {SHARPE: 0.0, IC: 0.03}, None, {IC: 0.0}))
def test_p8_a_sharpe_exactly_at_the_veto_line_clears_the_veto(case: Case) -> None:
    expect(case, True, "P8: Sharpe exactly at champion Sharpe - max_sharpe_regression")


@given(case=boundary_case("veto", below=True, kinds=("measured",)))
@example(case=Case({**GOOD, SHARPE: 1.0 - STEP, IC: 0.06}, {SHARPE: 1.5, IC: 0.03}, None, None))
@example(case=TABLE["E7"][0])
def test_p8_a_sharpe_below_the_veto_line_is_rejected(case: Case) -> None:
    expect(case, False, "P8: Sharpe below champion Sharpe - max_sharpe_regression")


@st.composite
def changed_policy_field(
    draw: Callable[..., Any], kinds: Sequence[str], field: str
) -> tuple[Case, Case]:
    case = with_policy(draw(gate_case(kinds)))
    return case, with_policy(case, **{field: draw(NUMBER)})


@given(pair=changed_policy_field(("measured",), "min_first_sharpe"))
@example(pair=(TABLE["E9"][0], with_policy(TABLE["E9"][0], min_first_sharpe=1.0)))
def test_p8_min_first_sharpe_plays_no_part_against_a_measured_champion(
    pair: tuple[Case, Case],
) -> None:
    before, after = pair
    assert decide(before).promote == decide(after).promote, (
        "P8: changing min_first_sharpe changed the verdict against a measured champion"
    )


@given(pair=changed_policy_field(("nan_sharpe",), "max_sharpe_regression"))
@example(pair=(TABLE["E11"][0], with_policy(TABLE["E11"][0], max_sharpe_regression=-5.0)))
@example(
    pair=(
        with_policy(Case(GOOD_VS_CHAMPION, {IC: 0.03}, None, None)),
        with_policy(Case(GOOD_VS_CHAMPION, {IC: 0.03}, None, None), max_sharpe_regression=-5.0),
    )
)
def test_p8_the_veto_plays_no_part_when_the_champions_sharpe_is_unmeasured(
    pair: tuple[Case, Case],
) -> None:
    before, after = pair
    assert decide(before).promote == decide(after).promote, (
        "P8 (decision 5): changing max_sharpe_regression changed the verdict against a "
        "champion whose Sharpe is unmeasured"
    )


@pytest.mark.parametrize("name", ["E7", "E8", "E9", "E10", "E11"])
def test_p8_worked_examples(name: str) -> None:
    worked_example(name, "P8")


# --- P9 -------------------------------------------------------------------------------------
# Over finite metric values only, as the property says.


def raise_value(draw: Callable[..., Any], old: float, ceiling: float = 1e300) -> float:
    return draw(
        st.one_of(st.just(min(up(old), max(old, ceiling))), st.floats(old, max(old, ceiling)))
    )


def lower_value(draw: Callable[..., Any], old: float) -> float:
    return draw(st.one_of(st.just(down(old)), st.floats(min(old, -1e300), old)))


@st.composite
def raised_candidate(draw: Callable[..., Any]) -> tuple[str, Case, Case]:
    metric = draw(st.sampled_from([IC, SHARPE, DD]))
    case = draw(boundary_case(None, finite_only=True))
    old = case.candidate[metric]
    if metric == DD:
        assume(old <= 0.0)  # raising a drawdown moves it toward zero
        new = raise_value(draw, old, ceiling=0.0)
    else:
        new = raise_value(draw, old)
    return metric, case, replace(case, candidate={**case.candidate, metric: new})


def _raised(case: Case, metric: str, new: float) -> tuple[str, Case, Case]:
    return metric, case, replace(case, candidate={**case.candidate, metric: new})


_AT_THE_MARGIN = Case(
    {SHARPE: 0.75, IC: 0.03 + 0.02, DD: -0.35},
    MEASURED_CHAMPION,
    policy_from(min_ic_improvement=0.02),
    {IC: 0.0},
)


@given(change=raised_candidate())
@example(change=_raised(_AT_THE_MARGIN, IC, up(0.03 + 0.02)))
@example(change=_raised(_AT_THE_MARGIN, DD, -0.30))
@example(change=_raised(TABLE["E5"][0], SHARPE, 0.25))
def test_p9_raising_a_candidate_metric_never_turns_a_promotion_into_a_rejection(
    change: tuple[str, Case, Case],
) -> None:
    metric, before, after = change
    assume(decide(before).promote)
    decision = decide(after)
    assert decision.promote, (
        f"P9: raising the candidate's {metric} from {before.candidate[metric]!r} to "
        f"{after.candidate[metric]!r} turned a promotion into a rejection ({decision.reason!r})"
    )


COMPETITOR_VALUES = (("champion", IC), ("champion", SHARPE), ("baseline", IC))


@st.composite
def lowered_competitor(draw: Callable[..., Any]) -> tuple[str, Case, Case]:
    who, key = draw(st.sampled_from(COMPETITOR_VALUES))
    case = draw(boundary_case(None, kinds=("measured",), baseline_given=True, finite_only=True))
    metrics = getattr(case, who)
    lowered = {**metrics, key: lower_value(draw, metrics[key])}
    return f"{who} {key}", case, replace(case, **{who: lowered})


@given(change=lowered_competitor())
@example(
    change=(
        "champion holdout_sharpe",
        Case({**GOOD, SHARPE: 1.0, IC: 0.06}, {SHARPE: 1.5, IC: 0.03}, None, {IC: 0.0}),
        Case({**GOOD, SHARPE: 1.0, IC: 0.06}, {SHARPE: 1.25, IC: 0.03}, None, {IC: 0.0}),
    )
)
@example(
    change=(
        "champion holdout_ic",
        _AT_THE_MARGIN,
        replace(_AT_THE_MARGIN, champion={**MEASURED_CHAMPION, IC: down(0.03)}),
    )
)
@example(
    change=(
        "baseline holdout_ic",
        Case({**GOOD, IC: 0.03 + 0.006}, None, None, {IC: 0.03}),
        Case({**GOOD, IC: 0.03 + 0.006}, None, None, {IC: 0.0}),
    )
)
def test_p9_lowering_the_champion_or_the_baseline_never_turns_a_promotion_into_a_rejection(
    change: tuple[str, Case, Case],
) -> None:
    what, before, after = change
    assume(decide(before).promote)
    decision = decide(after)
    assert decision.promote, (
        f"P9: lowering the {what} turned a promotion into a rejection ({decision.reason!r})"
    )


#: Each field, and whether a stricter policy has it larger (True) or smaller (False).
STRICTER = {
    "min_ic_improvement": True,
    "min_ic": True,
    "min_first_sharpe": True,
    "max_drawdown_floor": True,
    "max_sharpe_regression": False,
}


@st.composite
def stricter_policy(draw: Callable[..., Any]) -> tuple[Case, Case]:
    case = draw(gate_case(SETTLED_KINDS, finite_only=True))
    policy = case.policy if case.policy is not None else policy_from()
    fields = {}
    for name, larger in STRICTER.items():
        old = getattr(policy, name)
        how = draw(st.sampled_from(("same", "step", "free")))
        if how == "step":
            fields[name] = up(old) if larger else down(old)
        elif how == "free":
            x = draw(NUMBER)
            fields[name] = max(old, x) if larger else min(old, x)
    return replace(case, policy=policy), replace(case, policy=replace(policy, **fields))


@given(change=stricter_policy())
@example(change=(TABLE["E6"][0], with_policy(TABLE["E6"][0], min_ic_improvement=0.03)))
@example(change=(TABLE["E7"][0], with_policy(TABLE["E7"][0], max_sharpe_regression=0.25)))
@example(
    change=(
        Case({**GOOD, DD: down(-0.35)}, None, None, None),
        with_policy(Case({**GOOD, DD: down(-0.35)}, None, None, None), max_drawdown_floor=-0.30),
    )
)
def test_p9_a_stricter_policy_never_turns_a_rejection_into_a_promotion(
    change: tuple[Case, Case],
) -> None:
    before, after = change
    assume(not decide(before).promote)
    decision = decide(after)
    assert not decision.promote, (
        f"P9: tightening the policy from {before.policy} to {after.policy} turned a rejection "
        f"into a promotion ({decision.reason!r})"
    )


# --- P10 ------------------------------------------------------------------------------------

ANY_CASE = gate_case(ALL_KINDS, measured_candidate=False)


@given(case=ANY_CASE)
@example(case=TABLE["E4"][0])
@example(case=TABLE["E8"][0])
@example(case=Case({}, {}, None, {}))
# One rejection for each rule, so every way of saying no is checked for its shape too.
@example(case=Case(GOOD, None, None, {IC: NAN}))
@example(case=Case({**GOOD, SHARPE: -0.5}, None, None, {IC: 0.0}))
@example(case=TABLE["E3"][0])
@example(case=TABLE["E6"][0])
@example(case=TABLE["E7"][0])
@example(case=Case(GOOD_VS_CHAMPION, {IC: 0.03}, None, None))
def test_p10_the_decision_is_a_bool_and_a_non_empty_reason(case: Case) -> None:
    well_formed(decide(case))


def same_dict(a: dict[str, float] | None, b: dict[str, float] | None) -> bool:
    """Equal, counting NaN as equal to NaN."""
    if a is None or b is None:
        return a is b
    return a.keys() == b.keys() and all(
        a[k] == b[k] or (math.isnan(a[k]) and math.isnan(b[k])) for k in a
    )


@given(case=ANY_CASE)
@example(case=TABLE["E1"][0])
@example(case=TABLE["E10"][0])
def test_p10_the_gate_is_pure(case: Case) -> None:
    candidate, champion, baseline = (
        copy.deepcopy(case.candidate),
        copy.deepcopy(case.champion),
        copy.deepcopy(case.baseline),
    )
    first = decide_promotion(candidate, champion, case.policy, baseline=baseline)
    for name, given_dict, kept in (
        ("candidate", candidate, case.candidate),
        ("champion", champion, case.champion),
        ("baseline", baseline, case.baseline),
    ):
        assert same_dict(given_dict, kept), f"P10: the gate modified the {name} dict"
    second = decide(case)
    assert first == second, f"P10: the same inputs gave {first} and then {second}"


# --- P14 (the defaults; the production policy is in test_spec_promotion_gate_pipeline.py) ----


@pytest.mark.parametrize("name", list(SPEC_DEFAULTS))
def test_p14_the_default_policy_has_the_specs_values(name: str) -> None:
    actual = getattr(PromotionPolicy(), name)
    assert actual == SPEC_DEFAULTS[name], (
        f"P14: PromotionPolicy().{name} is {actual!r}, the spec says {SPEC_DEFAULTS[name]!r}"
    )
