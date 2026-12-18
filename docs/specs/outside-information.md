# Spec: does outside information add skill?

**In short:** a measurement, with its rules fixed before it runs, of whether two kinds of outside
information make the model rank stocks better:

- **attention:** how much more than usual a company's Wikipedia article was read last week;
- **exposures:** how strongly each stock moves with the dollar, oil, gold and US interest rates,
  which is the route by which global politics reaches a model that ranks stocks against each other.

In every market, the model is refitted with and without each kind about 68 times, from 2021 to
2026. Each refit is scored on the 21 sessions that follow it, which the fit never saw. Nothing in
production changes: whether to adopt either kind is a later decision.

Source:

- [ADR 0007](../adr/0007-research-branch-evidence-not-instructions.md), decision 1: research data
  is "never a model input: not before the shadow verdict is read, and after it only through a
  pre-registered measurement ... showing that it adds skill". This spec is that pre-registration.
  It changes no model input, so it can run before the verdict; only adoption has to wait.
- [measurement.md](../measurement.md), whose rules this follows: pair the comparison, average
  seeds within an origin, tile the period with a short stride, give the test a negative control,
  and merge the rules to `main` before the run.
- [The roadmap](../roadmap.md), "Next", item 7: richer features, "fundamentals, cross-asset",
  only once measured.
- [The feature ablation](../findings/feature-ablation-and-pruning.md): on one holdout, the noise
  floor for a feature's effect was 0.0375 IC on the NYSE and 0.0228 on the JSE, so effects of the
  size outside information plausibly has could not be seen.
- The user, 2026-12-14: test outside information, and get past the noise to a result soon.

## Why this can resolve what earlier sweeps could not

Three choices, each from the rules above:

1. **Paired.** Every arm of one refit uses the same rows, labels, parameters and seed, so the noise
   they share cancels in the difference.
2. **Many windows that do not overlap.** One holdout is one sample of the market. Here each market
   gives about 68 forward windows of 21 sessions, back to back from 2021 to 2026.
3. **Pooled.** The decision rests on one figure per kind across all seven markets (about 475
   windows), not on fourteen separate tests. Its error is measured from how the markets move
   together, not assumed from their being independent: the origins fall in the same months and the
   factors are common to all seven.

The run reports the smallest effect it could have resolved. If that is larger than the effect,
the answer is "not resolved", and the report says what it would take.

## Terms

- **Market**: one of the seven in `EXCHANGES`. The study runs each market on its own, as training
  does.
- **Row**: a `(ticker, date)` of a market's training frame, as `build_dataset` builds it.
- **Origin**: an index into the market's sorted labelled dates, from `tuning_budget.rolling_origins`
  with a step of 21 and every origin kept. Its **origin date** is the date at that index.
- **Forward window**: the first 21 labelled dates on or after the origin date. An origin whose
  window has fewer than 21 dates is dropped.
- **Group**: `attention` (the column `attention_cs_rank`) or `exposures` (the columns
  `beta_usd_cs_rank`, `beta_oil_cs_rank`, `beta_gold_cs_rank`, `beta_rates_cs_rank`).
- **Arm**: the columns a fit uses. `base` is the market's production columns,
  `feature_columns_for(code)`. `attention` and `exposures` add their group's columns to base.
  `attention_placebo` and `exposures_placebo` add the same columns, shuffled (P8).
- **Cell**: one market, origin and seed. Every arm of a cell is fitted.
- **Forward IC**: the mean over a forward window's dates of the per-date Spearman correlation
  between prediction and label, as `metrics.information_coefficient` computes it.
- **Holdout IC**: the same over the holdout `train_final_model` sets aside, which is the gate's own
  measure.
- **Contrast**: an arm's IC minus another arm's IC in the same cell.

## The inputs

Every value dated `t` uses only data dated before `t`. The model scores at the close of session `t`,
and a day's Wikipedia views and a factor's close are not complete until after some markets close.

**Attention.** For a ticker and a date `t`, using the ticker's rows in `page_views` whose `article`
equals the article of its latest row dated on or before `t − 1`:

