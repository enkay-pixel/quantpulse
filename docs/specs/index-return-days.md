# Spec: compare the book and the index over the same day

**In short:** the paper book's return stored on a date is what it earned from that close to the next
one, but the index return beside it is the day before. This lines the two up, so beta (how much the
book moves with the market) and everything computed with it describe the same day.

Source: [architecture.md](../architecture.md), "Measuring skill vs market exposure": "Beta answers
'how much of this is just the market?' and alpha answers 'what does the signal actually add?'".
[roadmap.md](../roadmap.md) M10 calls the decomposition "the fair read on a market-neutral book".
Neither holds while the two returns come from different days. Found 2026-12-24: `build_book`
(`ml/portfolio.py`) takes the "next-day realized return", close `t` to the next close, and
`fct_portfolio_vs_benchmark` takes the index from the previous close to close `t`.

The effect, on the stored data with the last book day at 2026-12-22: New York's live beta reads
−0.15 and is 0.60, with an R² of 0.43, not 0.03. So the README and the roadmap are wrong to say
that beta confirms the books are market-neutral. No alpha changes sign or crosses |t| = 2 in a live
record.

Decided 2026-12-24: the index moves to the book's dates, not the other way round. The book's dates
are the days its positions were formed on; the phases, the track record and every other mart use
them. Undo: revert the change, run `dbt build` and redeploy the API and the dashboard. Nothing
stored outside the `analytics` schema changes.

## Terms

- **Market date** of an exchange: a date on which `stg_prices` has at least one bar for it.
- **End date** of a book day `t`: the exchange's first market date after `t`. The book's return on
  `t` runs from close `t` to the close on this date. A book day always has one, because the book
  stores no row without a next close.
- **Index close**: `stg_prices.close` of the exchange's ticker in the `benchmarks` var. A null or
  zero close counts as missing.
- **The comparison**: `analytics.fct_portfolio_vs_benchmark`.
- **The decomposition**: `analytics.fct_alpha_beta`.
- **Equal**: to within `1e-9`, relative or absolute.

## Properties

- **P1.** In every row of the comparison, `benchmark_daily_return` equals the index close on the end
  date divided by the index close on `date`, minus 1. It is never null.
- **P2.** In every row, `benchmark_equity` equals the index close on the end date divided by the
  index close on the `date` of that exchange's first row. So the first row reads 1 plus its own
  `benchmark_daily_return`, as the book's equity on its first day includes that day's return.
- **P3.** The comparison has a row for a book day exactly when the index has a close on both that
  day and its end date. The first and the last book day are included on the same terms. A session
  with no index close therefore removes two days, the one before it and itself, and no return is
  ever taken across it. When the index's newest close arrives late, the newest book day has no row
  until it arrives and the marts are rebuilt.
- **P4.** Each row's `phase` and `portfolio_equity` equal `fct_portfolio_daily`'s `phase` and
  `equity` for the same `date` and `exchange`.
- **P5.** For each exchange and phase, the decomposition's `n_days` is the number of rows the
  comparison has for it.
- **P6.** When a book's return is `c + b × (the index's return from close t to the end date's
  close)` on every day of a phase of at least 20 days, with an index whose returns are not all the
  same, the decomposition gives `beta` equal to `b` and `alpha_annualized` equal to
  `252 × c + (b − 1) × 0.04`, to within 1e-6. The 0.04 is the `risk_free_rate` var. When `b` is at
  least 0.1 in size, `r_squared` is 1 to within 1e-6. The rest holds for negative, zero and positive
  `b`.
- **P7.** Markets don't affect each other: adding or removing prices or book days of one exchange
  changes no row of another. A date on which only another exchange has bars is not a market date
  here, so it is never an end date.
- **P8.** Where P6's fit leaves nothing over, the build still succeeds, and `alpha_std_error_annualized`
  is between 0 and 1e-6. In general, with the residual `Syy − Sxy² / Sxx` of a phase of at least 20
  days whose index returns are not all the same: at zero or below, `alpha_std_error_annualized` is 0
  and `alpha_t_stat` is null; above zero, both are what they are today, and `alpha_t_stat` is alpha
  over its standard error. On an exact line the residual should be 0 but rounds to either side of it.
  Today's model takes the square root of a negative one, which Postgres refuses, so `dbt build`
  fails: on Postgres, 1,604 of 4,000 random exact lines came out below zero and 704 at zero
  (2026-12-24).
- **P9.** `GET /portfolio/equity-curve` returns every book day with the `phase` that
  `fct_portfolio_daily` gives it, whether or not the comparison has a row for that day.
  `benchmark_equity` is the comparison's for that day, and null where the comparison has no row.
  Before the marts are first built, both are null on every day, as now.

## Interface

The columns, their types and the grain of both marts stay as they are, and so do the fields of
`GET /portfolio/equity-curve` and `GET /portfolio/alpha-beta`. The first reads its phases from
another mart (P9), because a book day's phase does not depend on the index. A day without one is drawn
as replay, and a live day would lose its phase whenever the index's close is late.

```text
analytics.fct_portfolio_vs_benchmark (date, exchange, phase, portfolio_equity,
                                      benchmark_equity, benchmark_daily_return)
