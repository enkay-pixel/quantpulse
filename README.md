# QuantPulse

[![CI](https://github.com/enkay-pixel/quantpulse/actions/workflows/ci.yml/badge.svg)](https://github.com/enkay-pixel/quantpulse/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![React 19](https://img.shields.io/badge/react-19-61DAFB?logo=react&logoColor=black)](web/package.json)

A local-first MLOps platform for a **self-adapting ML investing model**, running **seven markets**
side by side: New York, Johannesburg and London, and since October 2026 Frankfurt, Paris, Zurich
and Amsterdam. Fully free, fully open-source, runs on one machine via Docker:
automated per-market data pipelines, scheduled retraining with champion/challenger promotion, drift
monitoring, a serving API, and a live dashboard with a market switcher.

> **Disclaimer**: educational engineering project. Nothing here is investment advice, and the
model's signals are research output in a sandbox — not trade recommendations.

## The live record

The only numbers here worth judging. Each market's live phase starts at its first champion
promotion; everything before that is an in-sample replay, kept separate on purpose. The table
covers the two markets with more than 100 live sessions. London (47 sessions), Zurich (41) and
Frankfurt (37) are now past the 20-session floor under which ratios are withheld, and none of the
three has an alpha past |t| = 2. Paris and Amsterdam have no champion yet, because no candidate of
theirs has cleared the gate.

| | NYSE (XNYS) | JSE (XJSE) |
|---|---|---|
| Live sessions | 110 (2026-07-20 to 2026-12-22) | 105 (2026-07-23 to 2026-12-22) |
| Total return | **+2.11%** | **−9.42%** |
| Sharpe | **+0.37** | **−3.22** |
| Max drawdown | −11.58% | −10.16% |
| Alpha (annualized) | +5.0% ± 19.1% | −27.9% ± 10.5% |
| Alpha t-statistic | **+0.26** | **−2.66** |
| Information ratio | +0.47 | −1.77 |
| Beta / R² | 0.60 / 0.434 | 0.15 / 0.149 |
| Win rate | 53.6% | 41.9% |

**The NYSE has produced no result yet, and the JSE's is a loss.** After five months live the NYSE
book is up 2.1%, and its alpha's standard error is almost four times the estimate: t of +0.26,
against the ~2 that would separate it from noise. The JSE book is down 9.4%, and its alpha, at t of
−2.66, is past that mark and negative: the market does not explain the loss. That is one of the
two conditions that reopen the decision to keep running the JSE model
([configs/decisions.yaml](configs/decisions.yaml)). The champion's own forward skill there is about
zero ([scored against momentum](docs/findings/champion-vs-momentum.md)).

The annualized figures scale five months up to a year. They are not a rate anything has sustained,
and an alpha inside its own error band does not even settle its sign.

Both books hold equal money long and short, but they still move with the market, the NYSE's most:
its beta of 0.60 means it tends to move 0.6% when the index moves 1%, and the market explains 43% of
its ups and downs. Equal money is not equal exposure, because the stocks a book buys can swing more
with the market than the ones it shorts. Alpha is what is left once that part is taken out. The
information ratio compares the book with the index without taking it out, so the two can disagree.

**Correction, 2026-12-24.** Earlier versions of this table paired each day's book return with the
index's return of the day before. That put both betas near zero, and this page wrongly read them as
proof that the books do not move with the market
([incident 42](docs/development-history.md#incident-log-root-causes-worth-remembering)).

Ratios stay withheld below 20 sessions, because a handful of days annualizes into a
confident-looking number that is pure noise. The floor is necessary and not sufficient, which is
what the standard error is for: clearing 20 days does not make an estimate mean anything, and on
the NYSE 110 still do not.

The replay figures below are in-sample throughout. They describe a fit, not a forecast.

**Full documentation: [docs/](docs/README.md)** — roadmap, runbook, architecture,
the incident log, and the ADRs.

![QuantPulse dashboard](docs/assets/dashboard.png)

<details>
<summary><b>More screenshots</b> — Evidence, Options, Positioning, Fundamentals, Brief,
Model &amp; Book, and Research tabs</summary>

## Evidence — does the model actually have skill?

![Evidence tab](docs/assets/evidence-tab.png)

The CAPM decomposition is what makes the record readable. The book holds equal money long and
short, and **beta measures how much market exposure is left**; alpha is what the book earned beyond
it, which its raw return beside SPY's cannot show. The screenshots (taken 2026-10-28) show the live
phase — 70 sessions out of sample on the NYSE — where alpha's error band still spans zero, and the
panel says so rather than leaving the headline number to speak. Their beta, alpha and information
ratio, here and on the JSE below, predate the correction of 2026-12-24; the table at the top of
this page has the corrected figures for both markets.

Below it, the two-book panel shows what rebalancing frequency actually costs, then signal
quintiles slope the right way (Q1 highest → Q5 lowest: real ranking skill, modest in size)
alongside drawdown and rolling Sharpe.

## Options — implied volatility, Greeks, and a hypothetical expression of the signal

![Options tab](docs/assets/options-tab.png)

The volatility smile is built from **out-of-the-money contracts with open interest only** —
deep in-the-money options barely trade, so their quoted IV is stale noise that would
otherwise spike both wings past 150%. The right-hand card translates the model's
directional view into a defined-risk spread, clearly labelled as illustration, never advice.
At the bottom, implied volatility runs beside the volatility that then arrived over the next 21
sessions — the [forward variance risk premium](docs/findings/forward-variance-risk-premium.md),
which a day joins only once its window has closed.

Below that is the **paper options book** ([ADR 0008](docs/adr/0008-options-book-the-signal-as-spreads.md)).
It takes the model's monthly picks and holds them through limited-risk option spreads instead of
shares: bull call spreads on the favoured stocks, bear put spreads on the rest. Fills are
pessimistic, buying at the ask and selling at the bid, and only on quotes a trader could deal at.
It sits beside the share book holding the same names over the same month. Its replay so far is
one closed month, +1.0% against +2.0% as shares. That is far too little to tell the two apart,
and the page says so.

## Positioning — where a squeeze would have fuel

![Positioning tab](docs/assets/positioning-tab.png)

The research branch's first page ([ADR 0007](docs/adr/0007-research-branch-evidence-not-instructions.md)),
built on the two mechanics behind GameStop in January 2021. For each name with option chains it
shows the short interest, meaning shares sold short and not yet bought back. Beside that is the
stock dealers would have to buy per 1% rise if they had sold every listed call. On 2026-10-16 the
most-shorted of the 40 stocks was ADBE, at 5.1% of its float; GameStop's was above 100% then. The
strike chart shows where a name's hedging exposure sits against its price. Below that, for every
market, is **attention**: each stock's daily Wikipedia views against its usual level. That is the
one research measure the markets outside New York have free. GameStop's reached 42× its usual on
28 January 2021, but only 2.1× on the 22nd, when its price had already tripled.

Between them, for US stocks, is **ownership** from the filings US law requires: insiders' trades
in their own company's stock (Form 4) and every holder over 5% (Schedules 13D and 13G). Only
open-market trades count as buying or selling, and each stake is shown with its share class, so
Warren Buffett's 38.2% of Berkshire's Class A does not read as a stake in the Class B shares
tracked here. The newest finding is on the page: GameStop's chief executive bought about $100M of
its stock between September and mid-October 2026. The last section lists the **research
watchlist**, names followed beyond the model's universe with the reason for each, starting with
GameStop and AMC; they appear in every table above with a watchlist tag and never feed the model.
The page measures fuel, attention and ownership, not timing, and it assesses the evidence rather
than advising on it.

## Fundamentals — how the businesses are doing

![Fundamentals tab](docs/assets/fundamentals-tab.png)

Each US company's last twelve reported months, from the figures it files with the SEC: revenue
and its growth, operating and cash margins, price to earnings and debt to equity. Twelve months is
the last fiscal year plus this year so far, less the same months a year earlier, and every ratio
divides figures over the same months. Where a figure cannot be trusted it is left empty rather
than shown: market value for a company with several share classes and no current count for all
of them, debt to equity against negative equity, and Exxon, whose annual figures are not in the
SEC's tagged data. How each of those was found is in
[ADR 0007](docs/adr/0007-research-branch-evidence-not-instructions.md).

## Brief — one page per stock, to take to an advisor

![Brief tab](docs/assets/brief-tab.png)

Everything above, set out for one stock: the evidence, the points that lean each way, the risks,
questions only an advisor who knows you can answer, and what the page cannot know. Each sentence
comes from a fixed rule over the numbers, and a test fails if any sentence the brief can produce
tells the reader to buy, sell or hold. GameStop's, shown here, has insiders' buying in its favour
and falling revenue against it. It prints on its own, and `?brief=GME` links straight to it.

## Model &amp; Book — every champion/challenger decision, and the current paper positions

![Model and book tab](docs/assets/model-book-tab.png)

## Research — what has been measured, and what would change a decision

![Research tab](docs/assets/research-tab.png)

Every investigation's question and outcome, read from the [findings index](docs/findings/README.md)
itself, withdrawn claims included. Beside them, each **standing decision** with the conditions
named in advance that would reopen it — so many live sessions, a Sharpe turning negative, a
promotion — evaluated on the current record by the same code as the weekday job that notifies
when one fires.

## The JSE — the same evidence layer, a different market

![JSE Evidence tab](docs/assets/jse-evidence.png)

Switching to XJSE re-scopes everything: **beta is measured against STX40.JO** (not SPY —
comparing a JSE book to the S&P would measure the rand, not the strategy), the Options tab
is gone (no free JSE chain data), and the numbers are the JSE champion's. Even its
in-sample replay shows no alpha to speak of, +0.5% a year (t 0.15) with an information ratio of
−0.28, and live, over 105 sessions to 2026-12-22, its alpha is −27.9% ± 10.5% a year.

There is a sharper caveat than that. `quantpulse baseline` scores every champion against
simple rules on the same holdout, and on the JSE **a plain 63-day momentum rule beats the
champion on every metric** — higher IC, higher Sharpe, half the drawdown, with no parameters
and no fitting. So these JSE figures may be measuring momentum rather than the model, and
[scored forward](docs/findings/champion-vs-momentum.md) the champion shows no skill of its own. On the
NYSE the champion wins decisively against the same baselines. That comparison is now a gate:
no model is promoted on either market without beating the rule first.

</details>

## What it does

```mermaid
flowchart LR
    subgraph Dagster["Dagster (daily & weekly schedules)"]
        A[Ingest daily bars\nyfinance] --> B[Feature\nengineering]
        B --> C[Score with\nchampion model]
        B --> T[Weekly retrain\nOptuna + purged CV]
        T --> E{Beats champion\non holdout backtest?}
        E -- yes --> P[Promote to\n'@champion']
        D[Drift monitor\nEvidently] -- drift detected --> T
    end
    A --> PG[(Postgres)]
    C --> PG
    P --> MLF[MLflow registry]
    PG --> API[FastAPI]
    MLF --> API
    API --> WEB[React dashboard]
```

- **Seven markets, one platform** — New York, Johannesburg, London, Frankfurt, Paris, Zurich and
  Amsterdam run side by side. `exchange` is a first-class dimension: per-market calendars and
  post-close schedules (in each market's timezone), cross-sectional features ranked *within* a
  market, one champion per market, and a dashboard market menu. Cross-sectional ranking that mixed
  Naspers with Apple would be noise, so it never does.
- **Ingestion** — daily OHLCV bars for a configurable multi-market universe
  ([configs/universe.yaml](configs/universe.yaml)), with retries, rate-limit respect, vendor
  unit-glitch repair (Yahoo occasionally reports JSE prices in Rand not cents), and data-quality
  checks as Dagster asset checks.
- **Self-adapting model** — LightGBM forward-return model per market, retrained weekly *and*
  whenever feature drift is detected; a challenger only replaces the champion if it wins on an
  out-of-sample backtest, and a first champion must clear a Sharpe floor (no champion beats a model
  that lost money out-of-sample).
- **Transforms** — a dbt project ([transform/](transform/)) builds staging views and analytics marts
  (daily returns, signal-quintile performance, portfolio drawdown, CAPM decomposition) per market
  with dbt tests, integrated into the Dagster asset graph via `dagster-dbt`. Small-sample ratios are
  nulled at source, so no consumer sees an annualized Sharpe off three days.
- **Options analytics** — daily live option-chain snapshots (free via yfinance) enriched with
  Black-Scholes Greeks, surfaced as an implied-volatility smile/skew, put/call ratio, and a chain
  browser. Because no free *historical* chain data exists, the pipeline **builds its own options
  history forward** from the first run. A clearly-disclaimered panel also illustrates how the
  model's directional view *would* translate into a defined-risk spread — an illustration, never
  advice.
- **Research branch, kept apart from the model** — short interest, option hedging, Wikipedia
  attention, insider trades and 5% stakes, company fundamentals and a research watchlist, all from
  free sources, set out per stock in a printable advisor brief
  ([ADR 0007](docs/adr/0007-research-branch-evidence-not-instructions.md)). None of it is a model
  input, and every page assesses rather than advises.
- **Measured honestly** — a CAPM decomposition splits the return into the part that is just the
  market moving (beta) and the part that isn't (alpha), reported alongside the information ratio,
  because a raw return beside SPY's cannot judge a book that holds equal money long and short, and
  beta shows how much market exposure is left in it. The
  dashboard writes the verdict out in plain English — including when alpha and the information ratio
  point opposite ways, rather than quoting whichever one flatters, and it labels in-sample figures
  as a description of the fit rather than evidence of skill.
- **Fails loudly, catches up by itself** — a run-failure sensor logs every failure (served at
  `/alerts`, plus a desktop notification) and a catch-up sensor re-requests any trading day the
  schedule slept through, and fills the tickers a partial day is missing, so a laptop that sleeps
  doesn't silently cost you irreplaceable history.
- **Honest cost modelling** — the backtest charges commission, slippage, and an annualized
  short-borrow fee against *measured* position churn, and `quantpulse sensitivity` sweeps both to
  report a *range* of outcomes plus the breakeven trading cost, rather than a single flattering
  number.
- **Three books, one variable each** — the same predictions run as three portfolios (*books*), each
  changing exactly one thing from a shared baseline so the difference is attributable: `daily`
  (baseline), `horizon` (held 21 days — isolates trading cost, and **85% of the 6.6-point gap on
  NYSE is cost, not better picks**), and `long_only` (no short leg — isolates what the short
  contributes, and is executable where scrip lending is thin). Compare each to the baseline, never
  to each other.
- **Evidence, not vibes** — the dashboard separates the in-sample replay from the **live
  out-of-sample track record**, benchmarks each market against its own index (SPY / STX40.JO),
  charts signal-quintile forward returns and rolling risk, and shows every champion/challenger
  decision — including reversals — the self-adapting loop ever made.
- **Serving** — FastAPI exposes predictions, portfolio equity curve, model metadata, and drift status.
- **Dashboard** — React app with templated charts that refresh from the API.

## Quickstart

```bash
cp .env.example .env          # adjust if you like
make up                       # start the Docker stack
make install                  # build .venv from uv.lock, as CI does
make test                     # run unit tests
```

### First run (seed the platform)

On a fresh database, one command migrates the schema, syncs the universe, backfills
history, computes features, trains + promotes the first champion, and scores the
signal trail for the dashboard:

```bash
make bootstrap
```

From then on the Dagster schedules keep everything current whenever the stack is up: each
market ingests after its own close in its own timezone, processing runs once after the
latest close, and retraining runs weekly plus on detected drift. The dashboard's
pre-champion equity history is an **in-sample replay** to seed the charts — the live track
record accrues from the first scheduled runs onward. Switch markets on the dashboard with
the market menu (also in the URL: `?market=XJSE`).

| UI | URL |
|---|---|
| Dagster | <http://localhost:3000> |
| MLflow | <http://localhost:5001> (5000 is taken by macOS AirPlay) |
| API docs | <http://localhost:8000/docs> |
| Dashboard | <http://localhost:8080> |

Postgres is exposed on `localhost:5432` (DBeaver-friendly; credentials in your `.env`).

## Project status

- [x] M0 — Project scaffold, tooling, CI
- [x] M1 — Data platform (schema, ingestion, quality checks)
- [x] M2 — ML core (features, purged CV, training, backtest, promotion)
- [x] M3 — Dagster orchestration + full Docker stack
- [x] M4 — Serving API
- [x] M5 — React dashboard
- [x] M6 — Docs polish & first release
- [x] M7 — dbt transform layer (staging + marts, tests in CI, dagster-dbt lineage)
- [x] M8 — Evidence dashboard (live vs replay track record, SPY benchmark, quintile & risk charts,
  model audit trail)
- [x] M9 — Options layer (chain snapshots + Greeks, IV surface & put/call marts, Options tab,
  hypothetical signal→spread translation)
- [x] M10 — Rigor & reliability (CAPM alpha/beta, failure alerts, missed-day catch-up)
- [x] M11 — Multi-market (exchange as a first-class dimension, JSE added, market switcher, three
  paper books, resource-headroom check)

## Development

```bash
make fmt        # format + autofix
make lint       # CI-style checks
make type       # mypy
make test-all   # includes integration tests (needs `make up`)
make hooks      # install pre-commit hooks (format, lint, gitleaks secret scan)
```

Current state, honest performance, and what's next: [docs/roadmap.md](docs/roadmap.md).
Design decisions are recorded in [docs/adr/](docs/adr/). Architecture details in
[docs/architecture.md](docs/architecture.md); operational how-tos in
[docs/runbook.md](docs/runbook.md); the full build narrative and incident log in
[docs/development-history.md](docs/development-history.md).

## License

MIT
