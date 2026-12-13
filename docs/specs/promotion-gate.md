# Spec: promotion gate

**In short:** the weekly retrain's candidate replaces a market's champion only when it ranks
better than both the champion and a fit-free momentum rule by that market's IC margin, on
a book of that market's width, without failing a hard floor. A metric that could not be
measured never lets a model through.

Source: the gate as documented in the project `CLAUDE.md` (model section), the
"NaN never promotes" line of [ml-test-score.md](../ml-test-score.md), the per-market margins
in [findings/promotion-margin.md](../findings/promotion-margin.md), the market widths in
[ADR 0005](../adr/0005-exchange-as-a-first-class-dimension.md) ("20% of 50 US names, 35% of
29 JSE"), and four rule decisions by the user, 2026-12-13:

1. When the champion's re-scored IC cannot be measured (NaN), the candidate is judged as a
   **first champion**: the Sharpe floor applies.
2. A drawdown of exactly −35% **passes**; the docs change to "DD ≥ −35%".
3. A NaN in **any** of the candidate's three gate metrics (Sharpe, IC, drawdown) blocks it.
4. A first champion with Sharpe exactly 0.0 **clears** the floor.

## Terms

- **Candidate**, **champion**, **baseline**: metric dicts with keys `holdout_sharpe`,
  `holdout_ic`, `holdout_max_drawdown`. A missing key counts as NaN. The champion is `None`
  when the market has none; the baseline is `None` only in unit tests of the other rules.
- **Margin** `m`: `policy.min_ic_improvement`. Defaults: `min_ic_improvement` 0.006,
  `max_drawdown_floor` −0.35, `min_ic` 0.0, `max_sharpe_regression` 0.50,
  `min_first_sharpe` 0.0.
- **Passes the floors**: the candidate's Sharpe, IC and drawdown are all non-NaN,
  `IC ≥ min_ic`, and `drawdown ≥ max_drawdown_floor`.
- **Clears the baseline**: no baseline is given, or the baseline's IC is non-NaN and
  `candidate IC ≥ baseline IC + m`.
- **Judged as first**: the champion is `None`, or the champion's IC is NaN.

Every comparison below is inclusive where it says ≥ and strict where it says <; every
property holds for any finite policy values, not only the defaults.

## Properties

- **P1.** If any of the candidate's Sharpe, IC or drawdown is NaN (or missing), it is not
  promoted, whatever the champion and baseline hold.
- **P2.** A candidate with `IC < min_ic` is not promoted. `IC == min_ic` is not by itself a
  reason to reject.
- **P3.** A candidate with `drawdown < max_drawdown_floor` is not promoted.
  `drawdown == max_drawdown_floor` is not by itself a reason to reject.
- **P4.** When a baseline is given and its IC is NaN, the candidate is not promoted.
- **P5.** When a baseline is given, a candidate with `IC < baseline IC + m` is not promoted;
  `IC == baseline IC + m` is not by itself a reason to reject. This holds for first
  champions too.
- **P6.** When judged as first, the candidate is promoted **if and only if** it passes the
  floors, clears the baseline, and `Sharpe ≥ min_first_sharpe` (so Sharpe exactly 0.0
  promotes under the defaults). The champion's Sharpe plays no part.
- **P7.** When the champion's IC is non-NaN, a candidate with `IC < champion IC + m` is not
  promoted; `IC == champion IC + m` is not by itself a reason to reject.
- **P8.** When the champion's IC is non-NaN, the candidate is promoted **if and only if** it
  passes the floors, clears the baseline, `IC ≥ champion IC + m`, and either the champion's
  Sharpe is NaN or `candidate Sharpe ≥ champion Sharpe − max_sharpe_regression`.
  `min_first_sharpe` plays no part (a candidate with negative Sharpe can replace a champion).
- **P9.** Monotone: with everything else fixed, raising the candidate's IC, Sharpe or
  drawdown (toward zero) never turns a promotion into a rejection; neither does lowering the
  champion's IC, the champion's Sharpe or the baseline's IC. Making the policy stricter (a
  larger margin, `min_ic`, `min_first_sharpe` or `max_drawdown_floor`, a smaller
  `max_sharpe_regression`) never turns a rejection into a promotion.
- **P10.** The result is a `PromotionDecision` whose `promote` is a `bool` and whose `reason`
  is a non-empty string. The function is pure: the same inputs give the same decision, and
  the input dicts are not modified.
- **P11.** On the production path, for every market in `EXCHANGES`, the policy passed to
  `decide_promotion` has `min_ic_improvement` equal to that market's
  `Exchange.ic_promotion_margin`, never the 0.006 fallback (unless a market's own margin is
  0.006).
- **P12.** On the production path, for every market in `EXCHANGES`, the candidate, the
  re-scored champion and the baseline are all scored at that market's
  `Exchange.quantile_width`, on the same holdout.
