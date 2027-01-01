# Data dictionary — `market` database

**In short:** What every table holds and where it comes from. For what a term on the dashboard or in
the API means, see the [glossary](glossary.md).

> **Three databases share this Postgres server.** Only `market` (schemas `public` +
> `analytics`) is ours — defined by Alembic migrations and `src/quantpulse/db/models.py`.
> The `mlflow` and `dagster` databases are owned by those tools and **must not be modified
> by us**. Their conventions differ on purpose and are not a defect: MLflow stores every
> timestamp as `bigint` epoch-milliseconds and IDs as `varchar` (backend-portable, UTC by
> construction); Dagster uses naive `timestamp without time zone`. If you inspect the server
> in DBeaver and see int/varchar where you expected a datetime, you're almost certainly
> looking at one of those two, not at `market`.

Populated from M1 onward; columns finalized alongside the Alembic migrations. Since M11
the platform is multi-market, so **`exchange` is a dimension** on the tables that need it.
Tickers are globally unique (JSE names carry a `.JO` suffix), so `prices`, `features` and
`predictions` reach their market by joining `universe` rather than carrying the column.

**Types are chosen deliberately:** dates are `date`, all `*_at` timestamps are
`timestamptz`, prices/greeks/IV are `double precision` (matches numpy and the ML stack —
`numeric` would be pedantic here), counts are `bigint`, feature vectors / positions /
metrics are `jsonb`. Categorical *domain* columns carry CHECK constraints that document and
enforce their vocabulary — `asset_type`, `option_type`, `source`, `run_type`, `decision`.
`exchange` and `variant` are intentionally **not** CHECK-constrained: they are config-driven
(markets from `data.calendar.EXCHANGES`, books from `ml.portfolio.BOOKS`) and validated in
Python, so a DB CHECK would duplicate that and force a migration on every new market or book.

