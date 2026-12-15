"""Tests for docs/specs/options-pricing.md: the rules every correct Black-Scholes pricer obeys.

Each test is one property (P1-P13) or example (E1-E4) of the spec, checked on generated inputs
across the spec's domain for calls and puts. The pricer already obeys them, so these tests pass
on today's code; what proves they check something is the mutation run in the spec's "Done when"
(`make mutate MODULE=quantpulse.options.pricing`), which edits the pricer one small change at a
time and must see every edit that can change a result fail at least one test here.

The expected values come from the spec alone: identities, bounds, finite differences of the
pricer's own price, and published textbook figures. None is copied from the code's output.
"""

import dataclasses
import math
from collections.abc import Callable
from typing import Any

from hypothesis import example, given
from hypothesis import strategies as st

from quantpulse.options.pricing import Greeks, OptionType, black_scholes, years_to_expiry

KINDS: tuple[OptionType, OptionType] = ("call", "put")
FIELDS = ("price", "delta", "gamma", "theta", "vega")


@dataclasses.dataclass(frozen=True)
class Contract:
    spot: float
    strike: float
    t_years: float
    rate: float
    iv: float

    def price(self, kind: OptionType) -> Greeks:
        return black_scholes(self.spot, self.strike, self.t_years, self.rate, self.iv, kind)

    @property
    def disc(self) -> float:
        """The spec's `disc`: strike x exp(-rate x t_years), the strike's value today."""
        return self.strike * math.exp(-self.rate * self.t_years)


# The domain: spot in [1, 5000], strike / spot in [0.5, 2], t_years in [1/365, 3],
# rate in [0, 0.10] and iv in [0.05, 2.0].
SPOTS = st.floats(min_value=1.0, max_value=5000.0)
MONEYNESS = st.floats(min_value=0.5, max_value=2.0)
YEARS = st.floats(min_value=1 / 365, max_value=3.0)
RATES = st.floats(min_value=0.0, max_value=0.10)
VOLS = st.floats(min_value=0.05, max_value=2.0)


@st.composite
def contracts(draw: st.DrawFn) -> Contract:
    spot = draw(SPOTS)
    return Contract(
        spot=spot,
        strike=spot * draw(MONEYNESS),
        t_years=draw(YEARS),
        rate=draw(RATES),
        iv=draw(VOLS),
    )


# Named corners and cases. Each sits on a domain edge, or on the inputs a named mutant needs:
# a time other than one year (sqrt(t) = 1 hides volatility divided by sqrt(t)), a rate above zero
# (a zero rate hides theta's rate term), and spot or strike at exactly 1.
LOW_CORNER = Contract(spot=1.0, strike=0.5, t_years=1 / 365, rate=0.10, iv=0.05)
HIGH_CORNER = Contract(spot=5000.0, strike=10000.0, t_years=3.0, rate=0.0, iv=2.0)
DEEP_OTM_CALL = Contract(spot=1.0, strike=2.0, t_years=3.0, rate=0.10, iv=0.05)
SHARP_ATM = Contract(spot=100.0, strike=100.0, t_years=1 / 365, rate=0.05, iv=0.05)
WILD_ATM = Contract(spot=5000.0, strike=5000.0, t_years=1 / 365, rate=0.10, iv=2.0)
HALF_YEAR = Contract(spot=42.0, strike=40.0, t_years=0.5, rate=0.10, iv=0.20)
RATE_HEAVY = Contract(spot=100.0, strike=150.0, t_years=2.0, rate=0.10, iv=0.10)
NAMED = (LOW_CORNER, HIGH_CORNER, DEEP_OTM_CALL, SHARP_ATM, WILD_ATM, HALF_YEAR, RATE_HEAVY)


def scaled(field: str, value: float, spot: float) -> float:
    """The spec's "close to" scaling: price, theta and vega over spot, gamma times spot."""
    if field in ("price", "theta", "vega"):
        return value / spot
    if field == "gamma":
        return value * spot
    return value