analytics.fct_alpha_beta             (exchange, phase, n_days, beta, alpha_daily, ...)
```

The tests seed `prices`, `universe`, `portfolio_snapshots` and `model_runs`, run the real dbt build,
and read the two marts and the two endpoints.

## Examples

- **E1.** Market dates `d1` to `d4`, index closes 100, 110, 99 and 118.8, book rows on `d1` to `d3`.
  `benchmark_daily_return` is 0.10, −0.10 and 0.20, and `benchmark_equity` 1.10, 0.99 and 1.188.
  Before this change they were null, 0.10 and −0.10, and 1.00, 1.10 and 0.99.
- **E2.** Market dates `d1` to `d5`, book rows on `d1` to `d4`, and no index close on `d3`, where
  other stocks do have a bar. The comparison has rows for `d1` and `d4` only, and `d4`'s
  `benchmark_equity` is the close on `d5` divided by the close on `d1`.
- **E3.** New York is closed on a day Johannesburg trades. The New York book day before the holiday
  ends on New York's next trading day, and its row is there.
- **E4.** E2's days through the endpoint, all of them live: four points, all with phase `live`, and
  `benchmark_equity` null on `d2` and `d3`.
- **E5.** The live records, from the stored data with the last book day at 2026-12-22, before →
  after. They were computed by a separate query, for checking the result on the real data, not for
  a test:

  | Market | Days | Beta | R² | Alpha a year | Alpha t | Information ratio |
  |---|---|---|---|---|---|---|
  | XNYS | 110 | −0.146 → 0.602 | 0.025 → 0.434 | +1.2% → +5.0% | 0.05 → 0.26 | 0.34 → 0.47 |
  | XJSE | 105 | −0.007 → 0.152 | 0.000 → 0.149 | −27.5% → −27.9% | −2.42 → −2.66 | −1.28 → −1.77 |
  | XLON | 47 | −0.031 → 0.256 | 0.003 → 0.174 | −28.5% → −29.0% | −1.49 → −1.67 | −1.26 → −2.52 |
  | XETR | 37 | 0.022 → 0.173 | 0.005 → 0.312 | −2.6% → −3.6% | −0.15 → −0.26 | −0.19 → −0.51 |
  | XSWX | 41 | −0.079 → 0.073 | 0.023 → 0.021 | −19.1% → −21.4% | −1.21 → −1.35 | −2.27 → −2.78 |

  In the replays, New York's beta goes from −0.05 to 0.35 and its alpha t from 1.22 to 0.02. The
  others' betas end between 0.06 and 0.15. Johannesburg's replay goes from 2,072 days to 2,071 and
  New York's from 2,082 to 2,083 (P3: a gap costs two days, and the first day now counts).

## Tests that change

All in `tests/integration/test_evidence_api.py`. Its last book day is also its last price day,
which cannot happen in the real book, and by P3 that day would have no row. The fixture gains one
more price day for both tickers, the next business day after the last book day (Mon 2024-07-15),
continuing the same closes, and no book row or prediction on it. Three tests follow from that:

- `test_equity_curve_gains_phase_and_benchmark`: the first `benchmark_equity` is 502/501, not 1.0,
  and the last 511/501, not 510/501.
- `test_positions_with_context`: AAPL's `latest_close` is 111, not 110, because the endpoint takes
  the newest price date.
- `test_positions_price_lookup_ignores_other_markets`: the other market's price goes on a date
  later than the fixture's last price day. Today it goes on Mon 2024-07-15, which would now be the
  same day, and the test would pass without testing anything. It must fail when the lookup's
  `max(Price.date)` is put back to cover every market.

## Docs and text that change with the code

- `README.md`, the live record: the table and the paragraphs that read it, refreshed for New York and
  Johannesburg to 2026-12-22 with E5's figures and these: New York total return +2.11%, Sharpe +0.37,
  max drawdown −11.58%, win rate 53.6%, alpha +5.0% ± 19.1%; Johannesburg −9.42%, −3.22, −10.16%,
  41.9%, −27.9% ± 10.5%. The text says that the books hold equal money long and short but still move
  with the market, New York's most (beta 0.60, R² 0.43); that Johannesburg's alpha is past the |t| of
  2 that reopens the decision to keep its model, and is negative; and that earlier versions paired
  returns one day apart.
- `README.md`, the paragraph above that table: London (47 live sessions), Zurich (41) and Frankfurt
  (37) are now past the 20-session floor. The table keeps to the two markets with more than 100; the
  text says so, and that none of the three has an alpha past |t| = 2.
- `README.md`, "The JSE": the replay's alpha is +0.5% a year (t 0.15) and its information ratio −0.28,
  so it no longer "looked strong", and the live alpha is −27.9% ± 10.5% over 105 sessions. The
  champion's own "+0.7% over its 64" sessions goes, rather than standing beside newer figures.
- `README.md`, "Evidence" and "Measured honestly": neither says that beta confirms
  market-neutrality or that the book is "built to be market-neutral". It is built with equal money
  long and short, and beta measures what market exposure is left. The screenshots stay, with a
  sentence saying their beta, alpha and information ratio predate this correction.
- `docs/roadmap.md`: a dated correction in three places; the old figures stay as what was published
  then.
  - The live table to 2026-10-12, and "Beta near zero and R² near 0.006 confirm the books are
    market-neutral as designed" under it. Its beta, R², alpha, t and information ratio all used the
    wrong day. On today's stored data, which also has the transaction taxes added since, they are,
    to that date: New York 0.33, 0.10, +12.0% ± 22.2%, 0.54 and 0.08; Johannesburg 0.28, 0.28,
    −13.7% ± 14.4%, −0.95 and −1.55. So Johannesburg's alpha changes sign from the published +2.5%,
    and neither passes |t| = 2.
  - The daily book's replay alpha of +4.74%: it is +0.1% (t 0.02, not 1.22), with beta 0.35, not
    −0.05, R² 0.36, not 0.007, and an information ratio of −0.50, not −0.34.
  - The reviews of the Johannesburg model (alpha t +0.15, +0.05 and −0.39): they used the old dating.
    The corrected t was still inside 2, −0.95 to 2026-10-12 and −1.25 to 2026-10-26, so the trigger
    would not have fired on either date. `configs/decisions.yaml` keeps its conditions and its
    note.
- `docs/architecture.md`, "Measuring skill vs market exposure": which days the two returns cover, and
  that equal money long and short is not the same as no market exposure.
- `docs/data-dictionary.md`, `transform/models/marts/schema.yml` and the header comments of both
  models: the two index columns' meaning, and equal money long and short instead of no market exposure
  as the design. The two `schema.yml` descriptions that say "vs SPY" say each market's own index.
- Text that calls no market exposure the design: `beta` and `information_ratio` in
  `configs/glossary.yaml`, with the two files `scripts/export_glossary.py` writes from it, and the
  sentence `AlphaBetaCard` shows below |beta| = 0.2, which loses "which is the design". Its switch at
  0.2 stays.
- Text that says one missing index close costs one day; it costs two: the day-count note in
  `docs/data-dictionary.md`, `docs/architecture.md` (the catch-up sensor and `benchmark_freshness`),
  `docs/roadmap.md` ("lose the whole day"), and the docstrings and comments in `data/quality.py`,
  `orchestration/assets.py`, `orchestration/catchup.py`, `test_catchup.py`,
  `test_catchup_ticker_gaps.py` and `test_quality.py`. `docs/runbook.md` tells of 2026-08-11, when one
  day was lost, and stays.
- `docs/development-history.md`: an entry with the cause, how long it was published, and E5.

## Out of scope

- The book itself: `build_book`, its dates, returns, costs and phases.
- `fct_track_record` and every figure that does not use the index: Sharpe, drawdown, win rate.
- The conditions in `configs/decisions.yaml`. `live_alpha_resolves` keeps its threshold of 2 and reads
  the corrected t-statistic. Johannesburg was already past it.
- Making a book beta-neutral. That would be a new construction, not a correction.
- How the chart draws a day with no index value: the index line has a gap there, as now.
- Features, labels, training and the promotion gate. None of them reads either mart.

## Open questions

None.