| Table | Grain | Purpose |
|---|---|---|
| `universe` | ticker | Tradable universe with metadata (name, type stock/etf, active flag, **exchange** — the source of truth for which market a ticker belongs to, and **last_session**, the last session a delisted ticker traded, NULL while listed). A delisted ticker stays active so its history keeps training; ingest, catch-up, coverage and the completeness check stop expecting a bar from it after its last session. Set from `delisted:` in `configs/universe.yaml` (since 2026-12-04) |
| `prices` | (ticker, date) | Daily OHLCV bars, adjusted; source column, always `yfinance` (the constraint still admits `stooq`, from a fallback removed 2026-10-13). Vendor unit glitches repaired on write (see `data/cleaning.py`) |
| `features` | (ticker, date) | Engineered features; cross-sectional ranks are computed **within** each exchange |
| `predictions` | (ticker, date, model_version) | Champion-model forward-return scores, per market's own champion. When several versions scored the same stock and day, the highest version number counts, compared as a number although `model_version` is text ([spec](specs/model-version-order.md)) |
| `model_runs` | run id | Training/evaluation/promotion audit log (metrics, decision, MLflow run id, **exchange**). Append-only: a `demotion` row withdraws *its own version's* promotion (the prior champion stands). `metrics` also carries audit strings — the holdout window (`holdout_start/end/days`) and demotion reasons — which the API filters to numbers |
| `drift_metrics` | (date, **exchange**, metric) | KS/PSI feature drift, measured **per market** — pooling halved the signal and hid its size (incident 28). Rows written before 2026-08-11 carry `exchange = 'POOLED'`: they measured both markets mixed and belong to neither, so queries filtering by a real market code correctly skip them |
| `portfolio_snapshots` | **(date, exchange, variant)** | Simulated paper-book equity, exposure, turnover. Several *books* (`daily` / `horizon` / `long_only`) run per market — see [architecture.md](architecture.md) |
| `option_quotes` | (snapshot_date, ticker, expiry, strike, option_type) | Daily live option-chain snapshots + Black-Scholes Greeks. NYSE only (no free JSE chain data). Accumulates forward — no free history exists to backfill |
| `short_interest` | (ticker, settlement_date) | Shares sold short, days to cover and share of float per settlement, from yfinance — the research branch's first table ([ADR 0007](adr/0007-research-branch-evidence-not-instructions.md)). Insert-only, so `ingested_at` is when a figure first became known; history is joined on that date, never on settlement, because figures arrive a week or two late. The vendor shows only the latest two settlements, so this too accumulates forward |
| `page_views` | (ticker, date) | Daily English Wikipedia views of each stock's article, both markets — public attention, the research branch's first JSE-covering table (ADR 0007). Titles in `configs/attention.yaml`; `article` records which title was counted. Insert-only, backfilled to 2018. An unpublished day is absent, not zero |
| `watchlist` | ticker | The research watchlist (ADR 0007): names the research branch follows that the model does not, synced from `configs/watchlist.yaml` with the market, the kind, the Wikipedia title and a sentence on why each is followed. A universe ticker is refused |
| `watchlist_prices` | (ticker, date) | Daily adjusted bars for the watchlist's names, from yfinance. Refetched in full each evening so a split or dividend adjustment lands; nothing trains on them. History stays when a name leaves the list |
| `watchlist_option_quotes` | (snapshot_date, ticker, expiry, strike, option_type) | The watchlist's nightly option chains, in the universe's ±20% band, with the same columns as `option_quotes`. US names only. Accumulates forward |
| `insider_transactions` | (accession, seq) | Trades in a company's stock by its directors, officers and over-10% owners, from Form 4 on SEC EDGAR (ADR 0007): who, their role, the SEC transaction code (P purchase, S sale, others grants, exercises and tax withholding), shares, price, and whether the filer said it was planned in advance (Rule 10b5-1; null on older forms). Insert-only; US stocks only |
| `holder_filings` | accession | Stakes over 5%, from structured Schedules 13D (may seek influence) and 13G (passive) since December 2024: filer, shares, percent, and the share class it is in (a company with several classes is filed on per class). An amendment under 5% is an exit. Insert-only |
| `edgar_filings` | accession | Every EDGAR filing the ownership fetch has read and its outcome: stored, about another company (a company's list holds its own stakes in others), or nothing to store. What stops a filing being fetched twice |
| `financial_facts` | (ticker, concept, unit, period_end, duration_days, accession) | Tagged figures from each 10-K and 10-Q, from SEC EDGAR's XBRL facts (ADR 0007): revenue, profit, earnings per share, cash flow and the balance sheet, from 2016. Kept as reported, so a restatement sits beside the original; `duration_days` is the period's length for a flow and zero for a balance. Insert-only; US stocks only |
| `fundamentals_fetches` | ticker | When each company's XBRL facts were last fetched and the newest statement seen then, so a statement the facts document lacks is retried weekly rather than every morning |
| `option_book_positions` | (book, opened, ticker) | The paper options book's spreads (ADR 0008): one row per name the 21-session share book held at each rebalance — strikes, expiry, cost to open, latest value and what it was valued from (quote, last quote, intrinsic, settled). A name that could not be traded is a `skipped` row with the reason. Rebuilt in full nightly |
| `held_option_quotes` | (snapshot_date, ticker, expiry, strike, option_type) | Both legs of every open spread in the paper options book, captured each night at any strike (ADR 0008), with the same columns as `option_quotes`. Taken from the same download, so the two agree wherever both hold a contract. Kept apart so the ±20% band in `option_quotes` is unchanged for everything that reads it. Accumulates forward from 2026-10-19 |
| `option_book_daily` | (book, date) | The options book's value on each snapshot day, starting at 1.0, with its cash and replay/live phase. Rebuilt in full nightly |
| `pipeline_alerts` | alert id | Pipeline failures recorded by the Dagster run-failure sensor, served at `GET /alerts`. Operational tail, not an audit trail: trimmed to the newest 200. In the database because the daemon writes it and the API (a different container) reads it |

Every `ticker` column (`prices`, `features`, `predictions`, `option_quotes`) is a foreign
key to `universe.ticker` (`ON DELETE RESTRICT`), so no derived row can point at a ticker the
platform doesn't know. `short_interest`, `page_views`, the `watchlist` tables and the ownership
tables are the deliberate exceptions: research tickers must be addable without entering the
model's training universe (ADR 0007).

## `analytics` schema (dbt-managed — see `transform/`)

Every mart below carries `exchange`, so the dashboard's market switcher scopes each one.
The two option marts are single-market by necessity. Ratios (Sharpe, information ratio,
win rate, beta) are **nulled below 20 days** (`min_days_for_ratios`): a handful of days
annualizes to a confident-looking number that is pure noise. Counts and totals survive at
any sample size.

| Relation | Grain | Purpose |
|---|---|---|
| `stg_*` (views) | 1:1 with raw | Typed, renamed staging; `stg_predictions` dedupes to newest model version; `stg_portfolio_snapshots` pins `variant = 'daily'` but keeps every market |
| `fct_daily_returns` | (ticker, exchange, date) | Simple returns + 21-day rolling volatility/mean |
| `fct_signal_performance` | (date, exchange, signal_quintile) | Next-day realized return per signal quintile (1 = strongest), ranked **within each market** — model-skill readout |
| `fct_portfolio_daily` | (date, exchange) | Portfolio with cumulative return, running drawdown, rolling 63d Sharpe, and evidence `phase`, all partitioned per market. **Three phases**: `replay` (before the first promotion), `backfilled` (a day scored by a champion promoted *after* it — in-sample, so excluded from the live record), `live` (genuinely out-of-sample) |
| `fct_portfolio_vs_benchmark` | (date, exchange) | Strategy equity vs that market's benchmark (SPY / STX40.JO), over the same days. `benchmark_daily_return` runs from the index's close on `date` to its close on the market's next date, as the book's return does; `benchmark_equity` is that later close over the index's close on the first row's `date`, so the first row already includes one day's return. A day without both closes is dropped rather than nulled — see the note below |
| `fct_track_record` | (exchange, phase) | Per-phase performance summary — the `live` row is the honest out-of-sample record |
| `dim_universe` | ticker | Members with exchange and price-coverage metadata |
| `fct_alpha_beta` | (exchange, phase) | CAPM decomposition vs the market's benchmark: beta (the market exposure left in a book that holds equal money long and short), annualized alpha, R², tracking error, information ratio (Postgres regression aggregates over excess returns) |
| `fct_option_summary` | (ticker, snapshot_date) | ATM implied volatility and put/call open-interest ratio (NYSE) |
| `fct_iv_surface` | (ticker, snapshot_date, expiry, option_type, moneyness_bucket) | Mean IV — the volatility smile/skew and term structure (NYSE) |
| `fct_gamma_by_strike` | (snapshot_date, ticker, strike) | Option dollar gamma per 1% move (gamma × OI × 100 × spot² × 0.01), calls and puts apart, over live contracts with a sane IV — the stock a hedger would trade if a dealer were on the other side of every contract. The one definition the positioning mart and the strike chart read (NYSE) |
| `fct_positioning` | (ticker, snapshot_date) | Research branch: call and put gamma against 20-session average dollar volume, the near-term share of call gamma, and short interest joined as of the day it became known. Fuel for a squeeze, not timing (NYSE) |
| `fct_attention` | (ticker, date), newest 400 days | Research branch, both markets: the past week's mean Wikipedia views over the median of the 90 days before it (`attention_ratio`), windows by date so a missing day shortens a window instead of stretching it, and over the row's own article only, so a renamed article starts a new series; null under 60 baseline days |

### Why two marts can disagree about the live day count

`fct_track_record` counts a day if the paper book has a row for it. `fct_alpha_beta` and
`fct_portfolio_vs_benchmark` additionally need a **benchmark** close on that date and on the
market's next one, and they inner-join to get them. So one session without a benchmark bar
costs those two marts two days, the one before it and itself, while both remain in the track
record. The counts then differ by two, with nothing on screen explaining it. They differ by one
while the benchmark's newest bar is late: the newest book day has no row until it arrives.

The `benchmark_freshness` asset check now catches this at ingest rather than leaving it to
be noticed by hand-comparing day counts. It reports any session a market ingested that its
benchmark lacks, over a 30-session window, per market. It exists as a *separate* check
because both existing guards are blind to it by design: the catch-up sensor's coverage
floor is a share of the universe (28 of 29 JSE names clears 0.8 comfortably and never
retries), and `recent_prices_quality` judges every ticker against one 0.95 completeness
ratio, which scores a single absent day 0.967. Both are right to shrug at one missing
ticker — the benchmark is simply not one ticker among fifty. Non-blocking: a stale
benchmark thins the alpha numbers, it does not corrupt them, and it must never stop an
ingest.

The catch-up sensor then *acts* on it — and, since 2026-10-13, on any ticker a session is
missing, not only the benchmark. `catchup.ticker_gap_days` makes a session with absent
tickers its own reason to re-ingest it, alongside thin coverage; the two reasons are
deduplicated so a day that is both spends one attempt, not two. It is bounded three times
over, because unlike coverage this trigger cannot fix itself — a re-ingest only helps if the
vendor has since published:

- The per-session daily budget caps attempts at three, and `TICKER_GAP_RETRY_SESSIONS` keeps
  only the newest five ingested sessions eligible, so a bar that never arrives stops being
  chased after about a week instead of being re-fetched for the full 30-day lookback. The
  post-close check goes on reporting it: reporting forever is cheap, retrying forever is not.
- A session a training run has already used is never filled. Refits that check a model —
  the shadow scorer's, every week — need its training data unchanged.
- The re-ingest is **fill-only**: it fetches just the missing tickers and inserts without
  overwriting, so the bars the session already has stay as stored. Re-serving a stored day
  after a dividend would otherwise put a differently adjusted close between unadjusted
  neighbours. A vendor that still has nothing is recorded as such, not as a failure.

No catch-up of yesterday is requested while today's session is trading, since that one-day
fetch would end on the open session — the misdating described below.

**Usually the cause is a bar that has not arrived yet, not one that is missing.** JSE bars
in particular can land a day or more late: STX40.JO had no 2026-08-11 bar when the session
was first ingested *or* when it was retried the next morning against both yfinance and
Stooq — the gap looked permanent, and was written up here as one. Two days later the bar was
simply there (close 10857), and a plain re-fetch closed the gap. Two lessons, both paid for:

- **A benchmark gap is not evidence of a hole at the vendor.** Before concluding anything,
  re-fetch on a later day. An absent bar and a not-yet-published bar are indistinguishable
  at the moment you look, and the second one is far more common.
- **A wider window does not recover a missing bar — it invents one.** This bullet previously
  claimed the opposite, on the strength of `2026-08-12 -> 2026-08-13` returning nothing while
  `2026-08-05 -> 2026-08-13` returned a row. That row was the phantom described below, not the
  missing bar, and acting on it is precisely how the corruption gets written.
  Measured properly on 2026-08-14, once STX40.JO's 08-12 bar had actually been published:

  | query | rows returned |
  |---|---|
  | narrow `08-11 -> 08-12` | 08-11 @ 10857 |
  | narrow `08-12 -> 08-13` | 08-12 @ 10770 |
  | narrow `08-13 -> 08-14` | *(empty)* |
  | wide `08-05 -> 08-13` (ends before today) | 08-05, 08-06, 08-07, 08-11, 08-12 |
  | wide `08-05 -> 08-14` (ends **today**) | …the same, **plus 08-13 with a NaN close** |

  Narrow and wide agree on every genuinely published date. The only row the wide window adds
  is the phantom, and it appears only when the window reaches into a live session. So a
  one-day fetch returning nothing means the vendor has nothing: re-fetch on a later day,
  never on a broader range.

**The last row of a yfinance window can carry the wrong date.** When a ticker is genuinely
missing a session, the in-progress bar can slide into the empty slot and be stamped with the
missing date. Reproduced on STX40.JO, which has no 08-12 bar:

| query | last row | open | close |
|---|---|---|---|
| `2026-08-10 -> 2026-08-13` | **2026-08-12** | 10755 | NaN |
| `2026-08-10 -> 2026-08-14` | **2026-08-13** | 10755 | 10630 |

Same bar, two different dates — the later window reveals it as 08-13's live session. Had the
close been populated at fetch time, backfilling 08-12 would have written **today's price
under yesterday's date**: silent corruption, in the benchmark, in the column the CAPM marts
divide by. What prevented it is the `dropna(subset=["close"])` in `data/ingest.py` — the
in-progress bar had no close yet. That drop is load-bearing, not hygiene; don't "tidy" it
into a fillna. Tickers *without* a gap are unaffected (ABG/NPN/SOL returned identical 08-12
closes in both windows), which is what makes this easy to miss: it only bites the instrument
already having a bad day.

Practical rule: **do not backfill a window whose end falls on a session still trading.** Wait
for that session to close. Do not reach for a wider range instead — widening is what produces
the phantom, and it recovers nothing that a one-day window would not already have returned.
The end here is the request's, which is the window's last date plus one day, so while today
trades a window ending yesterday is exposed too. Since 2026-10-27 `quantpulse backfill` keeps
to this for each market: without `--end` it stops at the newest session it can fetch safely,
and it refuses an `--end` whose request would reach a session that has not closed.

**A day the market was closed can be answered with the session before it.** On 2026-11-04, when
the JSE did not trade, one-day requests returned rows that landed on 11-03, and the same request a
day later returned nothing ([incident 40](development-history.md#incident-log-root-causes-worth-remembering)).
Since 2026-11-05 `fetch_daily_bars` drops any row stamped outside its request and names the tickers
in the log. If nothing is left it raises `NoBarsReturned`, as it does for any day with no bars.

Whatever the cause, the gap is left as a gap. Carrying the previous close forward or
interpolating would fabricate the observation the CAPM decomposition divides by, and a
made-up denominator quietly undermines the one number that exists to be an honest read. One
absent day against 2,000+ is a rounding error in the regression; a fabricated one is a lie
of unknown size. A gap that persists for more than a few sessions *after* a re-fetch is the
one worth investigating as a vendor-reliability problem — not patching at this layer.