def close_to(a: float, b: float) -> bool:
    """The spec's "close to": |a - b| <= 1e-3 x |b| + 1e-7, on already scaled values."""
    return abs(a - b) <= 1e-3 * abs(b) + 1e-7


def central_difference(f: Callable[[float], float], x: float, h: float) -> float:
    """(f(x + h) - f(x - h)) / (2h), all other inputs fixed."""
    return (f(x + h) - f(x - h)) / (2 * h)


def with_examples(test: Callable[..., Any]) -> Callable[..., Any]:
    """Pin every named contract for a test that takes a contract only."""
    for case in NAMED:
        test = example(c=case)(test)
    return test


def with_kind_examples(test: Callable[..., Any]) -> Callable[..., Any]:
    """Pin every named contract, as a call and as a put, for a test that takes both."""
    for case in NAMED:
        for kind in KINDS:
            test = example(c=case, kind=kind)(test)
    return test


# --- Price ---------------------------------------------------------------------------------


@given(c=contracts())
@with_examples
def test_p1_put_call_parity(c: Contract) -> None:
    """P1. Put-call parity: `call.price - put.price` equals `spot - disc` to within
    `1e-9 x spot`."""
    call, put = c.price("call"), c.price("put")
    assert abs((call.price - put.price) - (c.spot - c.disc)) <= 1e-9 * c.spot


@given(c=contracts())
@with_examples
def test_p2_price_bounds(c: Contract) -> None:
    """P2. Bounds: `max(spot - disc, 0) <= call.price <= spot` and
    `max(disc - spot, 0) <= put.price <= disc`, each to within `1e-9 x spot`."""
    tol = 1e-9 * c.spot
    call, put = c.price("call"), c.price("put")
    assert max(c.spot - c.disc, 0.0) - tol <= call.price <= c.spot + tol
    assert max(c.disc - c.spot, 0.0) - tol <= put.price <= c.disc + tol


@given(c=contracts(), kind=st.sampled_from(KINDS), lam=st.sampled_from([0.01, 7.3, 100.0]))
@example(c=LOW_CORNER, kind="call", lam=0.01)
@example(c=LOW_CORNER, kind="put", lam=100.0)
@example(c=HIGH_CORNER, kind="put", lam=0.01)
@example(c=HALF_YEAR, kind="call", lam=7.3)
@example(c=RATE_HEAVY, kind="put", lam=7.3)
@example(c=SHARP_ATM, kind="call", lam=100.0)
def test_p3_scaling_spot_and_strike_scales_the_result(
    c: Contract, kind: OptionType, lam: float
) -> None:
    """P3. Scale: multiplying `spot` and `strike` by any lambda in {0.01, 7.3, 100} multiplies
    `price`, `theta` and `vega` by lambda, divides `gamma` by lambda and leaves `delta` unchanged.
    Checked after the scaling in "close to" (each run divided or multiplied by its own `spot`):
    the two runs' values `a` and `b` satisfy `|a - b| <= 1e-9 x |b| + 1e-12`."""
    big = dataclasses.replace(c, spot=c.spot * lam, strike=c.strike * lam)
    base, moved = c.price(kind), big.price(kind)
    for field in FIELDS:
        b = scaled(field, getattr(base, field), c.spot)
        a = scaled(field, getattr(moved, field), big.spot)
        assert abs(a - b) <= 1e-9 * abs(b) + 1e-12, field


# --- Greeks match the price they come from -------------------------------------------------


@given(c=contracts(), kind=st.sampled_from(KINDS))
@with_kind_examples
def test_p4_delta_is_the_slope_of_price_in_spot(c: Contract, kind: OptionType) -> None:
    """P4. `delta` is close to the central difference of `price` in `spot`, step
    `1e-5 x spot`."""
    slope = central_difference(
        lambda s: dataclasses.replace(c, spot=s).price(kind).price, c.spot, 1e-5 * c.spot
    )
    assert close_to(c.price(kind).delta, slope)


