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
them. Undo: revert the change and run `dbt build`; nothing stored outside the `analytics` schema
changes.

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
- **P3.** The comparison has a row for a book day exactly when the index has a close on both that day
  and its end date. The first and the last book day are included on the same terms. A session with
  no index close therefore removes two days, the one before it and itself, and no return is ever
  taken across it.
- **P4.** Each row's `phase` and `portfolio_equity` equal `fct_portfolio_daily`'s `phase` and
  `equity` for the same `date` and `exchange`.
- **P5.** For each exchange and phase, the decomposition's `n_days` is the number of rows the
  comparison has for it.
- **P6.** When a book's return is `c + b × (the index's return from close t to the end date's
  close)` on every day of a phase of at least 20 days, with an index whose returns are not all the
  same, the decomposition gives `beta` equal to `b` and `alpha_annualized` equal to
  `252 × c + (b − 1) × 0.04`, to within 1e-6. The 0.04 is the `risk_free_rate` var. For `b ≠ 0`,
  `r_squared` is 1 to within 1e-6. It holds for negative, zero and positive `b`.
- **P7.** Markets don't affect each other: adding or removing prices or book days of one exchange
  changes no row of another. A date on which only another exchange has bars is not a market date
  here, so it is never an end date.

## Interface

The columns, their types and the grain of both marts stay as they are, and so do
`GET /portfolio/equity-curve` and `GET /portfolio/alpha-beta`:

```text
analytics.fct_portfolio_vs_benchmark (date, exchange, phase, portfolio_equity,
                                      benchmark_equity, benchmark_daily_return)
analytics.fct_alpha_beta             (exchange, phase, n_days, beta, alpha_daily, ...)
```

The tests seed `prices`, `universe`, `portfolio_snapshots` and `model_runs`, run the real dbt build,
and read the two marts.

## Examples

- **E1.** Market dates `d1` to `d4`, index closes 100, 110, 99 and 118.8, book rows on `d1` to `d3`.
  `benchmark_daily_return` is 0.10, −0.10 and 0.20, and `benchmark_equity` 1.10, 0.99 and 1.188.
  Before this change they were null, 0.10 and −0.10, and 1.00, 1.10 and 0.99.
- **E2.** Market dates `d1` to `d5`, book rows on `d1` to `d4`, and no index close on `d3`, where
  other stocks do have a bar. The comparison has rows for `d1` and `d4` only, and `d4`'s
  `benchmark_equity` is the close on `d5` divided by the close on `d1`.
- **E3.** New York is closed on a day Johannesburg trades. The New York book day before the holiday
  ends on New York's next trading day, and its row is there.
- **E4.** The live records, from the stored data with the last book day at 2026-12-22, before →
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

`tests/integration/test_evidence_api.py`, `test_equity_curve_gains_phase_and_benchmark`, expects the
first `benchmark_equity` to be 1.0 and the last to be 510/501. Both were the old dating; P2 replaces
them.

## Docs that change with the code

- `README.md`: the live table and the paragraphs that read it, refreshed for both markets to
  2026-12-22 with E4's figures and these: New York total return +2.11%, Sharpe +0.37, max drawdown
  −11.58%, win rate 53.6%, alpha +5.0% ± 19.1%; Johannesburg −9.42%, −3.22, −10.16%, 41.9%,
  −27.9% ± 10.5%. The text says that the books hold equal money long and short but still move with
  the market, New York's most (beta 0.60, R² 0.43); that Johannesburg's alpha is past the |t| of 2
  that reopens the decision to keep its model, and is negative; and that earlier versions paired
  returns one day apart. Lines 79 to 80 no longer say that beta confirms market-neutrality. The
  screenshots stay, with a sentence saying their beta and alpha predate this correction.
- `docs/roadmap.md`: a dated correction beside "Beta near zero and R² near 0.006 confirm the books
  are market-neutral as designed" and beside the replay's "beta −0.05, R² 0.007". The old figures
  stay as what was published then.
- `docs/architecture.md`, "Measuring skill vs market exposure": which days the two returns cover, and
  that equal money long and short is not the same as no market exposure.
- `docs/data-dictionary.md`, `transform/models/marts/schema.yml` and the header comments of both
  models: the two index columns' meaning, and the note on day counts (a missing index bar now costs
  two days). The docstrings of `benchmark_gaps` (`data/quality.py`) and `benchmark_freshness`
  (`orchestration/assets.py`) say "a whole day" and change the same way.
- `docs/development-history.md`: an entry with the cause, how long it was published, and E4.

## Out of scope

- The book itself: `build_book`, its dates, returns, costs and phases.
- `fct_track_record` and every figure that does not use the index: Sharpe, drawdown, win rate.
- The conditions in `configs/decisions.yaml`. `live_alpha_resolves` keeps its threshold of 2 and reads
  the corrected t-statistic. Johannesburg was already past it.
- Making a book beta-neutral. That would be a new construction, not a correction.
- `AlphaBetaCard`: its text already changes at |beta| = 0.2, and New York's will now say that a real
  share of the return is the market moving.
- Features, labels, training and the promotion gate. None of them reads either mart.

## Open questions

None.
