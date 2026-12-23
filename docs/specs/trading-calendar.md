# Spec: features and labels on the trading calendar

**In short:** a "21-day" return covers exactly 21 trading days of the stock's market. Today it covers
21 stored rows, so a stock with a missing day is measured over a longer stretch than its neighbours.
A missing price is never filled in: a row whose exact start or end day is missing is left out, and
averages use the days that exist.

Source: [the roadmap](../roadmap.md), "Next" item 6, "build features and labels on the session
calendar instead of by row. A missing ticker-day currently stretches that ticker's returns and labels
across the gap", and [ADR 0006](../adr/0006-price-data-is-filled-not-rewritten.md),
"Building them on the session calendar instead changes past training data and is deferred until the
shadow window closes". Four decisions, all 2026-12-23, and a fifth that waits for the owner:

1. **A missing day is a gap.** It is not filled with a price, and nothing is measured across it as if
   it were one day. Decided by the user.
2. **A trading day is a calendar day with at least one bar.** The exchange calendar alone would leave
   a whole market without features 1, 5, 21 and 63 days after a closure the calendar library does not
   know, and the JSE has had five. The stored dates alone would keep two days on which the market was
   closed and the vendor repeated the day before (see "What is stored today").
3. **A row that lacks any feature is left out**, as today. Averages and spreads need two thirds of
   their window, so that a long suspension cannot give a spread measured from a handful of days.
4. **The feature version becomes `v2`.** The nightly refresh adds and updates rows but never deletes
   one, so under `v1` the rows this spec leaves out would still be scored and read by drift.
5. **A stock left unscored because of a gap is listed, not reported as a fault, while at least 80%
   of the market is scored** (P19). Of the 53 missing days, 29 are since 2026-07-18, and seven New
   York stocks missed 2026-08-04 together. Under decision 3 the check that allows one unscored stock
   would have failed on 14 of New York's 110 sessions since then and 3 of London's 111. Scoring can't
   repair those, unless the missing bar still arrives, and a check that is often red hides the night
   it matters. The 80% keeps a night on which much of the market is lost red, whatever the reason. It
   is the share below which catch-up already calls a session thin, and no stored session's gaps go
   below it: the lowest are 34 of 41 in London and 43 of 50 in New York. **Not decided yet:** see
   "Open questions".

## What is stored today

Measured read-only on 2026-12-23, on 613,413 bars from 2018-01-02:

- **53 missing days** inside a stock's own history, in 52 gaps: XLON 28, XNYS 17, XJSE 5, XETR 1,
  XSWX 1, XAMS 1, XPAR 0. The longest is two days.
- **Two dates on which the market was closed**, XETR 2018-05-21 and XPAR 2019-12-25. Each has a bar
  for all 41 of its stocks, with volume 0 and the close of the day before.

Under this spec, against today:

| Market | Feature rows today | Left out | Changed | Labels today | Left out | Changed | Largest label change |
|---|---|---|---|---|---|---|---|
| XNYS | 109,633 | 60 | 2,572 | 111,733 | 17 | 304 | 0.069 |
| XJSE | 61,115 | 20 | 961 | 62,333 | 5 | 79 | 0.092 |
| XLON | 90,418 | 104 | 6,205 | 92,140 | 28 | 537 | 0.081 |
| XETR | 90,937 | 45 | 2,816 | 92,659 | 42 | 864 | 0.090 |
| XPAR | 91,676 | 41 | 2,541 | 93,398 | 41 | 848 | 0.067 |
| XSWX | 83,295 | 4 | 239 | 84,891 | 1 | 19 | 0.020 |
| XAMS | 69,266 | 4 | 205 | 70,568 | 1 | 20 | 0.016 |

No row is added. About half of the changed rows differ only in a rank, because another stock in
the market changed. The fewest daily returns left in a window is 17 of 21 and 58 of 63, so no row is
left out by the two-thirds minimum.

## Terms

- **Bars**: a frame with `ticker`, `date`, `close`, `volume` and, normally, `exchange`. It holds at
  most one bar per ticker and date, every close is above 0 and no value is missing, as in the
  `prices` table.
- **Sessions** of a market: the dates, in order, that are in `trading_days` for its exchange (which
  already leaves out `Exchange.closures`) **and** on which at least one of the market's tickers in
  the frame has a bar. In a frame without an `exchange` column, all tickers form one market and its
  sessions are all the dates in the frame.
- **Position**: `s[k]` is the market's `k`-th session. `close(k)` and `volume(k)` are the ticker's
  values on `s[k]`, and are missing where it has no bar.