@given(c=contracts(), kind=st.sampled_from(KINDS))
@with_kind_examples
def test_p5_gamma_is_the_slope_of_delta_in_spot(c: Contract, kind: OptionType) -> None:
    """P5. `gamma` is close to the central difference of `delta` in `spot`, step
    `1e-5 x spot`."""
    slope = central_difference(
        lambda s: dataclasses.replace(c, spot=s).price(kind).delta, c.spot, 1e-5 * c.spot
    )
    gamma = c.price(kind).gamma
    assert close_to(scaled("gamma", gamma, c.spot), scaled("gamma", slope, c.spot))


@given(c=contracts(), kind=st.sampled_from(KINDS))
@with_kind_examples
def test_p6_vega_is_the_slope_of_price_in_volatility(c: Contract, kind: OptionType) -> None:
    """P6. `vega` is close to 0.01 times the central difference of `price` in `iv`,
    step 1e-5."""
    slope = central_difference(lambda v: dataclasses.replace(c, iv=v).price(kind).price, c.iv, 1e-5)
    vega = c.price(kind).vega
    assert close_to(scaled("vega", vega, c.spot), scaled("vega", 0.01 * slope, c.spot))


@given(c=contracts(), kind=st.sampled_from(KINDS))
@with_kind_examples
def test_p7_theta_is_one_calendar_day_of_price_decay(c: Contract, kind: OptionType) -> None:
    """P7. `theta` is close to minus the central difference of `price` in `t_years`, step 1e-6,
    divided by 365. That is the change in value over one calendar day as expiry comes nearer."""
    slope = central_difference(
        lambda t: dataclasses.replace(c, t_years=t).price(kind).price, c.t_years, 1e-6
    )
    theta = c.price(kind).theta
    assert close_to(scaled("theta", theta, c.spot), scaled("theta", -slope / 365, c.spot))


# --- Signs and pairs -----------------------------------------------------------------------


@given(c=contracts())
@with_examples
def test_p8_delta_ranges_and_shared_gamma_and_vega(c: Contract) -> None:
    """P8. `0 <= call.delta <= 1`, `-1 <= put.delta <= 0`, and `call.delta - put.delta` equals 1
    to within 1e-9. `gamma` and `vega` are at least 0 and are the same for a call and a put to
    within 1e-9 (relative to the call's)."""
    call, put = c.price("call"), c.price("put")
    assert 0.0 <= call.delta <= 1.0
    assert -1.0 <= put.delta <= 0.0
    assert abs((call.delta - put.delta) - 1.0) <= 1e-9
    for field in ("gamma", "vega"):
        mine, theirs = getattr(call, field), getattr(put, field)
        assert mine >= 0.0, field
        assert theirs >= 0.0, field
        assert abs(theirs - mine) <= 1e-9 * abs(mine), field


@given(c=contracts())
@with_examples
def test_p9_call_theta_and_the_put_call_theta_gap(c: Contract) -> None:
    """P9. `call.theta <= 0`, and `put.theta - call.theta` equals `rate x disc / 365` to within
    `1e-9 x spot`. A put's theta may be positive."""
    call, put = c.price("call"), c.price("put")
    assert call.theta <= 0.0
    assert abs((put.theta - call.theta) - c.rate * c.disc / 365) <= 1e-9 * c.spot


# --- Edges ---------------------------------------------------------------------------------

TRIGGERS = ("spot", "strike", "t_years", "iv")
NON_POSITIVE = st.floats(min_value=-1e4, max_value=0.0)
ANY_INPUT = st.floats(min_value=-1e4, max_value=1e4) | st.just(math.nan)


