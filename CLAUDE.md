# CLAUDE.md — QuantPulse working context

Local-first MLOps platform for a self-adapting ML investing model. Dagster orchestrates
daily ingest (yfinance→Postgres) → features → champion scoring → paper portfolio → drift
checks, weekly + drift-triggered retraining with champion/challenger promotion via
MLflow registry aliases, dbt transforms into an `analytics` schema, FastAPI serving,
React dashboard (tabs: Overview / Evidence / Options / Positioning / Model & Book /
Research). Public repo: github.com/enkay-pixel/quantpulse. Zero-cost constraint: everything
runs free and local; 16 GB MacBook — stack must idle ≤ ~2.5 GB.

**Start with [docs/roadmap.md](docs/roadmap.md)** for current state, honest performance
numbers, operating notes, and what's next.

**Read [docs/development-history.md](docs/development-history.md) before nontrivial
work** — it holds the full build narrative: why each stack choice was made, the
incident log with root causes, milestone-by-milestone history, current model
and data metrics, dependency-policy decisions, testing architecture, and owner
preferences. This file stays lean on purpose; that one is the deep archive.

**Hard boundary**: this is decision-support tooling. Never generate personalized
buy/sell/allocation advice; keep the "not investment advice" framing intact.

## Map

- `src/quantpulse/`: `data/` (ingest, calendar, quality) · `features/` · `ml/`
  (cv, training, backtest, metrics, registry, promotion, portfolio, sensitivity,
  pipeline; studies such as `outside_information`, with `features/outside.py`, are never
  imported by production (P1)) ·
  `monitoring/drift.py` · `orchestration/` (Dagster defs + dagster-dbt) · `api/` · `cli.py`
- `src/quantpulse/research/` ([ADR 0007](docs/adr/0007-research-branch-evidence-not-instructions.md)):
  evidence for forming a view, kept apart from the model — own tables (`short_interest`,
  `page_views`, `watchlist*`; no FK to `universe`), own jobs (`research_job`, `watchlist_job`),
  never a model input. `configs/watchlist.yaml` adds names beyond the universe;
  `research/ownership.py` reads SEC EDGAR (needs `QUANTPULSE_SEC_CONTACT` in the local `.env`
  only — never commit the value); `research/fundamentals.py` reads its XBRL facts (twelve-month
  figures in `fct_fundamentals`); `research/brief.py` is the advisor brief, fixed rules over the
  evidence with a test that no sentence instructs. Pages assess;
  they never say what to buy or sell. `fct_gamma_by_strike` / `fct_positioning` (NYSE only: the JSE
  and London publish no free short interest or chains) and `fct_attention` (every market) feed the
  Positioning tab. `configs/attention.yaml` titles must be canonical: the page-view API does not
  count redirects, so a redirect title returns a small, wrong number (each run skips and names them).
- `src/quantpulse/options/`: `pricing.py` (Black-Scholes + Greeks, market IV) ·
  `ingest.py` (daily live chain snapshots — no free history exists, so this table only
  grows forward) · `strategy.py` (Tier 2 hypothetical spread from the equity signal —
  illustration, never advice) · `book.py` (the paper options book,
  [ADR 0008](docs/adr/0008-options-book-the-signal-as-spreads.md): the 21-session share book's
  names held through spreads, pessimistic fills on *sound* quotes only, own job
  `options_book_job`, rebuilt nightly; cohorts before 2026-10-19 are replay)