- the **window** is the views dated `t − 7` to `t − 1` (calendar days), and needs at least 5 days;
- the **baseline** is the views dated `t − 97` to `t − 8`, and needs at least 60 days;
- the value is `ln((mean of the window + 1) / (median of the baseline + 1))`, or missing when
  either count is short.

This is the dashboard's attention ratio (`fct_attention`) one day earlier, with the same 60-day
rule, the same article rule, and `+ 1` so a zero median cannot divide. ETFs and stocks without an
article have no value.

**Exposures.** For each ticker, each of its rows `s` is paired with the row five rows earlier in
that ticker's own rows, `s0`, as the existing features count rows. For that pair:

- the stock's return is `ln(close(s) / close(s0))`;
- the market's return is the same for the market's benchmark ticker (`Exchange.benchmark`), on the
  same two dates, and missing if either bar is missing;
- each factor's move is `ln(F(s) / F(s0))`, where `F(d)` is the factor's last close dated on or
  before `d`. For the US 10-year yield it is the change `F(s) − F(s0)`, since a yield is not a
  price.

The factors are the same for every market except the dollar:

| Factor | Yahoo ticker | Meaning |
|---|---|---|
| `usd` | `DX-Y.NYB` (XNYS), `ZAR=X` (XJSE), `GBP=X` (XLON), `EUR=X` (XETR, XPAR, XAMS), `CHF=X` (XSWX) | The dollar strengthening against the market's currency |
| `oil` | `BNO` | Brent crude, through a fund, to avoid futures roll jumps |
| `gold` | `GLD` | Gold, through a fund |
| `rates` | `^TNX` | The US 10-year Treasury yield |

A factor's **exposure** at date `t` is the slope on the factor in an ordinary least-squares fit of
the stock's return on the market's return and that factor's move, over the ticker's last 250 pairs
ending at the row before `t`. It is missing with fewer than 200 complete pairs, or when the two
regressors are collinear in the window. Each factor gets its own fit, so each exposure is the
stock's sensitivity to that factor beyond what the market explains.

The two regressors are **collinear** in a window when either has zero variance over its complete
pairs, or when the absolute Pearson correlation between them is at least 0.999.

**Ranks.** Each value is replaced by its percentile rank among the market's tickers on the same
date (`rank(pct=True)`, as the existing `*_cs_rank` features do). A missing value stays missing,
and LightGBM handles it as missing.

## The design

- **Data.** Each market's stored bars, `page_views` and factor bars, all cut at `as_of`. The
  registered run uses `as_of = 2026-12-11`.
- **Panel at an origin.** Rebuilt from the market's bars dated before the origin date: features
  with `compute_features`, labels with `make_forward_returns`, as production builds them on that
  day. Measurement.md's rule "refit a past model on the bars it saw" is why this does not cut
  today's frame instead.
- **Fit.** `train_final_model(panel, columns, fixed_default(ceiling), cfg)` with the market's
  learning-rate ceiling, the pipeline's defaults, and seeds 42 and 7 (`fixed_defaults.FIXED_SEEDS`).
  Fixed parameters, not the tuner: tuning was measured as largely decorative here, and it would
  multiply the run's cost by sixty.
- **Scores.** Each fit's forward IC and holdout IC.
- **Outside inputs once per market.** Attention and exposures are computed once from the data cut
  at `as_of` and joined to each panel's rows on `(ticker, date)`. Since every value uses only data
  dated before its row (P3, P6), this equals computing them at each origin, at a fraction of the
  cost.
- **Within an origin**, each arm's ICs are averaged over the two seeds first. The origin is the
  sample, not the fit.

## The decision rule

For each group, and against each comparison arm:

1. **Per market:** the contrast per origin; its mean; a Newey–West standard error with lag 3
   (`metrics.newey_west_se`); `t = mean / se`. Its halves are the mean contrast over its first
   `n // 2` origins by date and over the rest. A market with no origins has a missing mean, error
   and `t`, is "not resolved", and is left out of everything pooled below. The **pooled markets**
   are the markets passed that have at least one origin: all seven in the registered run, `k` of
   them in general.
2. **Monthly series:** each origin is placed in the calendar month of its origin date. For each
   month, a market's value is the mean of its contrasts at origins in that month, and the month's
   **pooled value** `c_m` is the mean of those values over the markets with an origin in it. The
   months with at least one origin, in date order, form the pooled series.