@st.composite
def degenerate_contracts(draw: st.DrawFn) -> Contract:
    """Inputs where P10 applies: at least one of spot, strike, t_years, iv is <= 0. The rest are
    anything finite or NaN, since P10 holds whatever they are."""
    forced = draw(st.sets(st.sampled_from(TRIGGERS), min_size=1))
    values = {
        name: draw(NON_POSITIVE if name in forced else ANY_INPUT)
        for name in ("spot", "strike", "t_years", "rate", "iv")
    }
    return Contract(**values)


def intrinsic(c: Contract, kind: OptionType) -> float:
    return max(c.spot - c.strike, 0.0) if kind == "call" else max(c.strike - c.spot, 0.0)


def assert_intrinsic_with_flat_greeks(g: Greeks, c: Contract, kind: OptionType) -> None:
    if math.isnan(c.spot) or math.isnan(c.strike):
        assert math.isnan(g.price)
    else:
        assert g.price == intrinsic(c, kind)
    assert (g.delta, g.gamma, g.theta, g.vega) == (0.0, 0.0, 0.0, 0.0)


@given(c=degenerate_contracts(), kind=st.sampled_from(KINDS))
@example(c=Contract(spot=0.0, strike=100.0, t_years=1.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=0.0, strike=100.0, t_years=1.0, rate=0.05, iv=0.20), kind="put")
@example(c=Contract(spot=100.0, strike=0.0, t_years=1.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=100.0, strike=0.0, t_years=1.0, rate=0.05, iv=0.20), kind="put")
@example(c=Contract(spot=100.0, strike=90.0, t_years=0.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=100.0, strike=90.0, t_years=-0.5, rate=0.05, iv=0.20), kind="put")
@example(c=Contract(spot=80.0, strike=100.0, t_years=1.0, rate=0.05, iv=0.0), kind="put")
@example(c=Contract(spot=120.0, strike=100.0, t_years=1.0, rate=0.05, iv=-0.2), kind="call")
@example(c=Contract(spot=-5.0, strike=100.0, t_years=1.0, rate=0.05, iv=0.20), kind="put")
@example(c=Contract(spot=100.0, strike=-5.0, t_years=1.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=math.nan, strike=100.0, t_years=0.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=100.0, strike=math.nan, t_years=1.0, rate=0.05, iv=0.0), kind="put")
@example(c=Contract(spot=0.0, strike=math.nan, t_years=1.0, rate=0.05, iv=0.20), kind="call")
@example(c=Contract(spot=100.0, strike=90.0, t_years=0.0, rate=math.nan, iv=math.nan), kind="put")
def test_p10_degenerate_inputs_give_intrinsic_value_and_flat_greeks(
    c: Contract, kind: OptionType
) -> None:
    """P10. When `t_years <= 0`, `iv <= 0`, `spot <= 0` or `strike <= 0`, the pricer raises
    nothing and returns the intrinsic value as `price` (`max(spot - strike, 0)` for a call,
    `max(strike - spot, 0)` for a put) with `delta`, `gamma`, `theta` and `vega` all exactly 0.0.
    This includes `strike == 0` and `spot == 0`, where the formula would divide by zero. If `spot`
    or `strike` is NaN when P10 applies, `price` is NaN and the four Greeks are still exactly
    0.0."""
    assert_intrinsic_with_flat_greeks(c.price(kind), c, kind)


@given(c=contracts(), kind=st.sampled_from(KINDS))
@with_kind_examples
def test_p11_expiry_day_gets_the_degenerate_answer(c: Contract, kind: OptionType) -> None:
    """P11. On expiry day (`t_years = years_to_expiry(0)`) every contract gets P10's answer."""
    expiring = dataclasses.replace(c, t_years=years_to_expiry(0))
    assert_intrinsic_with_flat_greeks(expiring.price(kind), expiring, kind)


