# Spec: a stock left unscored because of a missing day is listed, not a failure

**In short:** once returns are measured on the trading calendar
([#250](https://github.com/enkay-pixel/quantpulse/pull/250)), a stock that missed a day can't be
scored 1, 5, 21 and 63 sessions later. The nightly check that counts unscored stocks would fail on
those nights, with nothing to repair. After this change it lists such stocks apart and doesn't count
them. It still fails when more than one other stock was left out, and now also whenever fewer than
80% of a market's priced stocks were scored, whatever the reason.

Source: the third fix in [partial cross-sections](../findings/partial-cross-sections.md): "Any
market short by more than one name would be reported". The owner chose that on 2026-10-24 and
agreed to this exception on 2026-12-31.

Every night scored since 2026-07-18 was replayed on 2026-12-23 with #250's features:

| Rule | Nights that fail |
|---|---|
| Today's | 20: New York 15, London 4, Johannesburg 1 |
| This spec's | 4: New York 2026-10-12 and 2026-10-23, Johannesburg 2026-10-12, London 2026-11-04 |

On those four nights, bars arrived after the scoring, which is what the check is for. Both parts of
the rule are needed: the 80% alone misses three of the four, and the count alone would pass a night
on which a gap left most of a market unscored. 80% is the share below which catch-up already calls
a session thin. Gaps alone have never taken a market below it: the lowest are 34 of 41 in London
and 43 of 50 in New York.

The cost: a night passes with up to 20% of a market unscored, when gaps explain it.
`quantpulse status` still names those stocks.

Undo: revert the change and redeploy. It stores nothing.

## Terms

All of these are for one market, and are read as stored when the check runs. Apart from the checked
session, they count **active listings** only.

- **Checked session**: the newest session any of the market's listings has a prediction for, active
  or not, as `catchup.newest_scored_session` returns today.
- **Priced**: has a bar on the checked session.
- **Unscored**: priced, with no prediction for the checked session.
- **Sessions**: the dates, in order, that are in `trading_days` for the exchange and on which at
  least one of the market's active listings has a bar. This is #250's definition. The checked
  session is `s[k]`. If it is not one of these dates, no gap explains anything.
- **Explained by a gap**: an unscored listing that, for `n` equal to 1, 5, 21 or 63, has no bar on
  `s[k − n]`, where `s[k − n]` is after the listing's first bar. Those are the days the features
  `ret_1`, `ret_5`, `ret_21` and `mom_63` start from.

## Properties

- **P1.** `predictions_cover_priced_listings` fails when, for some market, either of these holds,
  and passes otherwise:
  - more than one unscored listing is not explained by a gap (the allowance of one is today's);
  - fewer than 80% (`catchup.MIN_COVERAGE`) of the priced listings were scored, whatever the reason.
    Exactly 80% passes.
- **P2.** `<exchange>/unscored_listings` stays a number. It counts the unscored listings that no gap
  explains.
- **P3.** `<exchange>/unscored_after_gap` is new. It holds the tickers of the unscored listings a
  gap explains, sorted, and is an empty list when there are none.
- **P4.** P2's count and the length of P3's list add up to the number of unscored listings. A scored
  listing is in neither, whatever days it lacks.
- **P5.** `short` has one entry for each market that fails and none for a market that passes. An
  entry starts `<exchange> <date>: <u> listing(s) with a bar not scored`, where `u` is all the
  unscored listings, explained or not. After that it contains `<s> of <p> scored`, where `p` is the
  number of priced listings and `s` is `p − u`, and `<g> after a gap`, where `g` is the length of
  P3's list. It names the listings no gap explains, sorted by ticker: all of them up to eight, and
  only the first eight when there are more. It names no listing a gap explains. When no market
  fails, `short` is absent, as today.
- **P6.** A market with no predictions, or with no active listing, is skipped, as today: it has no
  entry under any of these names. A market that has both, but no priced listing on its checked
  session, passes with 0 and an empty list.
- **P7.** Markets don't affect each other. Adding bars, gaps or predictions in one changes no value
  of another.
- **P8.** `catchup.unscored_listings` returns what it returns today, explained or not. So
  `quantpulse status` and the late-bars re-score don't change.

## Interface

No signature, table or migration changes. The check stays non-blocking. The tests call
`quantpulse.orchestration.assets.predictions_cover_priced_listings()` on stored prices and
predictions, as `tests/integration/test_asset_checks.py` does.

## Examples

New York, 50 active listings, all priced on the checked session and, unless stated, on every session
before it.

| | Unscored listings | Scored | Result | `unscored_listings` | `unscored_after_gap` |
|---|---|---|---|---|---|
| **E1** | 7 that lack a bar 5 sessions earlier | 43 of 50 | passes | 0 | those 7 |
| **E2** | those 7 and 1 with no gap | 42 of 50 | passes | 1 | those 7 |
| **E3** | those 7 and 2 with no gap | 41 of 50 | fails | 2 | those 7 |
| **E4** | 10 that lack a bar 21 sessions earlier | 40 of 50 | passes | 0 | those 10 |
| **E5** | 11 that lack a bar 21 sessions earlier | 39 of 50 | fails | 0 | those 11 |
| **E6** | 17 with no gap | 33 of 50 | fails | 17 | none |
| **E7** | 2 that lack a bar 4 sessions earlier only | 48 of 50 | fails | 2 | none |
| **E8** | 2 whose first bar is 3 sessions earlier | 48 of 50 | fails | 2 | none |

- E5's entry in `short` starts `XNYS <date>: 11 listing(s) with a bar not scored`, contains
  `39 of 50 scored` and `11 after a gap`, and names nobody. E3's starts with 9, contains
  `41 of 50 scored` and `7 after a gap`, and names the other 2. E6's names the first 8 of its 17.
- **E9. A day nobody traded.** A weekday on the calendar on which no active listing has a bar, such
  as a closure the library doesn't know, is not a session. It explains nothing, and the days before
  it are counted as if it were not there. The same goes for a day off the calendar that has bars.
- **E10. A missing bar that arrives.** In E1 the seven bars are stored later, and the check runs
  again before the stocks are scored. They are no longer explained, so the count is 7 and the check
  fails.

## Tests that change

None. The three existing tests of this check pass unchanged: one scores 4 of 5, which is exactly
80%, and another expects an entry that starts `XNYS 2026-10-23: 3 listing(s) with a bar not
scored`.

## Docs and text that change with the code

- `docs/architecture.md`, on this check: the two parts of the rule, and that stocks a gap explains
  are listed apart.
- `docs/runbook.md`, on `late_bars_rescore_sensor`: it says the check and `quantpulse status`
  report a session scored without more than one listing that had a bar. The check no longer counts
  those a gap explains. `quantpulse status` still names them all.
- `docs/findings/partial-cross-sections.md`: a dated note at the third fix, with a link here.
- `docs/specs/trading-calendar.md`, "Out of scope": its point on this check says it stays as it is.
  It gets a link here instead.
- `docs/README.md`: this spec in the list of specs.
- The check's docstring, and the comment above `MAX_UNSCORED_LISTINGS`.

## When this merges

Directly after #250, so that both go out in one deploy. Before #250 a gap stops nobody from being
scored, so this rule would excuse stocks that were left out for another reason.

## Out of scope

- **Scoring a stock that lacks a feature.** It stays unscored, as #250 says.
- **A stock with so many missing days that an average can't be formed**, fewer than two thirds of
  its window. Unless it also lacks a bar 1, 5, 21 or 63 sessions earlier, no gap explains it, so it
  counts. It takes at least four missing days within 21 sessions.
- **`predictions_are_current`**, which counts dates, not names.
- **Filling missing prices.**

## Open questions

None.