3. **Pooled:** `D` is the mean of the pooled series.
   - `se_months` is `newey_west_se` of the pooled series with lag 3. It measures the error from the
     data, so markets that move together widen it.
   - `se_independent` is `sqrt(sum of the k per-market squared standard errors) / k`, the error if
     the markets were independent.
   - `SE_D` is the larger of the two, and `t_D = D / SE_D`. Taking the larger keeps a negative
     correlation between markets, which nothing here predicts, from narrowing the error. When
     either is missing, `SE_D` is missing, so `t_D` is missing and the label is "not resolved".
   - `cross_corr` is reported beside them: the mean, over every pair of pooled markets (21 in the
     run), of the Pearson correlation of the two markets' monthly values over the months both have.
     A pair is left out when it shares fewer than 12 months or when either market's values are
     constant over those months. With no pair left, it is missing.
   - With no pooled market, the pooled series is empty and `D`, both errors, `t_D` and the halves
     are missing: "not resolved".
4. **Halves:** `D` over the pooled series' first half of months (the first `n // 2`) and over the
   rest.
5. **Label:**
   - **shown to help** when `t_D ≥ 2.0` and both halves are above 0;
   - **shown to hurt** when `t_D ≤ −2.0` and both halves are below 0;
   - **not resolved** otherwise, including whenever `t_D` or a half is missing.

   A `t` is missing, never infinite, when its standard error is 0 or missing (for example a group
   whose columns are all missing in a market, so every contrast is 0).
6. **Smallest resolvable effect:** `2 × SE_D`, reported with every label.

If `cross_corr` is above 0, the report says so and gives `se_months / se_independent`, how much
the independence assumption would have understated the error. The label already uses the larger
error, so a positive correlation changes no rule.

The primary contrast is the group's arm minus `base`, on forward IC. The group's placebo minus
`base` is its **negative control**. A single shuffle labelled "shown to help" by chance has a
false-alarm rate of about 2.3% per group (one-sided, t 2.0).

- The control is reported in rows of its own (`role = "placebo"`), always against `base`, beside
  the group's rows (`role = "group"`).
- If a group's pooled forward-IC control is **shown to help**, the evaluation is suspect. Every
  `role = "group"` row of that group, for every scope and both measures, is then computed on its arm
  minus its placebo instead (`against = "placebo"`), and the report says so. The control's own rows
  do not change. Before the finding is written, the run is checked for a defect. No other row
  triggers the switch.
- Per-market labels are reported for every group and are **exploratory**. Fourteen tests at t 2.0
  expect about 0.3 false "helps", so they never change a group's label.
- Holdout IC contrasts are reported beside forward IC and never decide anything. They show what the
  gate would see.

**Expected, written before the run:** both groups "not resolved". Published work on search
attention (Da, Engelberg and Gao, 2011) found it pushes prices up for a few weeks and then reverses,
so at 21 days its sign is unclear. Exposures describe
risk, and help a ranking only if factor moves persist or the model finds interactions. A result
matching this expectation is still a result: it bounds the effect by the smallest resolvable size.

## What each outcome leads to

- **Shown to help:** a separate spec proposes the group for **every** market, not the markets that
  scored best, since choosing markets by result is selecting on the outcome. Adoption is the user's
  decision, comes after the shadow verdict, and still passes the promotion gate like any candidate.
  It needs the factor bars stored daily, which this spec does not build.
- **Not resolved:** the report gives the smallest resolvable effect and what it would take. The same
  period is not re-run with different definitions. A new definition is a new pre-registration and a
  new test, preferably on a period this run has not read.
- **Shown to hurt:** recorded, and the group is not proposed.

## Properties

Production is untouched:

- **P1.** `FEATURE_COLUMNS`, `FEATURE_VERSION`, `compute_features`, `build_dataset` and
  `feature_columns_for` return what they return today for every market. No module under
  `quantpulse/ml/` (except `outside_information.py`), `quantpulse/orchestration/` or
  `quantpulse/api/` imports `quantpulse.features.outside` or `quantpulse.ml.outside_information`.

Attention (`attention_log_ratio`):