- `transform/`: dbt project → `analytics` schema (staging views + fct_/dim_ marts,
  incl. fct_track_record's replay-vs-live phase split at first champion promotion)
- `web/`: React dashboard · `docker/`: images · `alembic/`: migrations ·
  `tests/`: unit / integration (a disposable `market_test_<hex>` DB per run, so two runs can
  overlap; real dbt build) / dagster
- Model: LightGBM on 13 technical+cross-sectional features, 21d horizon, purged
  walk-forward CV, Optuna(15). Promotion gate compares **IC**, not Sharpe: holdout IC ≥
  champion + a per-market margin (`Exchange.ic_promotion_margin`, 2 sd of a measured seed
  re-roll: 0.009 XNYS, 0.026 XJSE, 0.027 XLON — re-measured 2026-10-18 after the August values
  turned out to be a third of the JSE's noise — and 0.017 XPAR, 0.023 XSWX, 0.031 XAMS, measured
  2026-10-28, and 0.009 XETR, re-measured on its first champion 2026-10-31;
  [findings/promotion-margin.md](docs/findings/promotion-margin.md)),
  IC ≥ 0, DD ≥ −35%, Sharpe kept only as a wide veto (`max_sharpe_regression`
  0.50) applied **after** IC decides. A **first** champion must clear `min_first_sharpe`
  (0.0) — without it a model that lost money out-of-sample becomes the dashboard's
  champion. Rules for unmeasured metrics (user's decisions, 2026-12-13;
  [spec](docs/specs/promotion-gate.md)): a NaN in **any** of the candidate's Sharpe, IC or
  drawdown blocks it; a champion whose re-scored IC is NaN means the candidate is **judged as
  a first champion** (`min_first_sharpe` applies); and when the champion's re-scored Sharpe is
  NaN the veto can't run, so the candidate must clear `min_first_sharpe` instead. Why IC:
  refitting one spec with only the seed changed moves Sharpe by sd 0.12–0.24 and moves it ~2.0
  across six-month windows, while IC moves by 0.003–0.004 (0.005–0.013 since early stopping
  moved to IC).
  The old 0.05 Sharpe margin sat 5–10× **below** its own noise floor.
  Since 2026-08-14 a candidate must also beat a **standing competitor** — a fit-free
  63-day momentum rule scored on the same holdout — by the same margin, first champions
  included, because a lineage can beat each other while all losing to a one-line rule.
  Measured 2026-08-23: XJSE momentum IC 0.1094 vs champion v3's 0.0569, so the JSE champion
  still does not earn its place on the backtest; the gate stops the next one repeating it
  but cannot demote the incumbent. It is deliberately left running — that case rests on
  holdout IC, which does not predict live behaviour here (see below). `quantpulse baseline`
  reports the comparison on demand; reasoning and reopen trigger in docs/roadmap.md.
  Champions: **XNYS v10** (promoted 2026-08-29, IC 0.064), XJSE v3 (IC 0.063 / Sharpe 1.51),
  **XLON v1** (first champion 2026-10-18, IC 0.066 / Sharpe 2.33 on a holdout where momentum
  scored −0.010; it keeps one or two boosting rounds, so its forecasts take ~9 distinct values),
  **XSWX v1** (first champion 2026-10-28, IC 0.024 / Sharpe 1.34, momentum −0.025),
  **XETR v2** (first champion at the 2026-10-31 retrain, IC 0.033 / Sharpe 0.96, momentum 0.002).
  London joined as the third market on 2026-10-18 ([plan](docs/plans/m12-london-pilot.md)), and
  Frankfurt, Paris, Zurich and Amsterdam as markets four to seven on 2026-10-27
  ([plan](docs/plans/m13-europe-wave.md)). Paris and Amsterdam have no champion yet: no candidate
  of theirs has cleared the gate. A first champion promoted by the weekly retrain still needs its
  history replay-scored by hand (`quantpulse score --replay --exchange X`, ADR 0005's step 3):
  nightly scoring reaches back only 30 days for a market never scored before, so without the
  replay its books start a month ago. Frankfurt's was replayed on 2026-10-31. Never replay a
  market once a version other than its current champion has scored any of its days: the books lose
  their live record. Always pass `--exchange`, or every market is replayed
  ([runbook](docs/runbook.md#replaying-a-market)).
  XNYS v1 was **demoted 2026-08-23**: it was fitted two days before a backfill
  tripled the panel, so it specialised on the evaluation window, re-scored at IC 0.1777 and
  blocked five retrains while the live book lost money
  ([findings/unbeatable-incumbent.md](docs/findings/unbeatable-incumbent.md)). Promotion
  figures are **not comparable across models**; never compare a stored metric to a fresh
  one — the gate re-scores instead.
- Quantile width is per-market, set from breadth so books hold a comparable NUMBER of
  positions: 20% of 50 US names and 35% of 29 JSE names are both ~10 per side. The
  promotion gate backtests at the market's own width, or it judges a book nobody runs.
  **Tied forecasts at the cut-off are all taken**, so a champion with few distinct forecasts
  holds more than ten: the NYSE live book averaged 10.4 long / 15.7 short (up to 25) and
  London's 13.5 / 21, while the JSE stays at 10. Balanced at 0.5 a side either way; left as is
  by decision (2026-10-18), since changing it would split the live record.
  The gate **re-scores the incumbent on the candidate's exact holdout** at decision time
  — never trust stored metrics across code/panel changes (incident 24: a backfill grew
  the panel, the fractional holdout slid into a momentum-rich stretch, and a no-better
  candidate auto-promoted at Sharpe 1.89). Final fits early-stop on an inner split, and
  each model_runs row records its holdout window.

## Environment & commands

- Python venv is this project's own `.venv` in the main checkout (worktrees use it too).
  `make install` builds it with `uv sync --frozen --extra dev`, the command CI and the images
  run, on the Python in `.python-version`; rerun it after `uv lock` or a pull that moves the
  lock. The sync removes anything the lock does not list, so never install into it by hand.
  The monorepo's shared `../../.venv` has not been this project's since 2026-10-31
  ([incident 38](docs/development-history.md#incident-log-root-causes-worth-remembering)).
  Node from Homebrew.
- QA loop: `make fmt lint type test` · `make test-all` (integration; needs stack up) ·
  `make mutate MODULE=quantpulse.<package>.<module>` (mutation testing, one module at a time) ·
  `cd web && npm run lint && npm run test && npm run build` · `make dbt-build`.
- Stack: `make up` / `make down` (docker compose; Docker Desktop must be running).
- Check-in: `make status` — stack, flagged jobs, PRs and alerts, then `quantpulse status`
  (freshness, gaps and whether they will be filled, champions, shadow run, decisions, dates ahead).
  Use it instead of assembling the same queries by hand. Standing decisions and their reopen
  conditions live in `configs/decisions.yaml`; when one is revisited, update it with the roadmap.
- First-run seed on empty DB: `make bootstrap`.
- Analysis: `quantpulse sensitivity` sweeps backtest cost x short-borrow and reports the
  breakeven round-trip cost (`inf` = still profitable at the harshest cost tested, i.e.
  not measured — never quote the grid ceiling as a breakeven). Note the open
  horizon-mismatch finding in docs/roadmap.md (21-day model signal vs daily paper-book
  rebalancing) — resolve before tuning anything. Replay numbers carry survivorship bias
  (universe is today's 50 survivors back to 2018): treat them as an upper bound. Full
  caveat list: "Known biases in the replay" in docs/roadmap.md.
- Options snapshots are guarded by the `option_snapshot_quality` asset check (coverage,
  plausible median IV among traded contracts, Greeks present).
- Ports (**loopback-only** — Dagster/MLflow have no auth and the laptop roams networks;
  an exposed MLflow lets anyone swap the champion the pipeline deserializes):
  Dagster 3000 (served by `web`'s nginx, which refuses foreign `Host`s) · MLflow **5001** (AirPlay
  owns 5000; in-network mlflow:5000) · API 8000 · dashboard 8080 · Postgres 5432 (DB `market`, creds
  in `.env`). Loopback does not keep out this machine's browser (cross-origin calls, DNS rebinding):
  MLflow's `--allowed-hosts`/`--cors-allowed-origins` must never be `*`, and models load only
  through `registry.load_booster`, which refuses anything but a native booster (MLflow's own loader
  unpickles). Tests in `test_containers.py` and `test_load_booster.py` hold all three.

## Conventions

- ruff is pinned EXACTLY in pyproject (CI lints from uv.lock — `make install` after
  `uv lock`). The **pre-commit hook rev must match that pin**, and CI fails on drift:
  dependabot updates pyproject but has no pre-commit ecosystem configured, so the hook
  silently stays behind and you get commits the hook reformats and CI then rejects. On
  Dependabot's own PRs `.github/workflows/dependabot-follow-up.yml` repairs it (and the MLflow
  image) and commits the fix. Same
  guard as markdownlint, whose rev is likewise mirrored in ci.yml. `uv` is guarded the
  same way: CI pins `setup-uv` and the rev must match the `uv-pre-commit` hook, or the
  two write lock files in formats the other did not expect. Note the locally installed
  uv is a third version and is nobody's to pin — keep it near the other two by hand.
  CI's **Python** is pinned the same way, to the pipeline image's (`python-version` on setup-uv
  against `docker/dagster.Dockerfile`): unnamed, it was the runner's, and `ubuntu-latest` moving
  to 26.04 on 2026-10-28 made that 3.14, where the locked dbt stack fails to import.
- mypy strict-ish; pytest markers: `integration` needs live Postgres; `source_text` marks a test
  that reads the package's source as text, which mutation runs skip (mutmut rewrites that source).
- Property-based tests use Hypothesis, with profiles in `tests/conftest.py`: CI (`CI=true`) draws
  the same examples every run, so a red build means the code changed; locally each run explores new
  inputs and replays any failure it found first (`.hypothesis/`, gitignored). Pin every edge case a
  property must always cover with `@example`, since a random draw may not reach it. A counterexample
  Hypothesis finds is a bug report: keep it as an `@example` once fixed.
- Mutation testing uses mutmut (`[tool.mutmut]` in pyproject). It edits a module's code one small
  change at a time and reruns the tests that reach each change; a change no test notices
  ("survived") is behaviour nothing checks. It copies the repo into `mutants/` (gitignored), so a
  test that reads a file outside `src/` and `tests/` needs that path in `also_copy`.
- dbt: `transform/`, profiles via env vars, tests use the `arguments:` nesting,
  package pins in `transform/package-lock.yml` (committed). Marts join the Dagster
  graph via dagster-dbt (group `transform`); sources map with `meta.dagster.asset_key`.
- `web/package.json` carries an `allowScripts` entry for `fsevents@2.3.3`, vite's macOS
  file-watcher. npm 11 refuses to run install scripts until each is approved by name and
  exact version, so a bump needs re-approving — which is the point. Approve named
  packages, never `--all`, or the next transitive dependency to add an install script
  runs it unreviewed.
- Frontend: palette/roles as CSS vars in `web/src/index.css` (dataviz method: legends
  for ≥2 series, status colors always icon+label, vendor chunks split).
- Docs live in `docs/`, indexed by [docs/README.md](docs/README.md). Measurement
  write-ups live in [docs/findings/](docs/findings/README.md), one per investigation;
  `ml-test-score.md` is the scorecard that links to them, not the lab notebook. Before
  measuring anything, read [docs/measurement.md](docs/measurement.md) — the gotchas
  below record individual mistakes; that file records the rules that would have
  caught them. The repo root is also
  an Obsidian vault (`.obsidian/app.json` committed, per-machine state gitignored). Write
  **markdown links, never `[[wikilinks]]`** — they render as literal brackets on GitHub,
  which is where this is actually read. `scripts/check_doc_links.py` fails CI on a wikilink
  or a relative link that points nowhere, so the rule does not rely on being remembered.
  A published docs site is declined (see the list at the end): GitHub's rendering is the public
  copy, and Obsidian is the local editor.
- **Readable without a guide** (owner's standing requirement): every ADR, finding and reference
  page opens with an `**In short:**` line in plain words; every dashboard header and stat
  label is a `<Term>` from `configs/glossary.yaml` (`make glossary` after editing it); every
  panel has an `explain` line; every API field and endpoint is described. Tests enforce all
  four — write the plain version first, technical detail after.
- Commits: imperative subject, body explains why, trailer
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Pre-commit hooks installed —
  incl. gitleaks (222 rules) over every staged diff, since this repo is public and a
  leaked token must be *rotated*, not force-pushed away. False positives go in
  `.gitleaks.toml` narrowly scoped to rule + path + line pattern, never as a blanket skip.
- **A merge subject must not repeat the branch's own commit subject.** `main` then shows the
  same line twice and the log no longer distinguishes the merge from the work it brought in.
  Either omit `--subject` (GitHub writes `Merge pull request #N from ...`) or write one that
  summarizes the branch rather than restating its tip. Dependabot merges avoid this for free,
  since the branch commits are `chore(deps):` and the merges are retitled `build(deps):`.
  Two pairs on `main` predate this rule and stay as they are: rewording a pushed commit needs
  a force-push, and the `Protect` ruleset blocks `non_fast_forward` on the default branch.
- **`main` requires all five CI checks** (ruleset `Require CI`, no bypass), so nothing reaches it
  except through a PR — pre-registrations and docs included; a direct push is rejected. To merge
  once green, `gh pr merge N --auto --squash --match-head-commit <sha>`: GitHub merges when every
  check passes, never on a red one, and deletes the branch. Until 2026-10-15 CI did not gate
  merges, which is how a PR whose `python` job had failed reached `main` on 2026-09-19.
- CI (GitHub Actions): python (ruff/mypy/pytest + Postgres service) · dbt build ·
  web · compose validation. Keep it green; Dependabot weekly with documented major
  ignores (typescript/eslint/recharts) — don't take Docker base-image majors untested.
- **Dependabot's PRs get a follow-up commit** from `dependabot-follow-up.yml` (since
  2026-10-31): `check_tool_pins.py --fix` on every one, and on the weekly python-deps PR
  `scripts/refresh_indirect_deps.py`, which moves every locked package pyproject does not name
  and fails if that would move one it does. It then approves the CI run its push created, which
  GitHub holds for approval; a dispatched run would pass without counting towards the PR. A red
  python-deps PR now has two commits to suspect: revert the follow-up's on the
  branch to see which one broke it. It cannot push workflow files, so a Python image bump
  still needs `check_tool_pins.py --fix` by hand.

## Gotchas already paid for (don't rediscover)

- Unanchored `.gitignore` dirs (`data/`) silently exclude same-named src packages from
  git AND hatchling wheels — keep artifact ignores root-anchored (`/data/`).
- Dagster metadata rejects numpy types — cast to Python scalars.
- **`model_runs` holds `shadow` rows**, written by the weekly retrain beside each candidate for the
  [shadow run](docs/findings/shadow-run.md). They are never registered, gated or champion, and the
  table refuses one with any decision (`shadow_never_decides`), because `/track-record` and
  `fct_portfolio_daily` identify champions by `decision = 'promoted'` *without* checking run_type.
  A new reader of `model_runs` must either filter `run_type = 'train'` or rely on that constraint —
  and `/models/history`, which lists every row, excludes shadows explicitly. `quantpulse
  shadow-forward` scores the shadow weeks forward and **withholds the scores until the window
  closes** — don't add a way round that; it is what stops the rule being read early. The weekly
  `scripts/check-shadow-forward.sh` saves the first readable verdict per market to
  `~/quantpulse-experiments/shadow-run/` and never scores that market again: **that file is the
  reading**. Don't delete it to refresh the result — re-reading after more data is the forking path
  the rule exists to close. Until the verdict is read, nothing may change what a past retrain
  trained on — not features, not training code, not a re-fetch of a session it already used —
  because each week's refit must reproduce exactly or the week is lost.
- **Every database URL names its driver** (`postgresql+psycopg2://`, never bare
  `postgresql://`). SQLAlchemy resolves a bare scheme to its *default* driver, and 2.1 changed that
  default from psycopg2 to psycopg 3 — so the SQLAlchemy 2.1 bump silently moved Dagster's storage
  onto a driver it was not built against. Most paths kept working; the webserver's index page
  failed on "the connection is closed". CI could not see it (Dagster's tests avoid Postgres by
  design), so it surfaced only after rebuilding. `test_every_database_url_names_its_driver` guards
  it. Whenever a dependency bump touches the DB layer, rebuild and load the Dagster UI, not just
  the daemon — the daemon writing ticks is not evidence the webserver can read.
- MLflow 3.x server: `MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false` or it OOMs small
  containers ~1 min after boot.
- Dagster schedules must declare `default_status=RUNNING` (test enforces it).
- SQLAlchemy `stmt.excluded.values` resolves to a method — index as `excluded["values"]`.
- Postgres caps 65,535 bind params/statement — bulk upserts go through
  `quantpulse.utils.chunked`, and `UPSERT_CHUNK_ROWS` must fit the widest table (2,000 rows is
  safe to 32 columns). A write that fits for years stops the night its rows outgrow the cap: the
  paper book's did, and stopped every market's books and the marts
  ([incident 41](docs/development-history.md#incident-log-root-causes-worth-remembering)).
  `tests/unit/test_bulk_writes.py` enforces both, so this no longer relies on being remembered.
- Shell working directory resets between tool calls — always `cd` explicitly.
- Killing Docker mid-run leaves a zombie `STARTED` run; with `max_concurrent_runs: 1` it
  blocks the queue forever AND is invisible to the failure sensor (STARTED ≠ FAILURE).
  `run_monitoring` in docker/dagster.yaml reaps it; prefer `make down` over quitting Docker.
- Option chains are gated on `is_post_close()` **inside `snapshot_option_chains()`**, so
  every caller inherits it — pre-market IV is ~2.1% vs ~33% post-close, and because the
  upsert is keyed on `(snapshot_date, ticker, …)` an off-hours run OVERWRITES good rows
  with junk. It raises `OffHoursSnapshotError`; `--force` is for off-hours testing against
  a throwaway date only. The gate used to live only in the repair sensor, which left the
  CLI and manual Dagster materializes free to corrupt a day. Don't push it back up into
  the callers: a rule each scheduling path must remember is one a new path won't. The
  `option_chains` asset catches the refusal, records an alert and finishes, because dbt depends on
  it and a late run would otherwise skip the marts
  ([incident 39](docs/development-history.md#incident-log-root-causes-worth-remembering)). On a day
  NYSE does not trade it skips the alert, but only while the session before is fully captured, so
  the night after a US holiday is quiet and a real hole still alerts.
- An outage longer than the scoring floor widens the window back to the last scored date
  (`scoring_window_start`), so a trip doesn't leave permanent holes. Safe only because
  `fct_portfolio_daily` marks a day scored by a champion promoted **after** it as
  `backfilled`, not `live` — otherwise a long catch-up files in-sample predictions as
  out-of-sample evidence, and nothing about the date reveals it.
- Scoring fills **every unscored feature date** in a 30-day window, not just the newest —
  a late/rescued ingest is never the max again, so it would go unscored forever (incident
  26). Never re-score a date an earlier champion already scored: the marts take the newest
  model version per date, so it silently rewrites the live record. Freshness checks that
  compare *maxima* answer "has it stopped?", never "did it skip?" — count gaps too.
- **Anything computed across markets must group by exchange** — ranks (incident 15) and
  drift (incident 28) both pooled them, and pooling halves a signal while looking healthy.
  In the API the subtle form is an unscoped aggregate inside a correctly-scoped endpoint:
  `max(Price.date)` over the whole table returns whichever market ingested last, which
  blanked the JSE positions panel for weeks (incident 27). Scope every `max()` to the rows
  you are about to read.
- **Unit and Dagster tests must never touch a database** — `tests/conftest.py` points them
  at a dead address so a stray query fails instantly instead of silently reading the live
  `market` DB on localhost and passing. If a sensor gains a new DB-backed call, stub it in
  the suite's fixture. This is why "passes locally, fails in CI" happened on 2026-08-13, and
  there the local pass was the wrong answer, not CI.
- **Integration tests start with no marts.** `db_engine` truncates the raw tables and drops
  the `analytics` schema, so a test that needs marts builds them in its own fixture, and a
  module-scoped build comes after that module's `db_engine` tests. A staging view left by an
  earlier `dbt build` reads the next test's raw rows live, so leftovers fail only in some
  run orders (2026-11-08).
- **A noise floor belongs to the procedure that measured it, and does not transfer.**
  `Exchange.ic_promotion_margin` is 2 sd of a seed re-roll on *tuned* models. Reused to judge
  an ablation — which refits at default parameters, where early stopping picks a different
  tree count per seed — it is 3-6x too small (measured: 2 sd is 0.0375 XNYS / 0.0228 XJSE,
  against margins of 0.0060 / 0.0080). Judged against the borrowed one, every feature cleared
  it and the sweep produced a ranked list of "harmful" features that was entirely seed noise.
  `ablation.measured_noise_floor()` re-measures on each run; anything new that calls a
  difference significant must do the same, and a sweep whose floor exceeds the effect it is
  testing is underpowered, not a finding. Watch the ratio of significant results to tests
  run: 1 in 26 at two sigma *is* the false-positive rate, not a discovery.
- **A greedy search seeded at `-inf` always accepts its first candidate.** Forward selection
  reported one "selected" feature on a market where nothing beat zero, because the first
  comparison was against negative infinity rather than against the skill of an empty set.
  Seed a running best at the value of doing nothing, not at a sentinel.
- **Two models fitted to different panels are not comparable, and nothing records that.**
  The NYSE champion was trained two days before a backfill tripled the history (panel began
  2023-04; backfilled to 2018-04). It re-scores at IC 0.1777 on the shared holdout while
  challengers trained on the long panel score ~0.06 — reproduced exactly by refitting on the
  short panel (25 trees, 0.1792). The holdout sits right after the regime the short panel
  covered, so a specialist beats generalists on their shared exam every time, which is the
  whole promotion stall. `model_runs` stores each run's holdout window but not its training
  span, so this is invisible in the data. Re-scoring the incumbent on the candidate's holdout
  is necessary and not sufficient: same exam, different syllabus. Suspect it whenever an
  incumbent looks untouchable, and note the live book was losing money the whole time that
  incumbent scored 0.1777. Models now tag `train_start`/`train_end`, the audit row carries
  both the candidate's span and the incumbent's, and the gate warns when they differ *or*
  when the incumbent predates the tag. It warns rather than refuses: whether a mismatch
  should block a promotion is a judgement nobody has made yet, and a gate that silently
  refuses is its own kind of stall.
- **The early-stopping split carries no information about holdout performance.** Fixed
  2026-08-23 to stop on IC rather than RMSE, which was right — RMSE stopped after one round —
  but it did not fix the underlying problem. Re-measured across 49 rolling origins
  (2026-09-01), the inner-val and holdout curves correlate **−0.008** on XNYS and **+0.080** on
  XJSE: the split neither predicts the holdout nor anti-predicts it. **Neither it nor CV
  stopping beats picking a round at random** — the ~0.025 once reported as the cost of
  following it is given up by a random round too, because the oracle it is measured against is
  a maximum over noisy evaluations and is biased upward for any picker. So the tree count is
  near-arbitrary with respect to the gate, and round-to-round spread is another noise source
  under every IC figure, alongside the seed. Do not "fix" it by stopping on the holdout — that
  is the leak the inner split exists to prevent. The earlier numbers here (−0.555/+0.436, "CV
  helps one market and hurts the other") came from three or five seeds on one window.
- **Most of the tuner's trials are not a search, and no rule on the folds finds the good ones.**
  TPE draws its first `n_startup_trials` (10 by default, which is what runs) without consulting
  the objective, against a budget of 15 — so ten trials are a fixed grid set by the seed and the
  bounds, redrawn identically at every retrain. Replaying that grid matches **13 of the 27
  candidates ever produced**, exactly, on all five parameters: XJSE v1–v8 are all warm-up draw #2,
  so nine consecutive retrains returned the same point, and the live JSE champion v3 is one of
  them. Measured across 20 rolling origins per market (2026-09-26), random search matches or
  beats TPE at both 15 and 40 trials on both markets, every arm difference is an order of
  magnitude below the seed floor (0.019 XJSE / 0.021 XNYS), and the oracle over the same trials
  scores 0.06–0.08 where no CV-based rule exceeds 0.04. So the trials *contain* good parameters
  and cross-validated IC does not find them — the same defect as the early-stopping split, one
  level up. Do not "fix" the stall by enlarging the budget; it was measured and it buys nothing.
  Note also that the informed trials are what pull the learning rate up (XNYS mean 0.0403 vs
  0.0151 for blind draws), which is what
  [the ceiling](docs/findings/learning-rate-ceiling.md) caps on XJSE and XLON.
  A second round (2026-09-27, XNYS at 36 origins) strengthened the gate to t +4.64 on 28/36
  origins, and a third settled why. **Refit the same parameters with only the seed changed and
  their holdout scores correlate at just 0.13 on XJSE and 0.33 on XNYS** — so roughly an eighth
  and a third of the between-trial variation in a single fit's holdout IC is the parameters, and
  the rest is the fit's randomness. Corrected for that, the folds still do not order the holdout
  (+0.044 / +0.093). That one number explains the rest: no selection rule works because there is
  little parameter signal to find, and the oracle's margin is the best of forty mostly-noise draws.
  **Tuning is largely decorative on this pipeline**; test fixed defaults before touching the tuner
  again — and note `DEFAULT_PARAMS`' 0.05 learning rate is above XJSE's ceiling, so they must be
  per market. The null rests on an argument (the five-fold average would have to reproduce worse
  than one holdout fit) rather than a measurement: the fold score's own reliability is unmeasured.
  Reliability is the control to reach for whenever a correlation with a noisy outcome reads as
  zero — a measure cannot correlate with anything more than it correlates with itself.
- **Early stopping validates on RMSE while the gate scores IC.** On the full panel the final
  fit stops after a single boosting round in seven of eight seeds — RMSE on noisy 21-day
  forward returns plateaus immediately, so `early_stopping` sees no improvement. Holding
  trees fixed, IC peaks near 10-25 trees. A stopping rule has to watch the metric the
  decision is made on.
- **How long a model stays useful is still unmeasured, and one wrong answer has already been
  retracted.** `quantpulse staleness` freezes a model and scores it forward across rolling
  origins. Measured at five origins it showed NYSE skill dying at six weeks and the JSE curve
  *rising* with age; at 46 origins **both effects vanish** — NYSE holds ~+0.04 out to 83 days,
  JSE sits at zero throughout. `quantpulse retrain-value` then asked the comparative question
  the curve cannot — is a freshly fitted model better than an older one on the *same* forward
  window — and found every resolvable lag has the wrong sign (XNYS at 21 days −0.0173, t −2.86,
  and both time-halves negative on both markets). Retraining does not buy a better model on
  average, and its losses are asymmetric: the worst windows are three times the best. The
  weekly cadence is therefore not justified by freshness; whatever value it has rests on the
  promotion gate, which scores candidates on the recent past rather than the forward
  window. Roll the origin *far enough*: the failure was five origins
  plus an error bar pooling 25 (origin, seed) fits, which counts each origin five times because
  the seed re-draws the fit and not the market. Averaging within an origin before taking the
  error is the rule — see
  [measurement.md](docs/measurement.md#the-seed-is-not-a-sample-of-the-market).
- **A green test run is not evidence.** Every serious bug in the incident log shipped with
  CI green and was found by reading data. Verify a new test by breaking the code it guards
  and watching it fail — and assert your sabotage actually applied, because a
  non-matching string looks exactly like a test that cannot see the bug. This extends to
  checks you did not write: the documentation link checker reported success on anchors it
  never examined, so a heading rewording was certified by a check that could not fail
  ([incident 34](docs/development-history.md#incident-log-root-causes-worth-remembering)).
  Make a check go red on purpose before letting it license a risky edit. Coverage tracks
  where debugging has happened, not where risk is: six guards sat at 0% until 2026-08-11.
- **Features and labels count the market's trading sessions, never stored rows**
  ([spec](docs/specs/trading-calendar.md)). Pass `compute_features` and `make_forward_returns` a
  whole market: from one ticker's bars alone, a day missing for it looks like a day nobody traded.
  Stored features carry a version and the refresh never deletes, so old `v1` rows sit beside `v2`:
  every query on `features` must filter on `FEATURE_VERSION`.
- **A refit of a past model must use the bars stored then** (`build_dataset(..., known_by=...)`),
  never today's frame cut at its holdout end: a bar stored late restores the rows its absence left
  out and changes that date's ranks, so today's cut trains on rows the model never saw. (Until
  feature version `v2` labels also counted rows, so a ticker missing a session labelled its last rows
  from later bars; that cost the shadow run two weeks until the scorer was fixed, shadow-run.md.)
  `prices.ingested_at` is the
  first-insert time and an overwrite leaves it alone, which is what `known_by` relies on.
- Cross-container state goes in **Postgres**, never a file under `DAGSTER_HOME`: that path
  is per-container and not a volume, so the API cannot read what the daemon writes and
  `compose up` erases it (incident 25 — failure alerts were invisible for weeks). Verify
  observability from the *consumer's* process, not the producer's.
- Sensor `run_key`s are deduplicated by Dagster **forever** — never give a retryable
  rescue a fixed key (one premature/failed attempt strands it for good). Budget from run
  history and suffix the attempt number; only runs with a `start_time` spend budget
  (`catchup.next_ingest_attempt` / `summarize_capture_runs`). Also: the exchange date
  flips at midnight, so "today" is not a *missed* session until `catchup.ingest_overdue`.
- A session is re-ingested for **two** reasons — thin coverage *or* an absent benchmark
  (`catchup.benchmark_missing_days`), deduplicated so a day that is both spends one attempt.
  The benchmark trigger needs its own bound (`BENCHMARK_RETRY_SESSIONS`) because it cannot
  fix itself the way coverage can: if the vendor never publishes the bar, retrying changes
  nothing, so eligibility expires after five sessions while `benchmark_freshness` keeps
  reporting it. Any future "re-run until X appears" trigger needs the same treatment. The drift
  retrain is one: drift is measured against the champion's training data, which a rejected
  candidate does not change, so London refitted on three straight days of the same 0.308 share.
  It now fires once per drift episode per champion (`catchup.drift_retrain_due`).
- **A training run's date is not the last session it used.** A drift retrain is created at 01:05
  SAST, after midnight in Johannesburg and London, so dating it by its creation claimed a session
  that had not traded yet and blocked that session's fill-only retry (London 2026-10-22, seven
  bars the vendor had). `catchup.latest_training_day` is the newest session with a bar stored
  before the run. Separately, a date scored on part of its listings stays partial: scoring fills
  dates with no predictions, never names. `late_bars_rescore_sensor` re-scores the newest date
  while its book row does not exist; after that, adding names would rewrite a published book.
- **`dg.RunsFilter(created_after=...)` ignores `tzinfo`** — it compares wall-clock fields
  against the naive-UTC `create_timestamp` column, so an aware local datetime silently
  shifts the boundary by the offset (incident 30: the same filter matched 3 runs as
  `+02:00` and 10 as UTC, and the catch-up sensor made 14 attempts against a ceiling of 3).
  Build day boundaries with `catchup.exchange_day_start_utc()`, never
  `datetime.combine(day, time.min, tzinfo=ex.tz)`. Testing this needs an assertion on the
  **naive wall-clock**; comparing instants passes either way, because they *are* the same
  instant — that is precisely why it shipped.
- **A vendor gap is a "not yet", not a "never", until you re-fetch on a later day.** JSE
  bars can arrive 2+ days late — STX40.JO's 08-11 close showed up on 08-13 after two failed
  retries and had already been written up as a permanent hole. Re-fetch before concluding.
- **yfinance can stamp the last row of a window with the wrong date**, but only for a ticker
  that is genuinely missing that session: the in-progress bar slides into the empty slot. So
  backfilling a gap while the market is still trading can write *today's* price under
  *yesterday's* date. The `dropna(subset=["close"])` calls in `data/ingest.py` are what stop
  it (the live bar has no close yet) — load-bearing, never fillna them. Don't backfill a
  window ending on a session still trading. The request runs to the end plus one day, so
  while today trades that includes a window ending yesterday. `quantpulse backfill` enforces
  this per market: its default end is `ingest.newest_safe_end()`, and it refuses an `--end`
  that `ingest.fetch_reaches_open_session()` flags. A script calling `fetch_daily_bars`
  directly has no such guard. Until 2026-10-27 the default was `last_trading_day()`, which
  is today's session from midnight, open or not.
- **exchange_calendars does not know every closure.** South Africa declares its one-offs by
  proclamation and the library's list stops at the 2019 election, so `Exchange.closures` holds the
  rest: five JSE days as of 2026-11-05. A session no ticker has a bar for, with bars on both sides,
  is the sign. Until the day is listed, catch-up retries it for thirty days. On one such day the
  vendor's rows landed on the session before and overwrote it, which is why `fetch_daily_bars` now
  drops anything stamped outside its request
  ([incident 40](docs/development-history.md#incident-log-root-causes-worth-remembering)).
- **A delisted ticker stays in `configs/universe.yaml`, with its last session under `delisted:`.**
  Removing it deactivates it, and `load_price_bars` reads active tickers only, so its market's
  models lose its whole history: survivorship bias, added by hand. Left as it was, catch-up
  retried each later session for a bar that will never exist (OCI.AS, three runs a day from
  2026-11-27 to 12-04). `universe.last_session` is read by ingest, catch-up, coverage, the
  completeness check and `quantpulse status`. Anything new that expects a bar from every active
  ticker must read it too, through `active_tickers(..., on=day)` or `listed_count`.
- **Widening the fetch window does not recover a missing bar** — it only invents one. Measured
  on STX40.JO 2026-08-14: narrow one-day windows and a wide window return *identical* closes
  for every genuinely published date (08-11 10857, 08-12 10770). The only row the wide window
  adds is a phantom — 08-13 with a NaN close, which is that day's live session sliding into
  the empty slot. A wide window ending *before* today produces no phantom. So a one-day fetch
  returning nothing means the vendor has nothing; the fix is to re-fetch on a later day, never
  a broader range. (An earlier version of this file claimed the opposite, from a diagnosis
  that mistook the phantom for recovered data.)
- **Never `dt.date.today()`** — containers run UTC. Use `calendar.market_today()` (exchange
  time). Under EDT the 19:00 ET jobs are 23:00 UTC and the two agree; under EST they are
  00:00 UTC and naive UTC stamps rows with *tomorrow*, shifting options history by a day at
  the November DST change. Latent all summer, so tests pin both sides.
- Docker CLI lives in `/opt/homebrew/bin`, symlinked into `/Applications/Docker.app`, so
  anything running without a login shell — launchd jobs above all — must put that on PATH
  or `docker` is simply not found. The duplicate `/usr/local/bin` copies pointing at an
  unmounted `/Volumes/Docker` DMG were deleted 2026-07-31: dead since the app moved out of
  its installer image, and unnoticed for months precisely because `/opt/homebrew/bin`
  precedes them on PATH and a dangling symlink is not executable, so `which` skips it.
  Note what the surviving links point *into*: `Docker.app/Contents/Resources/bin/`. That is
  inside the app bundle, so a Docker Desktop upgrade that moves or renames that directory
  breaks `docker`, `docker-credential-osxkeychain` and `hub-tool` for every launchd job
  at once — and silently, since nothing runs `which docker` after an upgrade. Re-check with
  `readlink -f /opt/homebrew/bin/docker` after upgrading. Checked 2026-08-23 on 4.87.0 and
  2026-10-16 on 4.95.0: `docker` and `docker-credential-osxkeychain` both still resolve,
  `hub-tool` has gone from PATH and nothing uses it.
- **BuildKit hangs resolving registry metadata while the network is fine.** Symptom is
  `failed to solve: DeadlineExceeded` on the `FROM` lines. Connectivity and the credential
  helper are both red herrings: `curl https://ghcr.io/v2/` returns 401 in under a second,
  and a *running container* reaches ghcr.io in 0.3s. The difference is the path — `docker
  info` shows builds routed through Docker Desktop's own proxy at
  `http.docker.internal:3128`, and that is what stalls.
  **Fix: `docker pull` the base images named in the `FROM` lines**, then build. With them
  local, BuildKit resolves metadata without the proxy round-trip and the build runs normally.
  Two things that did *not* work, both tried on 2026-08-26: restarting Docker Desktop, which
  had appeared to fix it on 08-23 and did nothing on 08-26 — so the earlier advice here to
  restart was wrong, or at best a coincidence; and `DOCKER_BUILDKIT=0`, which hangs on the
  same lookup. Note `docker pull` itself hung on 08-23 and worked on 08-26, so try it first
  and treat a hang there as the same fault rather than a different one.
  (`UseContainerdSnapshotter` is on, which changes how BuildKit resolves images — a plausible
  contributor, never confirmed.)
- **Never pipe a build to `/dev/null`.** A failed build is otherwise indistinguishable from a
  cache hit, so the stale image keeps serving while you believe you deployed. This has now
  cost time twice: once on 08-23 for an hour, and again on 08-26 immediately after being
  written down here. Grep the container for the change instead of trusting the build ran:
  `docker compose exec -T <svc> grep -c '<new symbol>' /app/src/...`.
- `pre-commit run gitleaks --all-files` is a **no-op that always passes** — the hook's entry
  is `gitleaks git --staged` with `pass_filenames: false`, so pre-commit's file list is
  discarded and an empty index scans nothing. Verify it with a real scan
  (`gitleaks dir . --redact`) or by staging a probe; a green `--all-files` proves nothing.
  Note gitleaks allowlists documentation keys by default, so `AKIAIOSFODNN7EXAMPLE` is
  *also* a false negative — probe with a correctly-shaped random token (AWS access key IDs
  are base32, `[A-Z2-7]`, so a probe containing 0/1/8/9 silently won't match either).

## Standing preference: build both, then measure

When a **feature or strategy** decision has several defensible answers, implement each in
its own context and compare on evidence — do not pick one upfront. (Does NOT apply to
infrastructure or design choices, where one option is simply right; carrying both there is
just debt.) Vary **exactly one dimension** from a shared baseline so the difference is
attributable, give each a first-class identity in the schema, and guard the invariant with
a test. This is why the two-book comparison exists, and it is what showed 85% of the
daily-vs-horizon gap to be trading cost rather than signal decay.

## Paper books (don't collapse them)

`ml/portfolio.py` runs THREE books over the same predictions, stored in
`portfolio_snapshots` keyed by `variant`: `daily` (the baseline, rebalances daily), `horizon`
(every 21 days, matching the model's forecast horizon) and `long_only` (no short side). Each
must change **exactly one field** from the baseline and name it in `varies` — a unit test
enforces it, because a book differing in two ways can't attribute its own results. Measured:
daily 7.8%/0.73 Sharpe vs horizon 14.4%/1.31, and 85% of that gap is trading cost, not signal
decay. dbt + dashboard pin `variant = 'daily'` (in `stg_portfolio_snapshots`); compare at
`GET /portfolio/books`.
Costs: every book charges 0.05% of each unit bought or sold (the flat cost,
`COST_PER_TURNOVER` per unit of one-way turnover), plus its market's transaction tax from
`Exchange.transaction_taxes` (London, Johannesburg, Paris and Zurich;
[spec](docs/specs/transaction-taxes.md)). The gate's backtest charges the same tax.

## State & near-term ideas

- Live out-of-sample track record accrues weekdays ~18:30/19:00 ET since 2026-07-18
  (dashboard Evidence tab splits replay vs live; judge only the live row).
- Backlog: rename dbt `tests:`→`data_tests:` when tooling nags; Databricks Free Edition
  companion project (same pipeline as PySpark/Delta); richer features/models only after
  live evidence accumulates; options history analytics once ~20+ snapshots exist.
  README screenshots come from `make screenshots` (headless Chrome against the running
  dashboard, trimmed to the content); regenerate when the dashboard changes shape and
  update the dated captions in README.md by hand.
- **Declined, don't re-propose**: a local LLM Q&A layer over the data
  ([ADR 0004](docs/adr/0004-no-llm-question-answering-layer.md)). The `verdict()` functions
  in the React cards ARE the summarization layer — deterministic, unit-tested, cannot
  fabricate a statistic; any safe LLM design just restates them. Ad-hoc questions go to
  DBeaver. Write new explanations as verdict functions, not model calls. Same call as
  declining Spark.
- **Declined, don't re-propose**: a published docs site — Quartz on GitHub Pages, or Obsidian
  Publish ($8/month) (decided 2026-10-16). GitHub already renders every doc publicly with working
  links, and the owner reads them in Obsidian; a site would add search and a graph view at the
  price of a second published copy to keep correct and a build to maintain. It would also expose
  nothing new: the repo is public under MIT.
