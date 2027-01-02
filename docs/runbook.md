# Runbook

**In short:** How to start, stop and check the system, and what to do when something breaks, written
as commands to run.

## Daily operation

```bash
make up      # start everything (idempotent); schedules run while the stack is up
make ps      # health overview
make logs    # tail logs
make down    # stop everything; data survives in Docker volumes
```

The stack is designed to be **spun up when you want it working in the background** and shut down
when you don't — schedules catch up via Dagster backfills/partitions when the stack was off.

## When the laptop can be off

The stack only works while the laptop is on and logged in. Almost everything it misses
catches up by itself once it is back (see
[missed-day catch-up](#failure-alerts--missed-day-catch-up)), but the options snapshot is
lost for good if it is missed entirely. Keeping to these windows runs everything on schedule.

### Keep it on (SAST)

| day | keep on | free to switch off |
|---|---|---|
| Mon–Fri | 19:00 → 08:00 the next morning | 08:00–19:00 |
| Saturday | 14:30–15:30 | 08:00–14:30, and from 15:30 |
| Sunday | — | all day |

Saturday evening through Monday 19:00 carries no data work, because no market trades.
Staying on until about 09:30 on weekdays also catches the morning check reports (08:00–09:15);
switching off at 08:00 skips them, which loses nothing but the report.

### What runs in those windows

Durations measured 2026-09-19 over the preceding nine days; the European ingests, processing and
research re-measured on the first nights with seven markets (2026-10-27/28).

| time (SAST) | what | duration | if the laptop is off |
|---|---|---|---|
| 19:30 Mon–Fri | JSE ingest | seconds | recovered by the catch-up sensor |
| 20:30 Mon–Fri | London ingest (21:30 from late October to late March) | seconds | recovered by the catch-up sensor |
| 20:30 Mon–Fri | Frankfurt, Paris, Zurich and Amsterdam ingests (21:30 from late October to late March) | 17–25 s each; they queue one at a time behind London, and all five were done by 21:32 on 2026-10-27 | recovered by the catch-up sensor |
| ~22:10–22:35 Mon–Fri | options snapshot | 3–11 min | **recoverable only until 06:00** |
| 23:30 Mon–Fri | research watchlist: bars and chains | under a minute | that evening's watchlist chains are not captured; bars catch up the next evening |
| 00:30 Tue–Sat | NYSE ingest | seconds | recovered by the catch-up sensor |
| 01:00 Tue–Sat | processing | about 6.5 min with seven markets (3–4 with three) | recovered by the catch-up sensor |
| 07:00 daily | backup | about a minute | skipped for that day |
| 13:00 Mon–Fri | research: short interest, attention, ownership filings, fundamentals | about 3 min with seven markets (under a minute with three) | caught up by the next run, which fetches whatever it has not stored |
| 15:00 Saturday | retrain | 2.7 min with seven markets (2026-10-31; 1.4 with three) | re-run on return, unless killed mid-run |

The launchd checks in [Host agents](#host-agents-launchd) are reports: a skipped one loses
nothing but that report. Scheduled jobs whose time passes while the Mac is **asleep** run on
wake; ones that pass while it is **shut down** are skipped outright.

### The one job you cannot get back

The options snapshot captures live chains, so only today's can be taken. The repair sensor
captures it whenever the stack is up between the NYSE close and 06:00 SAST (see
[options snapshots](#options-snapshots-run-them-after-the-close)). If the laptop has to be off
for an evening, have it on for about an hour before 06:00 — long enough for the sensor's
30-minute tick and the capture itself — and nothing is lost.

A macOS update is the quiet way to lose it. Installing one reboots to the login screen, and Docker
Desktop waits for login, so the stack stays down until someone logs in. Two of the five holes fell
on a night macOS updated (2026-10-08 and 2026-11-02). Install updates by hand during the day, with
System Settings → General → Software Update → Automatic Updates → "Install macOS updates" off.

A processing run that starts after the window still does the rest of its work: `option_chains`
records an alert saying no chains were captured, and dbt builds the marts without them
([incident 39](development-history.md#incident-log-root-causes-worth-remembering)).

The night after a NYSE holiday the 02:00 run still runs for the markets that traded, and there is
no session to capture. `option_chains` then finishes without an alert, noting the day was not a
NYSE session, provided the session before it was captured in full. If that snapshot is missing or
thin, the alert stands, since that evening is the hole. Until 2026-11-29 the holiday itself raised
the alert, first on Thanksgiving (Friday 2026-11-27 02:00 SAST).

### When US daylight saving changes

The New York-timed jobs move an hour later in SAST from the first Sunday of November, when US
daylight saving ends, and back again from the second Sunday of March. South Africa does not
change its clocks, so the launchd jobs stay put.

| from November to March | time (SAST) |
|---|---|
| Saturday keep-on window | **15:30–16:30** |
| options snapshot, and its deadline | about 23:10, recoverable until 07:00 |
| NYSE ingest, processing | 01:30, 02:00 |

Only the Saturday window changes in practice: everything else still falls inside 19:00–08:00.

### When UK summer time changes

London ingests at 19:30 London time, which is 20:30 SAST during British Summer Time and 21:30 SAST
from the last Sunday of October to the last Sunday of March. Both fall inside the weekday
keep-on window, so no window changes.

### Shutting down

Both of these are safe in a free window:

- **Clean stop:** `make down`, shut down, then `make up` after logging back in. `make down`
  removes the containers, so **the stack does not come back by itself** — `make up` is what
  restarts it.
- **Plain shutdown** from the Apple menu. The containers restart on their own once Docker is
  running, because their restart policy is `unless-stopped`, and `run_monitoring` reaps a run
  cut off mid-flight (see [after stopping Docker mid-run](#after-stopping-docker-mid-run)).
  This relies on Docker starting at login.

Either way, nothing starts until you log in. Avoid switching off while a run is in progress —
above all the retrain, which has no data-driven catch-up: a run killed partway is not a missed
schedule tick, so it is not replayed.

**One-time check:** Docker Desktop → Settings → General → *Start Docker Desktop when you sign
in to your computer*. A plain shutdown brings the stack back only if this is on. Docker coming
back after an update restart does not prove it — macOS reopens apps that were running before an
update restart, which a normal shutdown does not guarantee.

## Connecting DBeaver

Create a **PostgreSQL** connection with exactly these settings (values come from your `.env`):

| Field | Value |
|---|---|
| Host | `localhost` |
| Port | `5432` |
| **Database** | `market` ← DBeaver defaults this field to `postgres`; change it or you'll see empty/unrelated schemas |
| Username | `POSTGRES_USER` from `.env` (default `quantpulse`) |
| Password | `POSTGRES_PASSWORD` from `.env` |

Tick **"Show all databases"** on the PostgreSQL tab of the connection dialog to browse all three
databases from one connection. Tables live under *database ▸ Schemas ▸ public ▸ Tables*.

### What lives where

| Database | Contents |
|---|---|
| `market` | The platform's data: `prices`, `features`, `predictions`, `portfolio_snapshots`, `model_runs`, `drift_metrics`, `universe` |
| `mlflow` | MLflow's backend store — model registry metadata is in `registered_models`, `model_versions`, `registered_model_aliases` (the `champion` alias lives here), run metrics in `metrics`/`params` |
| `dagster` | Dagster's run/event storage (internals; rarely useful to browse) |

The trained model **files** (pickled LightGBM boosters) are not in Postgres — they're artifacts in
the `mlflow-artifacts` Docker volume, browsable through the MLflow UI (<http://localhost:5001> →
Model training → Models) which links each version to its artifacts and metrics.

## Resetting state

| What | How |
|---|---|
| Wipe all data (prices, runs, models) | `docker compose down -v` (deletes volumes) then `make up` |
| Re-run a slice of ingestion | Dagster UI → Assets → `raw_prices` → Materialize with a partition range (backfill) |
| Force a retrain | Dagster UI → Jobs → training job → Launch run |

## Options snapshots: run them after the close

Yahoo's implied-volatility field is only trustworthy when the market has been trading.
Measured on the same universe: a snapshot taken after the close averaged **33% ATM IV**
(range 11–52%, realistic), while one taken pre-market at ~3:30am ET averaged **2.1%**
(range 1.6–6.3%, junk — stale contracts with no recent trades). The scheduled pipeline
runs post-close, which is correct; avoid drawing conclusions from ad-hoc overnight runs.
Because the grain includes `snapshot_date`, a later same-day run simply overwrites the
bad rows.

A full 50-ticker snapshot takes ~10 minutes (500 network calls). It commits per ticker,
so interrupting it is safe and it can simply be re-run.

## Failure alerts & missed-day catch-up

Two sensors keep the pipeline honest without any paid service:

- **`pipeline_failure_alert`** — a Dagster run-failure sensor records every failure in the
  `pipeline_alerts` table (surfaced at `GET /alerts`, capped at the newest 200) and fires a
  macOS desktop notification when running outside a container. Without it a broken evening
  run is only noticed days later via stale dates on the dashboard. It records alerts from
  the daemon while the API serves them from another container, which is why the log lives
  in Postgres and not a file — see incident 25.
- **`missed_partition_catchup_sensor`** — every 30 minutes it compares each market's
  expected sessions over the last 30 days against actual price coverage and requests the
  missing daily partitions (max 3 per tick so a long sleep can't stampede the queue). A
  session counts as ingested only above 80% universe coverage, so a partially-written day
  is retried rather than treated as done. Today only joins the expected window once its
  scheduled ingest time is past (the exchange date flips at midnight, hours before
  trading), and retries are budgeted from Dagster's run history with attempt-numbered
  run_keys — max 3 runs that actually reached the feed per session, never a reused key.
  A session that landed but is missing particular tickers is retried too, fill-only — just
  those tickers, nothing stored is rewritten — until a training run has used it. A run has
  used a session when that session's bars were stored before the run was created; until
  2026-10-24 it went by the run's local date, which blocked London's 2026-10-22 retry (see
  [partial cross-sections](findings/partial-cross-sections.md)). Nothing is requested for
  yesterday while today's session is trading. See the
  [data dictionary](data-dictionary.md) for why each bound is there.
- **`late_bars_rescore_sensor`** — every 30 minutes it looks for bars that landed after their
  session was scored, which processing never revisits. It runs `rescore_job`, which holds
  features and predictions and nothing else, so the newest-date re-score fills those names. It
  does so only while the session is still the market's newest and before its book row exists,
  at most three times a session. Either way, `quantpulse status` names every listing that had a
  bar and wasn't scored. The `predictions_cover_priced_listings` check fails when there is more
  than one, or when fewer than 80% were scored. Its count leaves out the stocks that a missing day
  1, 5, 21 or 63 sessions earlier made unscorable, and lists them under `unscored_after_gap`: there
  is nothing to repair for those ([spec](specs/unscored-after-gap.md)).

Check both from the Dagster UI (Automation → Sensors) or `GET /alerts`.

**A market closed on a day the calendar does not know.** exchange_calendars knows the holidays a
rule can compute and the one-offs someone has added, and South Africa declares its one-offs by
proclamation. If no ticker in a market has a bar for a session, the vendor still has nothing on a
later day, and the next session arrives as usual, check whether a holiday was declared. If one was,
add the date to that market's `closures` in `data/calendar.py` and redeploy `dagster-daemon`,
`dagster-webserver` and `api`. Until then catch-up retries it three times a day for thirty days, and
each attempt fails and raises an alert. Five JSE days are listed as of 2026-11-05
([incident 40](development-history.md#incident-log-root-causes-worth-remembering)).

**A ticker that stopped trading.** The same shape for a single name: it is missing from every
session after a date, catch-up retries it fill-only three times a day and finds nothing, and the
market's other names arrive as usual. A vendor gap is a "not yet" until a later re-fetch, so
confirm the delisting with the exchange or the company first. Then add the ticker under
`delisted:` at the end of `configs/universe.yaml` with its last session, and sync from the main
checkout:

```bash
.venv/bin/quantpulse sync-universe
```

Leave the ticker in its market's list. Taking it out marks it inactive, and the feature loader
reads active tickers only, so its market's models would lose its whole history. Listed under
`delisted:`, it keeps that history, and from the next sensor tick ingest, catch-up, coverage and
the completeness check stop expecting a bar from it after its last session. OCI.AS was the first,
after its last Amsterdam session on 2026-11-26 (see the
[data dictionary](data-dictionary.md)).

Note: yfinance returns a *partial* bar for the current session during market hours, so an
intraday ingest stores a mid-session price. The scheduled post-close run upserts the true
close over it — self-healing, no action needed.

## Backups

```bash
make backup                 # -> ~/quantpulse-backups/market-YYYY-MM-DD.sql.gz
```

Most of `market` is rebuildable — prices re-download, features recompute, models retrain.
Two things are not, and they are why backups exist: **`option_quotes`** (live-only chains;
a day not captured is gone permanently) and the **live record** in `portfolio_snapshots` /
`predictions` (recreating it would mean re-scoring history with today's champion — the
retroactive rewrite the promotion gate exists to prevent). The whole database is dumped
regardless, and a single-file restore beats reasoning about foreign-key order at the moment
you need it. On 2026-10-17 a dump was 186 MB gzipped, growing about 2.5 MB a day with the
option chains, so the 14 kept take about 2.6 GB.

Runs daily at 07:00 via launchd, after every overnight job — the option-capture window
runs until ~06:00, so an earlier backup would routinely miss the irreplaceable table.
Keeps 14 days. Dumps are written to `.partial` and verified with `gzip -t` before being
renamed, so an interrupted dump never sits there looking valid.

To restore into a running stack:

```bash
gzcat ~/quantpulse-backups/market-YYYY-MM-DD.sql.gz | docker exec -i quantpulse-postgres psql -U quantpulse -d market
```

## When a build fails with `DeadlineExceeded`

BuildKit routes registry metadata through Docker Desktop's proxy
(`http.docker.internal:3128`), and that path stalls while everything else works — `curl` to
the registry answers in under a second and running containers reach it fine.

```bash
docker pull ghcr.io/astral-sh/uv:0.11.29   # the FROM images, from docker/*.Dockerfile
docker pull python:3.12-slim
docker compose build <service>
```

With the base images local, metadata resolves without the proxy and the build runs. Restarting
Docker Desktop is *not* a reliable fix — it appeared to work once and did nothing the next
time — and `DOCKER_BUILDKIT=0` hangs on the same lookup.

Always read the build output. A build piped to `/dev/null` fails indistinguishably from a
cache hit, and the stale image keeps serving. Confirm the change actually shipped:

```bash
docker compose exec -T api grep -c "some_new_symbol" /app/src/quantpulse/api/routes.py
```

## Host agents (launchd)

This repo schedules nine jobs on the dev machine. Each keeps only its *schedule* in
`~/Library/LaunchAgents/com.quantpulse.*.plist`; the logic lives in `scripts/` or the
Makefile, so changing behaviour is a code change with a diff. All log to
`~/Library/Logs/quantpulse-*.log`.

| Agent | When | Does |
|---|---|---|
| `backup` | 07:00 daily | Dumps `market`, keeps 14 |
| `jse-close` | 19:47 weekdays | Checks today's JSE session landed, after the 19:30 ingest; reports any of the last five sessions in either market that is missing tickers or a benchmark bar |
| `daily-pipeline` | 08:00 Tue–Sat | Reports whether last night's run reached predictions on **every** market, and which champion scored. A market that has never had a champion is reported as awaiting one, not as stalled (since 2026-10-30), and its prices are still checked. Tue–Sat rather than Mon–Fri because the 19:00 New York process job lands at 01:00 local the next day |
| `retrain-check` | Sat 17:37 | Reports the weekly retrain's outcome per market — decision, candidate IC, and the incumbent and baseline it had to beat |
| `shadow-forward` | Mon 20:37 | Scores the [shadow run](findings/shadow-run.md) forward and notifies when its verdict becomes readable, a week is lost, or the scorer fails |
| `decisions` | 08:20 Tue–Sat | Evaluates the standing decisions' reopen conditions in `configs/decisions.yaml` and notifies when one fires, reminding weekly until the decision is revisited |
| `readiness` | 21:45 weekdays | Warns if the stack is down or on battery, 15 min before the option window |
| `power` | every 2h | Warns only when sleep is disabled **and** on battery — the combination that runs the machine flat |
| `prune-cache` | Sun 03:00 | Reclaims Docker build cache above 10 GB (keeping the uv wheel cache) and removes superseded images |

`jse-close` exists for the failure the others cannot see. A session that never ingests is
loud; a session that ingests *almost* completely is silent — STX40.JO alone went missing on
2026-08-11, which is 1/29th of coverage and trips no threshold, while the CAPM marts
inner-join it and lost the whole day. Nobody noticed for two days. It reports rather than
repairs: the catch-up sensor already retries a missing benchmark on its own, and re-fetching
from a script is how a misdated bar gets written (see data-dictionary.md). It also stays
quiet before 19:30, since until the schedule has had its turn an absent session is not a
missed one — the same `ingest_overdue` distinction the sensor draws.

It reports any ticker missing from a recent session, not only the benchmark. The scheduled
ingest fetches only its own day, so until the catch-up sensor learned to fill missing tickers
a session that landed above the 80% floor was never retried: five of 29 JSE tickers and three
of 50 NYSE ones went missing that way on 2026-10-12. Each line now says what the sensor will
do — re-ingest a thin session, fill a partial one until the next retrain, or nothing, because
a retrain has already used it. The last kind is closed by hand, by re-materializing that
`raw_prices` partition once the vendor has the bar and the market has closed for the day.
**While the [shadow run](findings/shadow-run.md) is open** — until its verdict is read, around
the end of December 2026 — leave those alone. Its scorer refits each week from the stored data
and needs the refit to reproduce, so revising a session a past retrain's labels already used
makes that week unrecoverable.
There is no second price source to fall back on: the Stooq fallback was removed on 2026-10-13
([incident 37](development-history.md)), so a gap closes only when yfinance has the bar and the
partition is re-fetched.

`shadow-forward` has one job beyond reporting: the first run that finds a market's verdict
readable saves it to `~/quantpulse-experiments/shadow-run/<market>.verdict.txt`, and that
market is never scored again. The saved file *is* the reading — deleting it to get a fresh one
re-reads the rule on later data, which is what reading it once rules out. Until then the log
holds each week's health and progress and none of its scores. A lost week notifies when first
seen and then weekly while it stands, because two of them make the run not clean and the cause
has to be fixed while the window is still open. The fits run in a throwaway container off the
daemon's service definition — about half a minute per market per week, at most a few minutes
for the whole window — and never inside the live daemon. Once every market's verdict is saved
the job has nothing left to do and can be unloaded.

`make status` answers a check-in in one place: the stack, any scheduled job whose latest run
reports a problem, open PRs and alerts, and then `quantpulse status` — each market's freshness,
its last five sessions with any missing tickers and whether anything will fill them, the champion
and its streak, the shadow run's progress, the standing decisions, and the dates ahead. Read-only,
a few seconds. A job's latest run is the last group of log lines stamped within 20 minutes of each
other (`scripts/latest-run.awk`), so a diagnosis a job appends minutes later stays in the same run
as the problem it explains. The `decisions` job runs the same evaluation every weekday morning;
revisiting a decision means updating its entry in `configs/decisions.yaml` as well as the roadmap.

The checks notify but never act: bringing the stack up automatically would override a
deliberate `make down` before travel. Disable any of them with
`launchctl bootout gui/$(id -u)/com.quantpulse.<name>`.

## Rolling back a promotion

```bash
quantpulse demote --exchange XJSE --reason "loses to the momentum baseline" --dry-run
quantpulse demote --exchange XJSE --reason "loses to the momentum baseline"
```

Withdraws a version's promotion and moves `@champion` to the newest promotion with no later
demotion; if there is none, the alias is cleared and that market stands down rather than
serving a model judged unfit. `--reason` is required and lands in the audit row — a demotion
with no recorded cause makes the next incident harder to read. Always dry-run first: it
resolves the fallback and prints the plan without touching either record.

Two writable records are involved (MLflow's alias, Postgres' audit trail) and no transaction
spans them, so the order is deliberate: the audit row is written, the alias is moved, and only
then is the transaction committed. A registry failure rolls the row back and nothing moved.
The one unprotected window is a commit failing *after* the alias moved; that logs CRITICAL,
and `champion_registry_agrees` reports the disagreement until it is reconciled.

Demotion is manual on purpose. Deciding a champion should be withdrawn needs a judgement the
pipeline cannot make — the promotion gate prevents a bad model being *installed*, not a model
that has since been shown up.

**The newest session keeps the withdrawn version's scores.** Where two versions scored the same
stock on the same day, the highest number counts, and the order never looks at demotions
([spec](specs/model-version-order.md)). So if version 10 scored Friday and is withdrawn on
Saturday, Friday still shows version 10's scores after version 9 has scored it again. Version 9's
show from Monday.

## Replaying a market

```bash
quantpulse score --replay --exchange XPAR
```

Scores one market's whole feature history with its current champion. A market needs it once, after
its first champion is promoted: nightly scoring reaches back only 30 days for a market never scored
before, so without a replay its books start a month ago. Then materialize `portfolio_equity` and
the marts. This is step 3 of
[ADR 0005's onboarding](adr/0005-exchange-as-a-first-class-dimension.md).

- **Don't replay a market once a version other than its current champion has scored any of its
  days.** The replay adds the new version's scores to those days, and the highest version counts.
  The paper books switch to it on every one of them, and `fct_portfolio_daily` marks the days before
  its promotion `backfilled`, because that version did not exist then. The label is right, but the
  live record is gone from the books: only the older version's rows in `predictions` still hold it.
  This includes a first replay that comes after a second champion.
- **Always pass `--exchange`.** Without it, every market is replayed. `make bootstrap` ends that way,
  so it is for an empty database only.

To see which versions have scored a market, read its scores by version. More than one row, or one
that is not the champion's, means don't replay:

```sql
SELECT p.model_version, count(DISTINCT p.date) AS days, min(p.date), max(p.date)
FROM predictions p JOIN universe u ON u.ticker = p.ticker
WHERE u.exchange = 'XPAR'
GROUP BY p.model_version;
```

## Reclaiming Docker build cache and superseded images

```bash
make prune-cache
PRUNE_DRY_RUN=1 make prune-cache   # what it would remove, removing nothing
```

Repeated `make build` accumulates BuildKit layer cache without bound — 20 GB over ten days
of this project's rebuilds. This reclaims it once it passes 10 GB (`PRUNE_CEILING_GB`) while
**keeping the uv wheel cache** (`type=exec.cachemount`, ~1 GB): that cache is what lets a
rebuild resume downloads instead of restarting ~200 wheels, which is the difference between a
3-minute build and an all-night one on a bad connection. Below the ceiling it keeps the cache,
so builds stay warm.

**Superseded images go every week, whatever the cache's size.** `docker image prune` removes
only untagged images, so a base image the Dockerfiles have moved past keeps its tag for good.
On 2026-10-22 three old MLflow bases held 3.6 GB, and each MLflow bump adds about 1.2 GB. An
image is removed only if all of these hold:

- no container uses it, running or stopped;
- no Dockerfile, the compose file or the shellcheck pre-commit hook names it, by tag or by
  pinned digest;
- it is not tagged `:local`;
- it was created more than a week ago.

Removal is never forced, so Docker itself also refuses an image a container still uses. The
first dry run listed eight images, about 4 GB, and kept ten.

Experiment images are tagged `:local` and removed by hand once their study is written up. The
Kronos studies' `quantpulse-kronos:local` went that way on 2026-10-23; how to rebuild it is in
`~/quantpulse-experiments/kronos/README.md`.

Scheduled weekly on the dev machine via a launchd agent
(`~/Library/LaunchAgents/com.quantpulse.prune-cache.plist`, Sundays 03:00, logging to
`~/Library/Logs/quantpulse-prune-cache.log`). Only the *schedule* lives there — it invokes
this make target, so what gets pruned stays a code change. Disable with
`launchctl bootout gui/$(id -u)/com.quantpulse.prune-cache`.

The in-container `resource_report` deliberately cannot see any of this: it has no Docker
socket by design, and monitors database growth instead.

## Checking whether costs would kill the strategy

```bash
quantpulse sensitivity
```

Sweeps the backtest across round-trip trading cost and annualized short-borrow rate,
printing annual return / Sharpe / max drawdown per combination plus the breakeven
round-trip cost. Shorting is charged a borrow fee (default 1%/yr on the short leg) —
it was previously modeled as free.

Read the output with the caveat in [roadmap.md](roadmap.md): replay scoring covers the
champion's own training window, so the figures are largely in-sample.

## Comparing the paper books

```bash
curl -s localhost:8000/portfolio/books | jq
```

Three books run over the same predictions. `daily` is the baseline, and each of the others changes
one thing about it:

- `horizon` trades every 21 trading days instead of every day;
- `long_only` has no short side.

The comparison shows annualized return, Sharpe, drawdown, mean turnover and the annualized cost
drag for each. Rebuilt whenever `portfolio_equity` materializes; the dashboard continues to show
the `daily` book.

Each market's books are rebuilt on their own. If one fails, `GET /alerts` names the market, its
books keep their last rows, and the other markets and the marts still update; the step fails only
when no market's books were rebuilt. After fixing the cause, rebuild them by materializing
`portfolio_equity` and the marts, or wait for the next processing run: a rebuild recomputes every
day and overwrites it, so nothing is lost but the wait. It never removes a row, so a day it no
longer produces keeps its old one. The options book reads the `horizon` book, so its
cohorts wait with it ([incident 41](development-history.md#incident-log-root-causes-worth-remembering)).

If you add a book to `quantpulse.ml.portfolio.BOOKS`, change **exactly one** field from the `daily`
baseline and name it in `varies`. A unit test fails if any other field diverges, because a book
that differs in two ways cannot attribute its own results.

## Dates are exchange dates, not container dates

Containers run UTC; the market runs on New York time. Anything stamping a row with "today"
must use `quantpulse.data.calendar.market_today()`, never `dt.date.today()`.

Why it matters, and why it hides: under **EDT** the 19:00 ET jobs land at 23:00 UTC and
both clocks give the same date, so a naive `date.today()` looks correct all summer. Under
**EST** the same job lands at **00:00 UTC** — and every row it writes would be stamped with
*tomorrow's* date. At the November DST change the entire options history would quietly
shift by a day, in the one dataset that cannot be rebuilt.

A related artefact already exists: on 2026-07-22 a run interrupted by a Docker restart
crossed UTC midnight mid-snapshot, so 25 tickers holding **07-22 post-close** marks are
stamped `2026-07-23`. Their IV is healthy (median 0.366 against 0.370 for 07-22) — real
data, wrong label. The upsert key includes `snapshot_date`, so the next full 07-23 snapshot
overwrites them contract-for-contract; only contracts that expired in between linger. Left
alone deliberately rather than deleted: it is real market data, and the retention rule for
`option_quotes` is that it is irreplaceable.

## Options snapshot quality

The `option_snapshot_quality` asset check runs with `option_chains` and fails the
snapshot when ticker coverage is thin, median IV among *traded* contracts is implausible
(the pre-market staleness signature), no contracts carry open interest, or Greeks are
missing. Non-blocking — it flags rather than halts, since a partial snapshot is still
worth keeping. See it in the Dagster UI under the asset's checks.

`option_snapshot_repair_sensor` then re-runs a thin snapshot automatically, up to 3
times a day. **It only repairs today.** Option chains are live-only, so a day that ended
under-covered is a permanent hole in the dataset — re-running tomorrow would just
snapshot tomorrow. (This is not hypothetical: 2026-07-20 captured 5 of 50 tickers before
being interrupted, and those 45 are gone.) If you see a thin day, fix it *that day*.

## Container health and base images

Every service declares a health check that proves it works, not just that its process runs:
Postgres answers, the API and MLflow serve `/health`, the Dagster webserver serves `/server_info`,
the daemon's scheduler has a recent heartbeat (`dagster-daemon liveness-check`), and nginx
serves the dashboard. `make up` waits on all six, and Docker Desktop shows a failing one as
unhealthy. This exists because on 2026-10-17 the web container showed "Up" for minutes while
nginx sat stuck before starting, and only a set of blank README screenshots revealed it. A unit
test fails if a service is added without a check.

The Docker Hub base images (python, node, nginx) are pinned by tag and digest, so a rebuild of
the same tag upstream cannot change what is built; Dependabot proposes new digests monthly. A
python digest bump changes the image the weekly retrain runs in, usually by a patch release
(3.12.14 to 3.12.15 was waiting on 2026-10-17). Merge it like any dependency patch, but not in
the days before the shadow verdict is read. A minor-version bump (3.12 to 3.13) also moves the
Python CI tests on: `check_tool_pins.py` fails the pull request until the workflow's
`python-version` matches, and `--fix` writes it. CI names its Python because the runner's own is
nobody's choice: `ubuntu-latest` moved to Ubuntu 26.04 on 2026-10-28, whose python3 is 3.14, and
the locked dbt stack does not import there. The mlflow image is pinned by exact version only: a
digest beside its tag would make `check_tool_pins.py` check a tag Docker ignores.

## Resource headroom

The `resource_report` asset runs with the daily processing job and reports **runway in
days**, not bytes — bytes mean nothing without a rate. Dagster charts its metadata over
time, so the trend is visible in the asset's page with no metrics stack involved.

**Memory is judged on the daemon's container, not on one process.** The daemon, its code server,
each run's worker and every step are separate processes under one cap, and the cgroup counts page
cache against that cap too, so reaching it is normal: the first night with three markets
(2026-10-20/21) reached it 4,949 times, with 0.45 seconds of memory stalls in 30 hours and no
process killed. The report therefore charts the container's own counters (`memory_oom_kills`,
`memory_cap_hits`, `memory_stall_pct`, all since the container started) and the heaviest recent run
(`heaviest_run_mb`): the most memory the container could not reclaim (anon + kernel) while that
run's steps finished, which a hook on every job reads from the cgroup into `step_memory`. The hook
also records each step's own peak; `largest_step` names the biggest, which is how a new market's
cost shows up (on 2026-10-22, `features` at 814 MiB, computing all three markets in one process).
That step now computes and stores one market at a time (`refresh_features`) and builds its rows a
chunk at a time, so its peak follows the largest market rather than the sum: of the 814 MiB, 342
were one dict per row for the whole panel. It writes only rows whose values changed.
Step peaks are never summed: forked step processes share pages, which each process's peak counts and
the container is charged once, and the first night's sum came to 143% of the cap on a night the
container never reached it.

The `resource_headroom` check (non-blocking) fails when runway drops below 90 days, when any process
was killed for memory, when processes stalled on memory more than 0.1% of the time, or when the
heaviest run held more than 85% of the cap in memory the container cannot reclaim. The cap is read
from the cgroup rather than hardcoded, so raising a limit in `docker-compose.yml` is picked up
automatically. Every job runs at most two steps at once (`MAX_CONCURRENT_STEPS` in
`definitions.py`): each step process starts at about 285 MiB, and the research job's four at once
held the container at 89% of its cap. If it fires on the heaviest run: running that job's steps in
one process saves the stack each step process loads again (a few hundred MiB, some wall time);
raising the cap costs nothing but memory.

Measured 2026-07-22: the market database is **180 MB** growing **~8 MB/day**, essentially
all of it `option_quotes`. Everything else adds ~50 rows/day per table. That is roughly
**2 GB/year against 277 GB free** — decades of runway. If the check ever fires, the fix is
almost always to raise a cap, not to delete data.

## Following a name beyond the model

The Positioning tab covers the model's universe and the research watchlist. To follow another
name, add it to `configs/watchlist.yaml` with its market, its kind, its Wikipedia article if it
has one, and a sentence on why; the next evening's `watchlist_job` picks it up, and the morning
`research_job` adds its short interest and attention. To run the evening part by hand:

```bash
docker compose exec dagster-daemon quantpulse watchlist
```

A name already in `configs/universe.yaml` fails the run by name, and a unit test fails before
that. Removing a name takes it off the pages but keeps its history. Chains are captured only
after the US close, like the universe's.

## When an attention title is skipped

The research run checks every title in `configs/attention.yaml` against Wikipedia first and skips,
by name, any that has become a redirect, a disambiguation page or missing (`skipping RIO.L: 'Rio
Tinto (corporation)' is redirect` in the daemon log). A skipped ticker gets no new page views until
its title is fixed. Point it at the article the redirect leads to, then rebuild the Dagster images
(configs are copied into them). The next run fetches from the day after the ticker's newest stored
day, and the ratio restarts on the new title after 60 days
([ADR 0007](adr/0007-research-branch-evidence-not-instructions.md)).

## Ownership filings from SEC EDGAR

The Positioning tab's ownership section reads insider trades (Form 4) and stakes over 5%
(Schedules 13D and 13G) for the US stocks the research pages cover. EDGAR is free, but it refuses
automated requests that do not name a contact, so the fetch needs one setting in the local `.env`,
which is gitignored:

```bash
QUANTPULSE_SEC_CONTACT=you@example.com
```

Compose passes it to the containers; restart the Dagster services after setting it. Without it the
morning `research_job` fails its ownership step, naming the setting. The first run reads two years
of filings, about 10 minutes for the universe; later runs read only filings not yet in
`edgar_filings`, a few seconds. To run it by hand:

```bash
docker compose exec dagster-daemon quantpulse ownership
```

Fundamentals use the same contact and run in the same morning job. A company's facts are fetched
again only when it files a new 10-K or 10-Q; the first run reads every company, about a minute.
By hand:

```bash
docker compose exec dagster-daemon quantpulse fundamentals
```

## Data retention

Only one thing here is on a rolling window, and it is deliberate.

| Data | Policy | Why |
|---|---|---|
| Dagster sensor / schedule ticks | **14 / 90 days** (`docker/dagster.yaml`) | Pure operational exhaust. Sensors tick every 30s–30min; after a fortnight they answer no question anyone asks. |
| `option_quotes` | **Never delete** | Irreplaceable. yfinance serves live chains only, and historical chains cost thousands a year. A day deleted is a day that cannot be bought back at any price. |
| `short_interest` | **Never delete** | The vendor shows only the latest two settlements, so history accrues forward like the chains. Tiny: ~50 rows a month. |
| `option_book_positions`, `option_book_daily` | Rebuilt nightly | Derived in full from the share book and the chains each evening (`quantpulse options-book` rebuilds by hand), so deleting them loses nothing. |
| `watchlist_option_quotes` | **Never delete** | Live-only chains, like `option_quotes`: an evening not captured cannot be bought back. Small: a few names. |
| `watchlist`, `watchlist_prices` | Synced and refetched nightly | The list comes from `configs/watchlist.yaml`, and the bars are refetched in full each evening, so deleting them loses nothing. |
| `financial_facts`, `fundamentals_fetches` | Never delete | Re-fetchable from EDGAR, but kept as reported so restatements stay visible. A few thousand rows per company. |
| `insider_transactions`, `holder_filings`, `edgar_filings` | Never delete | Re-fetchable from EDGAR in principle, but the first fill takes minutes and `edgar_filings` is what stops a filing being read twice. Small: a few thousand rows a year. |
| `page_views` | Never delete | Re-fetchable from Wikimedia back to 2015 in principle, but small (~70 rows a day) and the record the attention page reads. |
| `prices` | Never delete | Backfillable in principle, but it is the base every other table is derived from, and it grows ~50 rows/day. |
| `features`, `predictions`, `portfolio_snapshots` | Never delete | Recomputable from prices, but they are what the replay curve is built from, and together they grow under 30 KB/day. Deleting them costs the dashboard its history to reclaim nothing. |
| `model_runs`, MLflow registry | Never delete | The champion/challenger audit trail is the point of the self-adapting loop. Tiny. |

The instinct to age out old data is right for logs and wrong for this platform: **the
tables large enough to be worth deleting are exactly the ones that cannot be recreated,
and the tables that are safe to delete are too small to be worth it.** Revisit only if
`resource_headroom` actually fires — and even then, archive `option_quotes` to Parquet
before considering removal.

## After stopping Docker mid-run

Runs execute in-process under the daemon, so killing Docker while one is in flight leaves
its row `STARTED` forever — the process died before it could write a terminal status. With
`max_concurrent_runs: 1` that zombie holds the only slot and **the entire queue stalls
indefinitely**, and because `STARTED` is not `FAILURE` the failure sensor never fires: the
pipeline is dead and nothing says so.

`run_monitoring` (in `docker/dagster.yaml`) now reaps these automatically. To confirm after
an unclean shutdown:

```bash
docker compose exec -T postgres psql -U quantpulse -d dagster -c "select status, count(*) from runs group by 1;"
```

Anything `STARTED` with no matching process, or a `QUEUED` pile-up, means the queue is
blocked. Terminate the stuck run from the Dagster UI (Runs → Terminate) or via GraphQL with
`terminateRun(runId: "...", terminatePolicy: MARK_AS_CANCELED_IMMEDIATELY)`; the queue
drains on its own afterwards.

**Prefer `make down` to quitting Docker Desktop** — it stops runs cleanly and avoids the
whole situation.

## Troubleshooting

- **Containers won't start / Docker not found**: open Docker Desktop first (`open -a Docker`), wait
  for the whale icon, retry `make up`.
- **yfinance rate limiting**: ingestion retries with backoff, then fails the run, which the
  catch-up sensor retries; a partition that still fails can be re-materialized later — the
  pipeline is idempotent (upserts). There is no second source.
- **Memory pressure**: `docker stats` to inspect; every service carries a compose memory limit.
  Docker Desktop's VM has 7.75 GiB (Settings → Resources; measured 2026-10-22). The compose caps
  sum to about 4.8 GB since the daemon's rose to 2 GiB on 2026-10-24, so run one 2.5 GB
  experiment container (`docker run -m 2500m`) at a time beside the stack.