- **P2.** The value equals the formula above, for the article rule, the 5-day window minimum and the
  60-day baseline minimum.
- **P3.** Changing, adding or removing any `page_views` row dated `t` or later leaves the value at
  `t` unchanged.
- **P4.** Rows of another article do not enter the value. A ticker whose article changed has no
  value until 60 baseline days of the new article exist.

Exposures (`factor_exposures`):

- **P5.** On data where the stock's return is exactly `a + b_m × market + b_f × factor` with
  regressors that are not collinear, the exposure equals `b_f` to within `1e-9`.
- **P6.** Changing any stock, benchmark or factor value dated `t` or later leaves the exposure at
  `t` unchanged.
- **P7.** A factor value is its last close dated on or before the date it is needed for. A factor
  bar dated later is never used. `^TNX` enters as a change, every other factor as a log return.
  Fewer than 200 complete pairs, or collinear regressors, give a missing value, never an error.

The arms:

- **P8.** `permute_within_date(frame, columns, seed)` moves each date's rows' values of `columns`
  together, as one block per row, to other rows of the same date. Per date, the multiset of value
  blocks (missing included) is unchanged. The other columns are unchanged, the same seed gives the
  same result, and the input frame is not modified.
- **P9.** `rank_within_date` gives each value its percentile rank among that date's rows, in
  `(0, 1]`, and leaves missing values missing.
- **P10.** Within a cell, every arm trains on the same rows, labels, parameters and seed, and
  scores the same forward rows. They differ only in the added columns. `base` uses exactly
  `feature_columns_for(code)`.

Origins, windows and data:

- **P11.** Origins are `rolling_origins(len(dates), cfg, 21, n)` with `n` at least the number of
  dates, over the market's labelled dates cut at `as_of`. Each forward window is the first 21
  labelled dates on or after its origin date. Consecutive windows share no date, and an origin with
  a short window is dropped. A market whose dates are too few for `rolling_origins` (it raises
  `ValueError`) is a market with no origins: the run goes on without it, and `run.log` names it.
  Any other error stops the run, including a `ValueError` from a fit or anything after
  `rolling_origins`.
- **P12.** An origin's panel is built from bars dated before its origin date, so no row of it, label
  included, depends on a bar dated on or after the origin date.
- **P13.** Adding, changing or removing any price, page-view or factor row dated after `as_of` in
  the frames passed to `outside_information` leaves both of its outputs (cells and summary)
  unchanged.

Statistics and labels:

- **P14.** Seeds are averaged within an origin before any standard error is taken. Per-market
  standard errors are `newey_west_se(contrasts, max_lag=3)`.
- **P15.** `pooled(contrasts, market_ses)` returns the decision rule's monthly series, `D`,
  `se_months`, `se_independent`, `SE_D`, `t_D`, `cross_corr` and halves, as defined there.
  `SE_D` is never below `se_independent`. When every market has one origin in each of the same
  months and identical contrasts, `se_months` equals each market's own standard error. If those
  months number at least 12 and the contrasts vary from month to month, `cross_corr` is 1.0.
- **P16.** `label(t, first_half, second_half)` returns exactly the labels of the decision rule.
  `t` of 2.0 with both halves positive is "shown to help". `t` of 2.0 with a half at 0 is "not
  resolved", as is `t` of 1.99. A `t` or half that is NaN gives "not resolved". A `Contrast` whose
  `std_error` is 0 has a NaN `t` and is "not resolved".
- **P17.** The summary has one row per scope, group, role (`"group"` or `"placebo"`) and measure.
  When a group's pooled forward-IC `role = "placebo"` row is labelled "shown to help", every
  `role = "group"` row of that group (every scope, both measures) is computed against the placebo
  and says so (`against = "placebo"`). Otherwise they are computed against `base`. `role =
  "placebo"` rows are always against `base`. No other row triggers the switch, and per-market rows
  never change a pooled row.

The command:

- **P18.** `quantpulse outside-info` requires `--as-of` and `--out`. It refuses to run when `--out`
  already holds a `summary.csv`, so a finished run is never silently overwritten. It reuses
  `inputs/factor_bars.csv` in `--out` when present, rather than fetching again: the fetcher is not
  called. A run that reuses that file gives the same `cells.csv` and `summary.csv` as the run that
  wrote it (its dates are read back as `datetime.date`, as the fetch returns them). A factor
  series that comes back empty makes `fetch_factor_bars` raise, which stops the run before any
  fit: `train_final_model` is not called.
