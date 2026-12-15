# Spec: options pricing checks

**In short:** the rules every correct Black-Scholes calculator obeys, written down so the tests of
`options/pricing.py` check them on many generated inputs instead of one textbook case. Today's code
already obeys them as far as is known. What this adds is tests that catch the mistakes the current
ones let through.

Source: [development-history.md](../development-history.md), "Properties and mutants (2026-12-13)":
"Its first run, on `options/pricing.py` (the module's docstring calls it "the tested core"), took
4.5 minutes and left **41 of 170 mutants alive**. Among them: theta's interest-rate term with its
sign flipped, and theta scaled by ×365 instead of ÷365 (the only theta test checks it is negative,
which both edits keep), volatility divided by √t instead of multiplied (every test prices at one
year to expiry, where √t = 1), and the degenerate-input guard loosened at a zero strike." Approved
by the user, 2026-12-15, although it is not on the roadmap.

## Terms

- **The pricer**: `black_scholes(spot, strike, t_years, rate, iv, kind)`, which returns a `Greeks`
  of `price`, `delta`, `gamma`, `theta` (per calendar day) and `vega` (per volatility point, 0.01).
- **The domain**: inputs with `spot` in [1, 5000], `strike / spot` in [0.5, 2], `t_years` in
  [1/365, 3], `rate` in [0, 0.10] and `iv` in [0.05, 2.0]. That is a day to three years, a 0 to 10%
  rate and 5% to 200% volatility. Properties P1–P9 hold for every input in the domain, for calls
  and puts.
- **`disc`**: `strike × exp(−rate × t_years)`, the strike's value today.
- **Close to**: `|a − b| ≤ 1e-3 × |b| + 1e-7`, after dividing `price`, `theta` and `vega` by `spot`
  and multiplying `gamma` by `spot`, so that the tolerance does not depend on the price level.
  `delta` is compared as it is.
- **Central difference** of a function `f` in one input `x` with step `h`:
  `(f(x + h) − f(x − h)) / (2h)`, all other inputs fixed.

## Properties

Price:

- **P1.** Put-call parity: `call.price − put.price` equals `spot − disc` to within `1e-9 × spot`.
- **P2.** Bounds: `max(spot − disc, 0) ≤ call.price ≤ spot` and
  `max(disc − spot, 0) ≤ put.price ≤ disc`, each to within `1e-9 × spot`.
- **P3.** Scale: multiplying `spot` and `strike` by any `λ` in {0.01, 7.3, 100} multiplies `price`,
  `theta` and `vega` by `λ`, divides `gamma` by `λ` and leaves `delta` unchanged. Checked after the
  scaling in "close to" (each run divided or multiplied by its own `spot`): the two runs' values
  `a` and `b` satisfy `|a − b| ≤ 1e-9 × |b| + 1e-12`. The floor is for the domain's corners, where
  a Greek is so small it loses precision (a gamma near 1e-319). A price in cents and the same price
  in rands give the same answer, scaled.

Greeks match the price they come from:

- **P4.** `delta` is close to the central difference of `price` in `spot`, step `1e-5 × spot`.
- **P5.** `gamma` is close to the central difference of `delta` in `spot`, step `1e-5 × spot`.
- **P6.** `vega` is close to 0.01 times the central difference of `price` in `iv`, step 1e-5.
- **P7.** `theta` is close to minus the central difference of `price` in `t_years`, step 1e-6,
  divided by 365. That is the change in value over one calendar day as expiry comes nearer.

Signs and pairs:

- **P8.** `0 ≤ call.delta ≤ 1`, `−1 ≤ put.delta ≤ 0`, and `call.delta − put.delta` equals 1 to
  within 1e-9. `gamma` and `vega` are at least 0 and are the same for a call and a put to within
  1e-9 (relative to the call's).
- **P9.** `call.theta ≤ 0`, and `put.theta − call.theta` equals `rate × disc / 365` to within
  `1e-9 × spot`. A put's theta may be positive.

Edges:

- **P10.** When `t_years ≤ 0`, `iv ≤ 0`, `spot ≤ 0` or `strike ≤ 0`, the pricer raises nothing
  and returns the intrinsic value as `price` (`max(spot − strike, 0)` for a call,
  `max(strike − spot, 0)` for a put) with `delta`, `gamma`, `theta` and `vega` all exactly 0.0.
  This includes `strike == 0` and `spot == 0`, where the formula would divide by zero. If `spot`
  or `strike` is NaN when P10 applies, `price` is NaN and the four Greeks are still exactly 0.0.
- **P11.** On expiry day (`t_years = years_to_expiry(0)`) every contract gets P10's answer.
- **P12.** When any input is NaN and P10 does not apply, every field of the result is NaN. The
  pricer raises nothing and never returns a number made up for a missing input.
- **P13.** `years_to_expiry(days)` is `days / 365` for `days ≥ 0` and 0.0 for `days < 0`.
  `years_to_expiry(365) == 1.0` exactly.

## Interface

Unchanged. The tests use what `quantpulse.options.pricing` exports today:

```python
OptionType = Literal["call", "put"]
DAYS_PER_YEAR = 365.0


@dataclass(frozen=True)
class Greeks:
    price: float
    delta: float
    gamma: float
    theta: float  # per calendar day
    vega: float  # per 1 vol point (0.01)


def black_scholes(
    spot: float, strike: float, t_years: float, rate: float, iv: float, kind: OptionType
) -> Greeks: ...


def years_to_expiry(days: int) -> float: ...
```

## Examples

Published values, independent of this code:

- **E1.** `spot = strike = 100`, one year, `rate` 0.05, `iv` 0.20: the call is 10.4506 and the put
  5.5735 (the standard textbook case, already in the tests as "about 10.45"). Each matches to
  within 5e-5.
- **E2.** `spot` 42, `strike` 40, half a year, `rate` 0.10, `iv` 0.20: the call is 4.76 and the put
  0.81, as Hull's *Options, Futures, and Other Derivatives* gives them. Each matches to within
  5e-3. It prices at half a year, so a mistake that only shows when √t ≠ 1 fails here.

Edges:

- **E3.** `black_scholes(120, 100, 0, 0.05, 0.20, "call")` is price 20 with every Greek 0
  (expired). `black_scholes(80, 100, 1, 0.05, 0, "put")` is price 20 with every Greek 0
  (no volatility, see Out of scope). `black_scholes(100, 0, 1, 0.05, 0.20, "call")` is price 100
  with every Greek 0.
- **E4.** `years_to_expiry` gives 1.0 for 365, 0.0 for 0 and for −5, and 182/365 for 182.

## Docs that change with the code

Two comments in `pricing.py` say something the code does not do:

- `DAYS_PER_YEAR`: "Trading-day count used to annualize" becomes a calendar-day count, which is
  what 365 is.
- `years_to_expiry`: "floored just above zero" becomes "floored at zero", which is what it returns
  (P13).

Nothing else changes, so no stored value, model or published figure moves.

## Done when

The spec's tests are in `tests/unit/test_spec_options_pricing*.py`, and
`make mutate MODULE=quantpulse.options.pricing` leaves no surviving mutant except ones that cannot
change any result. The PR lists each of those with a one-line reason. Every mutant named in the
Source paragraph is killed.

## Out of scope

- **No volatility returns undiscounted intrinsic value.** With `iv ≤ 0` and time left, the pricer
  returns `max(strike − spot, 0)` for a put, where the limit of the formula as volatility goes to
  zero is `max(disc − spot, 0)`. That is why P1, P2 and P9 hold on the domain only. Changing it
  would change the `theo_value` of any stored contract quoted at zero volatility, which is a
  separate decision; P10 pins today's behaviour until then.
- **Dividends and early exercise.** The pricer has no dividend yield and prices European options,
  while the snapshots are of American options on stocks that pay dividends. Whether that matters
  is a measurement, not a property.
- **Where the inputs come from:** the vendor's implied volatility, the risk-free rate setting, the
  ingest, the options book and the dbt marts.
- **Inputs outside the domain** other than P10–P13, such as a strike a hundred times the spot or
  a volatility of 1000%.
- **The existing tests** in `tests/unit/test_options_pricing.py` stay as they are.

## Open questions

None.