@given(
    c=contracts(),
    kind=st.sampled_from(KINDS),
    missing=st.sets(st.sampled_from(("spot", "strike", "t_years", "rate", "iv")), min_size=1),
)
@example(c=HALF_YEAR, kind="call", missing={"spot"})
@example(c=HALF_YEAR, kind="put", missing={"strike"})
@example(c=HALF_YEAR, kind="call", missing={"t_years"})
@example(c=HALF_YEAR, kind="put", missing={"rate"})
@example(c=HALF_YEAR, kind="call", missing={"iv"})
@example(c=RATE_HEAVY, kind="put", missing={"spot", "strike", "t_years", "rate", "iv"})
def test_p12_a_missing_input_makes_every_field_nan(
    c: Contract, kind: OptionType, missing: set[str]
) -> None:
    """P12. When any input is NaN and P10 does not apply, every field of the result is NaN. The
    pricer raises nothing and never returns a number made up for a missing input."""
    holed = dataclasses.replace(c, **dict.fromkeys(missing, math.nan))
    g = holed.price(kind)
    for field in FIELDS:
        assert math.isnan(getattr(g, field)), field


@given(days=st.integers(min_value=-100_000, max_value=100_000))
@example(days=365)
@example(days=0)
@example(days=-1)
@example(days=1)
@example(days=182)
def test_p13_years_to_expiry_counts_calendar_days(days: int) -> None:
    """P13. `years_to_expiry(days)` is `days / 365` for `days >= 0` and 0.0 for `days < 0`.
    `years_to_expiry(365) == 1.0` exactly."""
    assert years_to_expiry(days) == (days / 365 if days >= 0 else 0.0)
    assert years_to_expiry(365) == 1.0


# --- Examples ------------------------------------------------------------------------------


def test_e1_the_textbook_at_the_money_case() -> None:
    """E1. `spot = strike = 100`, one year, `rate` 0.05, `iv` 0.20: the call is 10.4506 and the
    put 5.5735. Each matches to within 5e-5."""
    assert abs(black_scholes(100.0, 100.0, 1.0, 0.05, 0.20, "call").price - 10.4506) <= 5e-5
    assert abs(black_scholes(100.0, 100.0, 1.0, 0.05, 0.20, "put").price - 5.5735) <= 5e-5


def test_e2_hulls_half_year_case() -> None:
    """E2. `spot` 42, `strike` 40, half a year, `rate` 0.10, `iv` 0.20: the call is 4.76 and the
    put 0.81, as Hull's Options, Futures, and Other Derivatives gives them. Each matches to
    within 5e-3."""
    assert abs(black_scholes(42.0, 40.0, 0.5, 0.10, 0.20, "call").price - 4.76) <= 5e-3
    assert abs(black_scholes(42.0, 40.0, 0.5, 0.10, 0.20, "put").price - 0.81) <= 5e-3


def test_e3_named_degenerate_contracts() -> None:
    """E3. `black_scholes(120, 100, 0, 0.05, 0.20, "call")` is price 20 with every Greek 0
    (expired). `black_scholes(80, 100, 1, 0.05, 0, "put")` is price 20 with every Greek 0 (no
    volatility). `black_scholes(100, 0, 1, 0.05, 0.20, "call")` is price 100 with every Greek 0."""
    flat = (0.0, 0.0, 0.0, 0.0)
    expired = black_scholes(120, 100, 0, 0.05, 0.20, "call")
    assert expired.price == 20
    assert (expired.delta, expired.gamma, expired.theta, expired.vega) == flat
    still = black_scholes(80, 100, 1, 0.05, 0, "put")
    assert still.price == 20
    assert (still.delta, still.gamma, still.theta, still.vega) == flat
    free = black_scholes(100, 0, 1, 0.05, 0.20, "call")
    assert free.price == 100
    assert (free.delta, free.gamma, free.theta, free.vega) == flat


def test_e4_years_to_expiry_values() -> None:
    """E4. `years_to_expiry` gives 1.0 for 365, 0.0 for 0 and for -5, and 182/365 for 182."""
    assert years_to_expiry(365) == 1.0
    assert years_to_expiry(0) == 0.0
    assert years_to_expiry(-5) == 0.0
    assert years_to_expiry(182) == 182 / 365