- **P19.** It writes, into `--out`: `inputs/factor_bars.csv`; `cells.csv` (one row per market,
  origin, seed and arm, with origin date, forward IC and holdout IC), written as each market
  finishes, so if a later market fails `cells.csv` already holds every finished market's rows. A
  run starts `cells.csv` empty, so a rerun leaves each market, origin, seed and arm in it once;
  `summary.csv` (one row per scope, group, role and measure, with every field of `Contrast`); and
  `run.log` (as-of, commit, per-market origin dates, seconds). The commit is the value of the
  environment variable `QUANTPULSE_COMMIT`. When it is unset or empty, `run.log` says `commit:
  unknown` and the run goes on.
- **P20.** Tests never touch the network or a database. Factor bars, prices and page views come
  through the seams the Interface names.

## Interface

```python
# quantpulse/features/outside.py (new; nothing in production imports it, P1)
ATTENTION_COLUMNS: tuple[str, ...] = ("attention_cs_rank",)
EXPOSURE_COLUMNS: tuple[str, ...] = (
    "beta_usd_cs_rank",
    "beta_oil_cs_rank",
    "beta_gold_cs_rank",
    "beta_rates_cs_rank",
)
USD_TICKERS: dict[str, str]  # market code -> the dollar's Yahoo ticker, as tabled above
FACTOR_TICKERS: dict[str, str]  # {"oil": "BNO", "gold": "GLD", "rates": "^TNX"}
LEVEL_FACTORS: frozenset[str]  # {"^TNX"}: changes, not log returns


# keys: columns ticker and date (datetime.date), one row per value wanted. The result has keys'
# index, one value per row, NaN where there is none.
def attention_log_ratio(page_views: pd.DataFrame, keys: pd.DataFrame) -> pd.Series: ...
# factor_bars: fetch_factor_bars' output, in fetch_daily_bars' long shape (ticker = the Yahoo
# ticker, date, close; other columns allowed), one frame for every market. factors: factor name
# -> Yahoo ticker, e.g. {"usd": USD_TICKERS[code], **FACTOR_TICKERS}.
def factor_exposures(
    bars: pd.DataFrame, benchmark: str, factor_bars: pd.DataFrame, factors: dict[str, str]
) -> pd.DataFrame: ...  # ticker, date, beta_usd, beta_oil, beta_gold, beta_rates
def rank_within_date(frame: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame: ...
def permute_within_date(frame: pd.DataFrame, columns: Sequence[str], seed: int) -> pd.DataFrame: ...
def outside_features(
    bars: pd.DataFrame, page_views: pd.DataFrame, factor_bars: pd.DataFrame, exchange: str
) -> pd.DataFrame: ...  # ticker, date, ATTENTION_COLUMNS + EXPOSURE_COLUMNS


# quantpulse/ml/outside_information.py (new)
ARMS = ("base", "attention", "attention_placebo", "exposures", "exposures_placebo")
STEP_SESSIONS = 21
MAX_LAG = 3
REGISTERED_AS_OF = "2026-12-11"


@dataclass(frozen=True)
class Contrast:
    scope: str  # "pooled" or a market code
    group: str  # "attention" or "exposures"
    role: str  # "group": the group's arm; "placebo": its placebo arm, the negative control
    against: str  # "base" or "placebo"; always "base" when role is "placebo"
    measure: str  # "forward_ic" or "holdout_ic"
    mean: float
    std_error: float
    t: float
    n_origins: int
    n_favour: int  # origins where the contrast is above 0
    first_half: float
    second_half: float
    autocorr: float  # lag-1 autocorrelation of the per-origin contrasts
    smallest_resolvable: float  # 2 × std_error
    label: str  # "shown to help", "shown to hurt" or "not resolved"
    exploratory: bool  # True for every per-market row
    n_months: int | None  # pooled rows: months in the pooled series; per-market rows: None
    se_months: float  # pooled rows only; NaN on per-market rows
    se_independent: float  # pooled rows only; NaN on per-market rows
    cross_corr: float  # pooled rows only; NaN on per-market rows or when missing


@dataclass(frozen=True)
class Pooled:
    series: pd.Series  # c_m, indexed by month (pd.Period, freq "M"), in date order
    mean: float  # D
    se_months: float
    se_independent: float
    std_error: float  # SE_D, the larger of the two
    t: float  # NaN when std_error is 0 or NaN
    cross_corr: float
    first_half: float
    second_half: float


# contrasts: one row per market and origin, seeds already averaged:
# market, origin_date, contrast. market_ses: each market's newey_west_se.
def pooled(contrasts: pd.DataFrame, market_ses: Mapping[str, float]) -> Pooled: ...
def label(t: float, first_half: float, second_half: float) -> str: ...


class EmptyFactorSeries(ValueError): ...


# fetch=None means this module's fetch_daily_bars, looked up when called.
# Raises EmptyFactorSeries, naming the ticker, when any series comes back empty.
def fetch_factor_bars(
    start: dt.date, end: dt.date, fetch: Callable[..., pd.DataFrame] | None = None
) -> pd.DataFrame: ...
# bars (load_price_bars, every market, to as_of) and page_views rows, both to as_of
def load_inputs(engine: Engine, as_of: str) -> tuple[pd.DataFrame, pd.DataFrame]: ...
# on_market(code, cells) is called once per market, with that market's cells, as soon as the
# market is finished and before the next one starts.
def outside_information(
    as_of: str,
    bars: pd.DataFrame,  # as load_price_bars returns: ticker, date, exchange, OHLCV
    page_views: pd.DataFrame,  # as the page_views table: ticker, date, article, views
    factor_bars: pd.DataFrame,
    exchanges: Sequence[str] = tuple(EXCHANGES),
    seeds: tuple[int, ...] = FIXED_SEEDS,
    on_market: Callable[[str, pd.DataFrame], None] | None = None,
) -> tuple[pd.DataFrame, list[Contrast]]: ...  # cells, summary
```

