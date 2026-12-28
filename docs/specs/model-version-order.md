# Spec: the newest model version is the highest number

**In short:** when two versions of a market's model have scored the same stock on the same day, the
newer one should count. Version numbers are stored as text, and as text "9" comes after "10". The
marts already compare them as numbers. The paper books, the API, the advisor brief and the status
report don't yet. After this change they all do.

Source: [the live record](../roadmap.md#the-live-record--the-only-numbers-worth-judging), "the only
numbers worth judging", and [development-history.md](../development-history.md): "the marts take the
newest model version per date". `stg_predictions` has cast the version to a number since 2026-08-13,
because otherwise "the paper book would be driven by a champion that had already been replaced".
But the paper books don't read `stg_predictions`. They read `predictions` themselves, in text
order, and so do six other readers. Two more pick no version at all.

No figure changes today. On 2026-12-28, none of the 435,706 stored scores shares its stock and day
with another version's, and no market has two versions on one day. Three things can put two there:

- `quantpulse score --replay` on a market where a version other than its current champion has scored
  any day.
- A promotion dated on or before the newest session, followed by a re-score of that session. A
  retrain that drift starts on a weekday can do this.
- A demotion, followed by a re-score of the newest session by the older champion.

A Saturday promotion on its own does not: scoring leaves a day older than the promotion alone. Text
order would then be wrong at once in two markets. Johannesburg's champion is version 3 and its next
candidate is 27. Frankfurt's champion is 2 and its next is 11.

Decided 2026-12-27: the newest version is the highest number, in every reader. Undo: revert the
change, redeploy, and rebuild the books and marts. The stored scores don't change.

## Terms

- **Version**: `predictions.model_version`, the number MLflow gives a model when it is registered,
  stored as text. Each market numbers its own models from 1.
- **Stock-day**: one ticker on one date.
- **Newest version**, of a set of scores: the highest of their versions, compared as whole numbers.
- **Newest scored day** of a market: the latest date on which any of its stocks has a score.
- **Mixed day** of a market: a date whose stock-days don't all have the same newest version.
- **Per-stock readers**: the paper books, `GET /signals/history/{ticker}`, `signal` in
  `GET /options/{ticker}/idea`, `latest_score` in `GET /portfolio/positions`, and
  `quantpulse sensitivity`.
- **Per-market readers**: `GET /predictions/latest`, the model's rank in
  `GET /research/brief/{ticker}`, the predictions line of `quantpulse status`, and the predictions
  line of `scripts/check-daily-pipeline.sh`.

## Properties

- **P1.** For every stock-day a per-stock reader uses, it uses the score of that stock-day's newest
  version. `GET /signals/history/{ticker}` returns that version beside the score.
- **P2.** Each per-market reader names or uses the newest version among all the market's scores on
  its newest scored day.
- **P3.** `GET /predictions/latest` lists exactly the stocks that P2's version scored that day, and
  the brief ranks the stock among exactly those. A stock only an older version scored is in neither,
  as now.
- **P4.** A superseded score changes nothing. Adding a score for a stock-day that already has one
  from a higher version, or removing such a score, leaves the output of every reader in this spec
  the same, whatever its value and the order the rows were stored in. So `quantpulse sensitivity`
  counts each stock-day once.
- **P5.** The readers agree. On a day that is not mixed, the paper books, signal history,
  `stg_predictions` and, on the newest scored day, `/predictions/latest` give each stock the same
  score from the same version.
- **P6.** On a day a book trades, its snapshot's `model_version` is the newest version among the
  scores P1 gives it for that day. Today it is the version of the alphabetically first stock, so on
  a mixed day the ticker's name decides the version, and through it whether
  `fct_portfolio_daily` calls the day `live` or `backfilled`. The daily and long-only books trade
  every day.
- **P7.** The order looks at the numbers only, never at `model_runs`. After a demotion the withdrawn
  version still has the higher number, so on a day both versions scored, its score stays the one
  used. Without a replay, each promotion or demotion leaves at most one such day, the newest session
  at that moment.
- **P8.** A version that is not a whole number is an error, never a guess: a Python reader that
  meets one among the scores it chooses from raises, and stores or returns nothing, as `dbt build`
  already fails on one. MLflow only issues whole numbers. The script reads the dates in the same
  query, so there such a version shows as `?` and the rest of the line stays right: a query that
  failed would be reported as missing prices.
- **P9.** Another market's versions never matter: adding a score for another market's stock changes
  no output, except in `quantpulse sensitivity`, which reads every market together. The same goes
  for a version P8 refuses: it stops only the readers of its own market. The `quantpulse status`
  command prints the markets in turn, so it stops at that market. `market_status` still answers for
  the others.
- **P10.** Versions are stored and returned as text, as now: `"10"`, not `10`. No field, type or
  table changes.

## Interface

No signature, endpoint, column or migration changes. The order is written once in the package and
every Python reader uses it. `stg_predictions` and `scripts/check-daily-pipeline.sh` can't import
it, so each keeps the same rule in its own SQL. In the script it only changes the version in a log
line.

The tests reach the readers through what exists:

```text
quantpulse.ml.portfolio.rebuild_portfolio(engine, session, books=None, exchange=...)
quantpulse.monitoring.status.market_status(engine, exchange).predictions_version
quantpulse sensitivity
GET /signals/history/{ticker}   GET /options/{ticker}/idea     GET /predictions/latest
GET /portfolio/positions        GET /research/brief/{ticker}
```

No test runs the script, so P2 and P8 are checked for it by hand before the merge: its query, on a
test database that holds E3's scores, and again with a version `"v3"` among them.

## Examples

- **E1.** One stock-day has a score of 0.01 from version 9 and 0.02 from version 10. Every per-stock
  reader uses 0.02. Today the books, signal history and the options idea use 0.01.
- **E2.** The same with versions 3 and 27, and with 2, 9 and 10: 27 and 10 count. Today it is 3 and
  9.
- **E3.** On a market's newest scored day, versions 9 and 10 both scored stocks A and B, and version
  9 alone scored C. `/predictions/latest` says version `"10"` and lists A and B. The brief ranks A
  out of 2, and has no model rank for C. `quantpulse status` reads `v10`. Today all three take
  version 9.
- **E4.** A mixed day (P6): the older version 9 alone scored the alphabetically first stock, and
  version 10 every other. The book uses all their scores, and its snapshot says `"10"`, not `"9"`.
  If version 10 was promoted after that day, the day is `backfilled`. Today it would read `live`.
- **E5.** A demotion (P7): version 10 scored Friday and is withdrawn on Saturday. Version 9 is
  champion again and re-scores Friday. Friday still shows version 10's scores, and Monday shows
  version 9's.
- **E6.** A replay by a newer champion: Johannesburg's version 3 scored 100 live days, then version
  27 is promoted and replayed over the whole history. The books switch to version 27 on all of those
  days, and `fct_portfolio_daily` marks them `backfilled`, because 27 did not exist then. That is
  the honest label, but the live record is gone from the books: only version 3's rows in
  `predictions` still hold it. Today text order would keep version 3 in the books and hide this. A
  market's first replay does the same when it comes after a second champion.
- **E7.** On the real data, a rebuild before and after the change gives the same books, to the last
  digit. For checking the result, not for a test.

## Tests that change

- `tests/integration/test_brief.py` stores its scores under version `"v3"`, which P8 refuses. It
  becomes `"3"`.
- The docstring of `tests/integration/test_prediction_version_order.py` says the paper book inherits
  `stg_predictions`' choice. It doesn't: the books read `predictions` themselves, by the same rule.

## Docs and text that change with the code

- `docs/runbook.md`, a new short section on replaying a market, which it doesn't cover today. It
  warns: don't replay a market once a version other than its current champion has scored any of its
  days, because of E6. And always pass `--exchange`: without it, `quantpulse score --replay` replays
  every market.
- The same warning, or a link to it, where people are told to run the command: `CLAUDE.md` (first
  champions), [ADR 0005](../adr/0005-exchange-as-a-first-class-dimension.md) step 3, and the
  `--replay` help text in `cli.py`.
- `Makefile`: `make bootstrap` ends with a replay of every market, so its help line says it is for an
  empty database only, as `CLAUDE.md` already does.
- `docs/runbook.md`, "Rolling back a promotion": the newest session keeps showing the withdrawn
  version's scores (P7, E5).
- `docs/runbook.md`, "Comparing the paper books": there are three books, not two. `daily` is the
  baseline, `horizon` differs from it in how often it trades, and `long_only` in having no short
  side. A new book changes exactly one field from the baseline and names it in `varies`, not
  "**only** `rebalance_days`". A rebuild is not "from scratch": it recomputes every day and
  overwrites it, and never removes a row.
- `CLAUDE.md`, "Paper books": the same three books and the same rule.
- `docs/roadmap.md`, "Both books are rebuilt on every `portfolio_equity` materialization": all three
  are.
- The header comment of `stg_predictions.sql`, which says a text sort there would drive the paper
  book: it would drive the marts, and the books apply the same rule themselves.
- The docstring of `GET /portfolio/books`, which says the books "differ only in rebalance
  frequency". It is also the endpoint's published description.
- `docs/data-dictionary.md`, `predictions`: which version counts when a stock-day has several.
- `docs/README.md`: this spec in the list of specs.
- `docs/development-history.md`: an entry with the cause, that nothing had been affected, and why a
  correct cast in one place hid the others.

## Out of scope

- Whether `quantpulse score --replay` should skip days another version has already scored. The
  runbook's warning covers it until that is settled.
- Which version is stored on a day the horizon book only holds its positions. Its positions come
  from an earlier day's scores, and nothing reads that day's version.
- `quantpulse sensitivity` reading every market together.
- Which days get scored, and by which champion.
- Training, the promotion gate, drift and the shadow run. None of them picks between versions of a
  stored score.
- The order of stocks whose scores are equal.

## Open questions

None.