- **Return over `n` sessions** at `k`: `close(k) / close(k − n) − 1`. It is missing when either close
  is missing or `k − n` is before the market's first session.
- **Window** of `w` sessions at `k`: positions `k − w + 1` to `k`. Its **values** are those that are
  not missing. Its **minimum** is two thirds of `w`: 14 for 21 and 42 for 63.
- **Mean** and **spread** of a window: the mean and the sample standard deviation (divisor: number of
  values minus 1) of its values. Both are missing when it has fewer values than its minimum, and when
  the window starts before the ticker could have a full one: before its first bar for closes and
  volumes, before the session after its first bar for `ret_1`. So a new listing waits for a full
  window, as it does today, and a day missing soon after its first bar does not lengthen the wait.
- **Tolerance**: values match these definitions, and today's values where P11 compares them, within
  1e-9. For `volume_z_21` it is 1e-6 where the window's spread is at least 0.001. Below that, rounding
  is divided by a number near 0, so the value need only be finite, and within 0.001 of 0 when all the
  window's volumes are equal. In the stored bars, every window below 0.001 holds only zero volumes.
  All this is for closes that stay within 100 times of each other over 64 sessions. The widest
  stored is 14.5 times.

## Properties

Features:

- **P1.** `ret_1`, `ret_5`, `ret_21` and `mom_63` at `k` are the returns over 1, 5, 21 and 63
  sessions.
- **P2.** `vol_21` and `vol_63` at `k` are the spread of `ret_1` over windows of 21 and 63 sessions.
  One missing day removes two values of `ret_1`: its own and the next session's.
- **P3.** `ma_ratio_21` and `ma_ratio_63` at `k` are `close(k)` divided by the mean close of the
  window, minus 1.
- **P4.** `volume_z_21` at `k` is `(v(k) − mean) / (spread + 1e-9)`, where `v` is
  `log(1 + volume)` and the mean and spread are of `v` over 21 sessions. A volume of 0 is a value,
  not a missing one.
- **P5.** `ret_5_cs_rank`, `ret_21_cs_rank`, `mom_63_cs_rank` and `ma_ratio_21_cs_rank` are the
  percentile rank of the feature among the market's tickers that have it on that session: average
  rank over the count, so ties share a rank and the largest alone has 1.0. A ticker counts in the
  ranks of a feature it has, even if its own row is left out for lack of another one.
- **P6.** `compute_features` returns a row for a ticker on a session exactly when all 13 features
  exist there. So a ticker's first row is at the earliest 63 sessions after its first bar, and a
  single missing day at `k` leaves out its rows at `k`, `k + 1`, `k + 5`, `k + 21` and `k + 63` and
  no others, if the ticker has no other missing day.

Labels:

- **P7.** `make_forward_returns(bars, horizon)` gives a ticker on session `k` the value
  `close(k + horizon) / close(k) − 1`, and returns a row exactly when both closes exist. So on any
  one session every ticker's label ends on the same date. The market's last `horizon` sessions have
  no labels. A ticker that stops trading early has none on the last `horizon` sessions up to its last
  bar.

Sessions:

- **P8.** A bar on a date that is not a session of its market gives no feature row and no label, and
  changes neither for any other date: the results equal those of the same frame without that bar.
- **P9.** A calendar day on which no ticker of the market has a bar is not a session. Returns count
  over it as they do over a weekend, and no row is left out because of it.
- **P10.** In a frame of several markets, each market's rows equal those it gets in a frame of its
  own, whatever the other markets' calendars, closures or gaps. An unknown exchange code raises the
  `ValueError` that `get_exchange` raises.

No change where there is no gap, and no view of the future:

- **P11.** When every ticker has a bar on every session from its first bar to its last, and every
  date is a session, both functions return what they return today: the same rows, with the same values
  within the tolerance.
- **P12.** Features on session `k` depend on no bar after `s[k]`: cutting the frame after `s[k]`
  leaves every feature row up to `s[k]` as it was.
- **P13.** Removing one bar of one ticker, on a date where another ticker of its market has one,
  changes no label and none of the nine unranked features of any other ticker. Putting it back
  restores every row, so a bar that arrives late repairs the rows it had left out.

Shape:

- **P14.** Both functions return the columns they return today, sorted by ticker then date with a
  fresh index and no repeated ticker and date. No returned value is missing or infinite. The order
  of the input rows does not matter, and the input frame is not modified. An empty frame with the
  right columns gives an empty frame with the output columns.
- **P15.** `date` may hold `datetime.date` values or pandas `Timestamp`s at midnight. Both give the
  same rows, and each comes back as the type it went in.

Storage:

- **P16.** `FEATURE_VERSION` is `"v2"`. `FEATURE_COLUMNS` and `feature_columns_for` are unchanged.
- **P17.** `refresh_features` with `v2` stores the rows of P1–P6 for every market with active
  listings, and leaves every stored `v1` row as it was.
- **P18.** Every production reader of stored features reads only `FEATURE_VERSION` rows. Five do not
  filter today: the API's `latest_feature_date`, the feature date in `quantpulse status`, the two
  queries behind the `predictions_are_current` check, and the feature date printed by
  `scripts/check-daily-pipeline.sh`, which takes the version from the package rather than a copy of
  it. With a stored `v1` row newer than every
  `v2` row, or on a date without `v2` rows, each gives the answer it gives without that row.
  A market with predictions and no `v2` rows is reported by `predictions_are_current` as stale; the
  check does not raise.

Monitoring:

- **P19.** `predictions_cover_priced_listings` fails when, for some market's newest scored session,
  either of these holds, and passes otherwise:
  - more than one listing that had a bar was not scored and no gap explains it (the allowance of one
    is today's);
  - fewer than 80% (`catchup.MIN_COVERAGE`) of the listings that had a bar were scored, whatever the
    reason. Exactly 80% passes.

  A gap explains a listing on session `k` when, for `n` equal to 1, 5, 21 or 63, `s[k − n]` is after
  the listing's first bar and the listing has no bar there, as stored when the check runs. For each
  market it looks at, `<exchange>/unscored_after_gap` holds the tickers of the unscored listings a
  gap explains, sorted, and an empty list when there are none. `<exchange>/unscored_listings` stays
  a number and counts the others. A market that fails has its entry in `short`, as today, and the entry
  says how many listings were scored and how many had a bar.

## Interface

In `quantpulse.features.engineering`, with unchanged signatures:

```python
FEATURE_VERSION = "v2"


def compute_features(bars: pd.DataFrame) -> pd.DataFrame: ...
def make_forward_returns(bars: pd.DataFrame, horizon: int) -> pd.DataFrame: ...
```

- `make_forward_returns` now reads `exchange` when the frame has it, as `compute_features` does.
- Both need all of a market's bars in one frame. Given a single stock, they cannot see that a day
  missing for it was a trading day for the others. Every production caller already passes whole
  markets (`load_price_bars`).
- The nightly features step holds one market at a time to stay within its container's memory
  (`refresh_features`), and `tests/integration/test_step_memory.py` must keep passing.

## Examples

**E1. A two-day gap: IAG.L, 2024-12-16 and 2024-12-17.** London traded on both days and IAG has no
bar on either. Its stored closes around them:

| Date | Close | Date | Close |
|---|---|---|---|
| 2024-11-15 | 241.8020 | 2024-12-11 | 287.8833 |
| 2024-11-18 | 244.5009 | 2024-12-13 | 293.0812 |
| 2024-11-19 | 239.6029 | 2024-12-18 | 302.6773 |
| | | 2024-12-20 | 305.6761 |

- `ret_5` on 2024-12-20 is 305.6761 / 293.0812 − 1 = 0.0430, from five sessions earlier,
  2024-12-13. Today it is 0.0618, from 2024-12-11, seven sessions earlier.
- The 21-session label on 2024-11-19 ends on 2024-12-18: 302.6773 / 239.6029 − 1 = 0.2632. Today it
  ends on 2024-12-20 and is 0.2758.
- 2024-11-15 and 2024-11-18 have no label, because theirs would end on the missing days.
- The gap leaves out the feature rows of 2024-12-18 (`ret_1`), 2024-12-23 and 2024-12-24 (`ret_5`),
  2025-01-17 and 2025-01-20 (`ret_21`), and 2025-03-18 and 2025-03-19 (`mom_63`).

**E2. A closed day with bars: XPAR, 2019-12-25.** All 41 Paris stocks have a bar with volume 0.
AC.PA closes at 37.3053 on both 2019-12-24 and 2019-12-25, and at 37.4740 on 2019-12-27, the next
session. There is no row and no label on 2019-12-25. `ret_1` on 2019-12-27 is
37.4740 / 37.3053 − 1 = 0.0045, from 2019-12-24. Returns that reach back past the closed day start
one stored row earlier than today: `ret_21` on 2019-12-27 is 0.0664, where today it is 0.0708.

**E3. The minimum.** A stock has traded daily for 100 sessions, then misses three separate days, none
next to another, within the last 20 sessions and not 1, 5 or 21 sessions ago. The 21-session window
holds 21 − 2 × 3 = 15 daily returns, so `vol_21` exists. With a fourth such day it holds 13, fewer
than 14, and the row is left out.

## Existing tests that change

Checked on 2026-12-23 by running the unit, Dagster and integration tests against a throwaway version
of P1–P16. Everything else passed. Each change is made with the
spec's tests, before any code, in its own commit, and no other existing test changes:

- `tests/unit/test_spec_outside_information.py::test_p1_feature_set_is_todays`: `"v1"` becomes
  `"v2"`.
- `make_world` in `tests/unit/outside_information_world.py` dates its bars on weekdays, holidays
  included. It uses each market's `trading_days` instead, with the same number of sessions. Without
  that, 21 tests of the finished study fail on too few dates; with it, all pass unchanged.
- `tests/integration/test_data_loading.py::test_a_missing_session_lets_later_bars_add_rows_before_the_cut`
  asserts the behaviour this spec removes. It becomes the opposite, on real sessions: the later bar
  gives the stock with the gap no label it did not have, and the two cuts hold the same rows.

## Docs that change with the code

Each of these describes what changes here, most of them that features or labels count rows:

- `docs/adr/0006-price-data-is-filled-not-rewritten.md`, "Consequences": a dated note that it
  is done, with a link here;
- `docs/roadmap.md`, "Next" item 6: done, with what it changed;
- `docs/measurement.md`, "Refit a past model on the bars it saw", and the matching gotcha in
  `CLAUDE.md`. The rule stands. The reason becomes a bar stored late, which adds rows and changes
  ranks before the cut, and the row-counting case becomes history;
- `docs/findings/shadow-run.md`: a dated note only, since the finding describes what happened;
- `docs/architecture.md` and `docs/runbook.md`, on `predictions_cover_priced_listings`: a stock that
  a gap explains is listed apart, and under 80% scored fails (P19);
- `docs/findings/partial-cross-sections.md`, on its third fix: a dated note that a stock a gap explains
  no longer counts towards the one allowed (P19);
- the docstrings of `ml/shadow_forward.py` and `catchup.ticker_gap_days`, and the module docstring of
  `tests/unit/test_catchup_ticker_gaps.py`.

## When this merges

**Not before the shadow verdict is read and saved for every market in the shadow run**, expected
about 2026-12-29. Until then each week's model must refit exactly from the features it was trained
on, and this changes them.

- The first evening run after the deploy computes and stores `v2` before it scores. Until then the
  stored-feature date reads as empty. Predictions already published are not re-scored.
- The `v1` rows stay, at a cost of about 320 MB in a database of 1.9 GB. Reverting the change makes
  them current again, and the next refresh brings them up to date.
- The next Saturday retrain is the first on the new panel. The gate re-scores each champion on the
  same new holdout, so the comparison stays fair. Today's champions were fitted on the old features,
  which have the same names and the same definitions except around gaps.
- Past figures are not recomputed. A model fitted before the merge no longer refits exactly, and
  `quantpulse champion-forward` will probably report its holdout as not reproduced, because it
  rebuilds features from prices and allows 1e-6. That is expected, not a fault.

## Out of scope

- **Filling, correcting or deleting prices**, including the two closed days' bars.
- **Deleting stored `v1` rows.**
- **The gate's promotion margins.** `Exchange.ic_promotion_margin` asks to be re-measured when the
  panel changes. That is a separate measurement, and changing a margin is a separate decision.
- **Stored rows that a later bar makes incomplete.** If the first bar for a day arrives after the
  next days were stored, that day becomes a session, and the other stocks' rows 1, 5, 21 and 63
  sessions on should go. The refresh does not delete them. Training is unaffected, since it computes
  its rows afresh.
- **Scoring a stock that has no feature row.** It is not scored that day, as today during its first
  63 sessions, and the daily book holds nothing in it. Giving the model a blank instead would be a
  guess: a model trained without blanks reads one as a fixed value, not as unknown.
- **`quantpulse status` and the late-bars re-score**, which still name every unscored listing with a
  bar, gap or not. The re-score stops after one pass that changes nothing.
- **Returns outside the model's features and labels**: the paper books, the dbt marts and
  `quantpulse` queries that step over stored rows.
- **The finished outside-information study** (`features/outside.py`, `ml/outside_information.py`),
  whose exposures count rows by its own spec. Its result stands on the image it ran on.
- **Dates outside the range the calendar library covers**, and bars that break the Terms, such as a
  repeated ticker and date.

## Open questions

One, and only P19 depends on it. The owner chose on 2026-10-24 that any market short by more than
one name is reported ([finding](../findings/partial-cross-sections.md), third fix). P19 makes an
exception to that, so it waits for the owner's yes. Without it P19 and decision 5 are dropped, the
check stays as it is, and P1–P18 do not change.