The command: `quantpulse outside-info --as-of 2026-12-11 --out <dir>`. It imports
`quantpulse.ml.outside_information` inside the command, as the other study commands do, and calls
that module's `get_engine`, `load_inputs`, `fetch_factor_bars` and `outside_information` through it
when it runs. It is the only caller of `load_inputs`, and it appends each market's cells to
`cells.csv` from `on_market`.

Pooled rows of `Contrast`: `n_origins` and `n_favour` are summed over the pooled markets,
`std_error` is `SE_D`, `t` is `t_D`, `first_half` and `second_half` are the pooled halves, and
`autocorr` is the lag-1 autocorrelation of the pooled series.

**Seams for the tests.**

- **Data.** Prices and page views reach the study only as `outside_information`'s `bars` and
  `page_views` frames, and factor bars as `factor_bars`. Nothing in it reads a database or the
  network, so a test passes synthetic frames. `outside_information` cuts every frame at `as_of`
  itself (P13); `load_inputs`'s own bounds are not relied on.
- **The command.** A test of `quantpulse outside-info` replaces the module's `get_engine` and
  `load_inputs` with stubs that return synthetic frames, and either its `fetch_daily_bars` (which
  `fetch_factor_bars` looks up when called) or its `fetch_factor_bars` with a recorder. With the
  fits recorder below, that shows whether the fetcher ran, that no fit ran (P18), and what
  `cells.csv` holds when a later market's fit raises (P19).
- **Fits.** The module calls `train_final_model` through its own module attribute
  (`quantpulse.ml.outside_information.train_final_model`), as the pipeline does. A test replaces
  it with a recorder that notes, per call, the frame's `(ticker, date)` rows and labels, the
  `feature_cols`, the `params` and `cfg.seed`, and returns a stand-in model and holdout. That is
  how P10 compares the arms of a cell.
- **Scores.** Every prediction, forward and holdout, is the returned model's
  `predict(frame[feature_cols])`, so the stand-in model's `predict` both controls the ICs and
  records which rows each arm scored.

## Examples