- **P13.** On the production path, `decide_promotion` always receives a baseline (never
  `None`), first champions included.

## Interface

Pure rules (P1–P10):

```python
from quantpulse.ml.promotion import PromotionPolicy, PromotionDecision, decide_promotion

decide_promotion(
    candidate: dict[str, float],
    champion: dict[str, float] | None,
    policy: PromotionPolicy | None = None,  # None means the defaults above
    *,
    baseline: dict[str, float] | None = None,
) -> PromotionDecision  # .promote: bool, .reason: str
```

Production path (P11–P13): `quantpulse.ml.pipeline.train_evaluate_promote(engine, session,
cfg=None, tracking_uri=None, exchange=...)`. What it passes is observed at three points,
replaced with recording wrappers in the test: `quantpulse.ml.pipeline.decide_promotion`
(candidate, champion, policy, baseline), `quantpulse.ml.pipeline.score_holdout(holdout,
width)` (candidate and re-scored champion), and
`quantpulse.ml.pipeline.standing_competitor_metrics(holdout, width)` (baseline). The
market list and each market's margin and width come from
`quantpulse.data.calendar.EXCHANGES`, read in the test, not copied into it.

## Examples

| # | Candidate (Sharpe, IC, DD) | Champion (Sharpe, IC) | Baseline IC | Margin | Promote | Why |
|---|---|---|---|---|---|---|
| E1 | −0.8, 0.05, −0.10 | 1.0, NaN | 0.00 | 0.006 | no | judged as first; Sharpe below 0.0 (decision 1; the case a test review found on 2026-12-13) |
| E2 | 0.3, 0.05, −0.10 | 1.0, NaN | 0.00 | 0.006 | yes | judged as first; floors, baseline and Sharpe floor all pass |
| E3 | 0.5, 0.05, −0.35 | none | 0.00 | 0.006 | yes | drawdown exactly at the floor passes (decision 2) |
| E4 | 0.5, 0.05, NaN | none | 0.00 | 0.006 | no | NaN drawdown (decision 3) |
| E5 | 0.0, 0.05, −0.10 | none | 0.00 | 0.006 | yes | Sharpe exactly at the first-champion floor (decision 4) |
| E6 | 0.5, 0.05, −0.10 | 1.2, 0.03 | 0.00 | 0.026 | no | XJSE's margin: 0.05 < 0.03 + 0.026; would pass at the 0.006 fallback |
| E7 | 0.5, 0.06, −0.10 | 1.2, 0.03 | 0.00 | 0.026 | no | IC clears 0.056, then the veto: Sharpe falls 0.70 below 1.2, more than 0.50 |
| E8 | 0.75, 0.06, −0.10 | 1.2, 0.03 | 0.00 | 0.026 | yes | Sharpe drop 0.45 is within the 0.50 veto |
| E9 | −0.3, 0.06, −0.10 | 0.1, 0.03 | 0.00 | 0.026 | yes | against a champion the first-champion floor does not apply (drop 0.40) |

In tests, exact boundary values are built as `champion_ic + margin` and
`baseline_ic + margin` in floating point, so equality is exact.

## Docs that change with the code

`CLAUDE.md` model section: "DD > −35%" becomes "DD ≥ −35%"; add that a NaN in any gate metric
blocks a candidate and that a champion with no measurable IC is judged as a first champion.
The `decide_promotion` docstring says the same.

## Out of scope

- The wording of `reason`: the spec's tests check only that it is non-empty (P10). Which rule
  fired is shown by inputs built so that only one rule can decide. One constraint stands:
  existing tests in `tests/unit/test_promotion.py` assert words in the reasons of the rules
  they cover (for example "no champion", "fit-free rule", "materially worse book", "below the
  floor", "NaN"), so a rule that already exists keeps those words in its reason. Reasons for
  new rejections (a NaN drawdown, a NaN-IC champion judged as first) are free.
- The margin and width values themselves (they are measured, see the findings page), and
  how they are measured.
- Demotion (`audit_champion`, `demote_champion`) and the champion/registry agreement check.
- Re-deciding past promotions: these rules apply from the next retrain on; no champion
  changes because of this spec, and nothing a past retrain trained on changes.
- Infinite metric values: the spec does not define them, and tests do not generate them
  (Hypothesis strategies use finite floats).
- Rewriting the existing tests in `tests/unit/test_promotion.py` and the integration tests;
  the spec's tests are new files. **One exception, caused by decision 1 (P6):**
  `test_the_floor_applies_only_to_the_first_champion` uses a champion with no IC, which P6 now
  judges as first, so its Sharpe −0.10 candidate would be rejected. The tester changes that
  test before any code is written, in its own commit on this branch: the champion gets
  `holdout_ic` 0.0, so the test checks what its docstring says (a measurable incumbent means
  the margin rule governs, P8). It passes under both the current code and this spec.

## Open questions

None.