- **E1, attention.** Article "Anglo American plc" for every day. The baseline days `t − 97` to
  `t − 8` read 100 views each, and `t − 7` to `t − 1` read 200 each. The value is
  `ln(201 / 101) = 0.6882`. Changing the views on `t` to 10,000 leaves it at 0.6882 (P3).
- **E2, a rename.** The article changes to "Anglo American" on `t − 30`. The rows before then
  belong to the old article, so the new one has 23 baseline days (`t − 30` to `t − 8`) and no
  value (P4).
- **E3, an exposure.** 300 rows where the stock's return is exactly `0.001 + 0.8 × market +
  1.5 × usd`, with market and dollar moves drawn independently. `beta_usd` at the last row is 1.5
  to within `1e-9` (P5).
- **E4, the placebo.** On a date with rows A `(0.1, 0.2)`, B `(0.5, nan)` and C `(0.9, 0.4)`, a
  shuffle gives each row one of the three pairs, each pair used once. Rows of other dates are
  untouched (P8).
- **E5, pooled.** Seven markets each have one origin in each of the same months, mean 0.004 and
  standard error 0.003. So `D = 0.004` and `se_independent = 0.003 / √7 = 0.00113`.
  - If the monthly series gives `se_months = 0.0016`, then `SE_D = 0.0016` and `t_D = 2.5`. With
    both halves above 0 the label is "shown to help", and the smallest resolvable effect is 0.0032.
  - If every market has one origin in each of the same months (at least 12) and identical
    contrasts that vary from month to month, the pooled series is each market's own, so
    `se_months = 0.003`, `cross_corr = 1.0` and `t_D = 1.33`: "not resolved". Assuming
    independence would have reported `t_D = 3.53` (P15, P16).
- **E6, a failed control.** The attention placebo's pooled forward-IC row (`role = "placebo"`)
  has `t = 2.1` with both halves positive. Every `role = "group"` attention row, per market and
  pooled, forward and holdout, is then computed as attention minus its placebo, with
  `against = "placebo"`. The placebo's own rows stay against `base` (P17).

## Running it

- **Not before the merge.** The rules are fixed by merging this spec to `main` first, as
  measurement.md requires. Until then nothing runs on real data, smoke tests included: tests use
  synthetic frames. A real-data peek before the full run must be recorded in this spec first.
- **Where.** In a throwaway container from the pipeline image, never inside `dagster-daemon`, and
  not while a weekly retrain runs.
- **The registered run.**
  `quantpulse outside-info --as-of 2026-12-11 --out ~/quantpulse-experiments/outside-information-asof-2026-12-11`,
  in a pipeline image built from the `main` commit that holds this spec's code, with
  `QUANTPULSE_COMMIT` set to that commit (P19).
- **The result** goes in a new finding, `docs/findings/outside-information.md`, in its own pull
  request. It holds the summary, the smallest resolvable effects, the labels, and the outcome this
  spec says follows. Run on 2026-12-17: [the finding](../findings/outside-information.md).

## Docs that change with the code

- [The roadmap](../roadmap.md), "Next", item 7: a line pointing here.
- `CLAUDE.md`, the map's `ml/` list: `outside_information` beside the other studies, with "never
  imported by production (P1)".

## Out of scope

- **Adopting anything.** No production feature, training code, gate rule or book changes.
- **Storing factor bars daily.** The run fetches them once into its own folder. Daily storage
  comes only with an adoption spec.
- **News text, its tone, and GDELT.** GDELT's API refused requests again on 2026-12-14
  (HTTP 429). Its raw entity files run about 430 MB a day (one 15-minute file measured 4.5 MB),
  about 1.4 TB back to 2018.
- **Scoring past headlines with a language model.** A model trained after the headline can know
  what followed it, and its knowledge of the company distracts it
  ([Glasserman & Lin, 2023](https://arxiv.org/abs/2309.17322)). ADR 0004 also keeps language
  models from writing the project's judgements.
- **Earnings announcements and surprises.** A separate measurement, US only.
- **Choosing markets, factors or windows by result**, and tuning inside the study.
- **Labels on the session calendar** (roadmap item 6). Both arms share whatever labels production
  builds, so the comparison stays paired either way.
- **Wikipedia in other languages.** The stored views are English only.

## Open questions

None.
