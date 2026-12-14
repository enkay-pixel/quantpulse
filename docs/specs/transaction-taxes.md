# Spec: transaction taxes in trading costs

**In short:** the paper books and the promotion gate's backtest charge each market's share-trading tax
on top of the flat trading cost:

- London: 0.5% of every purchase;
- Johannesburg: 0.25% of every purchase;
- Paris: 0.3% of every purchase, 0.4% from 2025-04-01;
- Zurich: 0.075% of every purchase and every sale.

New York, Frankfurt and Amsterdam have no such tax, so nothing they report changes.

Source: [findings/trading-costs.md](../findings/trading-costs.md), for the rates, their official
sources and the measured effect on the books. Also the comment in `pipeline.train_evaluate_promote`,
"The gate must measure the construction the market actually runs", and
[ADR 0005](../adr/0005-exchange-as-a-first-class-dimension.md), "A registry of markets
(`data/calendar.Exchange`) holds each market's calendar, timezone, close hour, currency, benchmark,
`has_options`, and quantile width". Finally, four decisions by the user, 2026-12-14:

1. A market's rate applies to every stock it trades, including the stocks registered abroad (four
   in London, four in Paris). This is a slight overstatement, chosen over a per-company list.
   Whether the same rate also applies to each market's benchmark ETF, which the books trade like any
   other ticker and which the UK and South African taxes exempt, is not yet the user's decision
   (see Open questions). The spec is written as if it does, because only the database knows which
   tickers are ETFs and the gate scores without one.
2. Zurich pays the Swiss transfer stamp duty, which assumes a Swiss broker.
3. The gate's backtest uses the same taxes as the paper books.
4. This merges only after the 2026-12-19 retrain has been read (see "When this merges").

## Terms

- **Weights**: a mapping from ticker to signed fraction of capital, long above 0 and short below 0,
  as the books store `positions`. A ticker missing from a mapping has weight 0.
- **Trade**: a move from weights `prev` to weights `new`. Each ticker's **change** is `new − prev`.
- **Bought** is the sum over tickers of `max(change, 0)`, and **sold** the sum of `max(−change, 0)`.
  Opening or adding to a long is a purchase, and so is reducing or covering a short.
- **Rates in force** for a market on a date: the pair `(on_buy, on_sell)` from the table below.
- **Tax** of a trade: `on_buy × bought + on_sell × sold`, a fraction of capital.
- **Trade date**: for a book, the snapshot's `date`; for the backtest, the first date of the
  rebalance period, which is the date its weights are formed.
- **One-way turnover**: half the summed absolute change, which is what books and the backtest
  already store as `turnover`. Since `bought − sold` is the change in net exposure, it follows that
  `bought = turnover + Δnet / 2` and `sold = turnover − Δnet / 2`, where `Δnet` is the new net
  exposure minus the previous one.

## The rates

| Market | `on_buy` | `on_sell` | Dates |
|---|---|---|---|
| XLON | 0.005 | 0 | every date |
| XJSE | 0.0025 | 0 | every date |
| XPAR | 0.003 | 0 | before 2025-04-01 |
| XPAR | 0.004 | 0 | from 2025-04-01 |
| XSWX | 0.00075 | 0.00075 | every date |
| XNYS, XETR, XAMS | 0 | 0 | every date |

"Every date" means every date from 2018-01-01 on, since stored prices start 2018-01-02. Earlier
dates are out of scope.

## Properties

Rates:

- **P1.** For every market in `EXCHANGES` and every date from 2018-01-01 on, `tax_rates(code, on)`
  returns exactly the table's pair (compared with `==` to the literals above). XPAR returns
  `(0.003, 0.0)` on 2025-03-31 and `(0.004, 0.0)` on 2025-04-01. `on` may be a `datetime.date` or
  a pandas `Timestamp` at midnight, and the two give the same pair for the same day.
- **P2.** No rate in any market's schedule is negative or as large as 0.01. This guards against
  writing 0.5 where 0.5% is meant.
- **P3.** `Exchange` cannot be constructed without stating its tax schedule (no default), so a
  market added later must state its taxes, even if it has none. `()` means none.
- **P4.** `tax_rates` and `transaction_tax` raise the same `ValueError` that `get_exchange` raises
  for an unknown market code.

The tax of one trade (`transaction_tax`):

- **P5.** It equals `on_buy × bought + on_sell × sold` at the rates in force on the trade date, to
  within 1e-12.
- **P6.** It is never negative. It is zero when `prev == new` and in any market whose rates are both
  zero. In a market whose `on_sell` is zero, it is also zero for a trade that only sells.
- **P7.** It is the sum of each ticker's own tax, so the order of tickers doesn't matter. A ticker
  present in only one of the two mappings counts as weight 0 in the other. Adding a ticker whose
  weight is the same in both mappings changes nothing.
- **P8.** Scaling both mappings by any `k ≥ 0` scales the tax by `k`.
- **P9.** Covering a short from `−w` to 0 is a purchase of `w`. Flipping from `−w` to `+v` is a
  purchase of `w + v`.

Paper books (`build_book`):

- **P10.** Build the same predictions, prices and book configuration for any market `X` and for
  XNYS. The two outputs have identical dates, positions, turnover, gross and net exposure, and
  model version. Each day's `daily_return` for `X` is the XNYS return minus that day's tax, to
  within 1e-12. The day's tax is `on_buy × (turnover + Δnet/2) + on_sell × (turnover − Δnet/2)`,
  at `X`'s rates on that date. `Δnet` is the day's `net_exposure` minus the previous day's, with 0
  before the first day. `equity` compounds those returns from 1.0.
- **P11.** A day on which the book trades nothing (`turnover == 0`, such as a held day in the
  horizon book) pays no tax: its return equals the XNYS book's.
- **P12.** Taxes never change `turnover`, so the flat charge stays `cost_per_turnover × turnover`.

The backtest (`run_backtest`) and the gate's scoring (`score_holdout`):

- **P13.** Run the same panel and configuration with `exchange=X` and with `exchange="XNYS"`. The
  two have the same periods, gross returns and turnover. Each period's net return for `X` is the
  XNYS one minus `(on_buy + on_sell) × turnover`, at `X`'s rates on the period's first date, to
  within 1e-12. This holds whenever every period's weights net to zero, before and after the trade.
  Every long/short period does: it holds when no ticker sits in both legs, which distinct
  predictions within a rebalance date and widths below 0.5 guarantee.
- **P14.** `score_holdout(holdout, width, exchange=X)` returns the same `holdout_ic` for every
  market, because taxes never touch IC. Its `holdout_sharpe`, `holdout_max_drawdown` and
  `holdout_annual_return` are those of
  `run_backtest(holdout, BacktestConfig(long_quantile=width, short_quantile=width, exchange=X))`.
- **P15.** In `train_evaluate_promote` for market `X`, every `score_holdout` and
  `standing_competitor_metrics` call passes `exchange=X`. That covers the candidate, the
  re-scored champion and the momentum baseline, with or without a champion, for every market in
  `EXCHANGES`.
- **P16.** `shadow.record_shadow(engine, session, X)` and
  `baselines.compare_baselines(engine, exchange=X)` score with `exchange=X`.

The books endpoint (`GET /portfolio/books?exchange=X`):

- **P17.** For each book, `annualized_cost_drag` is 252 times the mean, over the book's stored days,
  of `cost_per_turnover × turnover` plus the day's tax. The day's tax is computed from the stored
  `turnover` and `net_exposure` as in P10. `annualized_gross_return` is the annualized return of
  each day's `daily_return` plus that day's flat charge, tax and the borrow that `build_book`
  charged it, so it is the return before every friction the book paid. A book with no short leg
  paid no borrow, so none is added back to it: today the endpoint adds
  `borrow_rate × side_weight / 252` to every book, long-only included (see Open questions).

The type of a date:

- **P18.** `build_book`, `run_backtest` and `score_holdout` return identical results whether the
  input frames' `date` columns hold `datetime.date` values or pandas `Timestamp`s of the same days:
  every field compared exactly, except a book's `date`, which keeps its input's type and is
  compared as the same calendar day. Panels read from Postgres carry the first and tests often build
  the second, and in pandas 2.3 comparing the two either raises or is silently `False`. Under
  both types, an XPAR trade dated 2025-03-31 is taxed at 0.003 and one dated 2025-04-01 at 0.004,
  in a book and in a backtest period that starts on each of those dates.

## Interface

```python
# quantpulse/data/calendar.py
@dataclass(frozen=True)
class TransactionTax:
    since: dt.date   # first trade date these rates apply to, inclusive
    on_buy: float    # fraction of the value bought
    on_sell: float   # fraction of the value sold

# A new Exchange field with no default (P3), entries in increasing `since` order.
# "Every date" in the table is one entry with since=dt.date.min.
Exchange.transaction_taxes: tuple[TransactionTax, ...]

def tax_rates(code: str, on: dt.date) -> tuple[float, float]  # (on_buy, on_sell) in force on `on`

# quantpulse/ml/costs.py (new module)
def transaction_tax(
    prev: Mapping[str, float], new: Mapping[str, float], exchange: str, on: dt.date
) -> float
```

Changed signatures. Each new argument defaults to `DEFAULT_EXCHANGE`, which has no tax, so every
existing caller and test keeps today's results:

- `BacktestConfig(..., exchange: str = DEFAULT_EXCHANGE)`;
- `pipeline.score_holdout(holdout, width, exchange: str = DEFAULT_EXCHANGE)`;
- `baselines.standing_competitor_metrics(holdout, width, exchange: str = DEFAULT_EXCHANGE)`, which
  passes `exchange` on to `score_holdout`.

These keep their signatures but now charge their market's taxes:

- `portfolio.build_book(preds, prices, cfg, exchange)`;
- `portfolio.rebuild_portfolio(engine, session, books=None, exchange=...)`;
- the books endpoint, whose response shape is unchanged.

For P15 and P16, the recorders and stubs are the ones the promotion gate's spec lists (its
Interface section): recorders around `pipeline.score_holdout` and
`pipeline.standing_competitor_metrics`, with `pipeline.build_dataset`,
`pipeline.tune_hyperparameters`, `pipeline.train_final_model`, `pipeline.registry` and the session
stubbed. For the shadow and baselines paths, only their dataset, training, registry and session
access is stubbed in the same way.

## Examples

| # | Market, date | `prev` | `new` | Bought, sold | Tax |
|---|---|---|---|---|---|
| E1 | XLON, any | {} | {A: 0.05, B: −0.05} | 0.05, 0.05 | 0.00025 |
| E2 | XLON, any | {A: −0.05} | {A: 0.05} | 0.10, 0 | 0.0005 (P9) |
| E3 | XSWX, any | {A: 0.05} | {B: 0.05} | 0.05, 0.05 | 0.000075 |
| E4 | XPAR, 2025-03-31 | {} | {A: 0.1} | 0.1, 0 | 0.0003 |
| E5 | XPAR, 2025-04-01 | {} | {A: 0.1} | 0.1, 0 | 0.0004 |
| E6 | XJSE, any | {A: 0.1} | {} | 0, 0.1 | 0 (sale only) |
| E7 | XNYS, any | {A: 0.5} | {B: −0.5} | 0.5, 0.5 | 0 |
| E8 | XETR, any | {} | {A: 0.25, B: 0.25} | 0.5, 0 | 0 |

Book days (P10):

- **E9:** an XLON daily-book day with turnover 0.4 and net exposure 0 before and after
  (long/short) pays a tax of 0.005 × 0.4 = 0.002, beside the flat 0.001 × 0.4 = 0.0004.
- **E10:** the first day of an XJSE long-only book, with turnover 0.5 and net exposure 0 then
  1.0, buys 0.5 + 1.0/2 = 1.0 and pays 0.0025.
- **E11:** a Zurich long/short day with turnover 0.3 pays 0.00075 × (0.3 + 0.3) = 0.00045.

## Docs that change with the code

- **`CLAUDE.md`**, "Paper books": the books charge 0.05% of each unit bought or sold (the flat
  cost), plus their market's transaction tax from `Exchange.transaction_taxes`.
- **The `COST_PER_TURNOVER` comment** in `portfolio.py` says the same. So do the `transaction_cost`
  and `slippage` comments in `backtest.py`, which are per unit of one-way turnover.
- **`configs/glossary.yaml`**: `annualized_cost_drag` means "How much return trading costs and
  transaction taxes take away per year". Regenerate `docs/glossary.md` and
  `web/src/lib/glossary.json` with `scripts/export_glossary.py`.
- **`web/src/components/BookComparisonCard.tsx`**: the verdict that says the cost drag is spent
  "in commissions and slippage" (line 22 on 2026-12-14) names taxes too, as the glossary entry does.
- **`docs/findings/trading-costs.md`**: the status line says the taxes are built, with the PR
  number.

## When this merges

Not before the 2026-12-19 retrain has been read (decision 4), so that the first retrain the new gate
judges is not also the first under new costs. Changing what the gate measures is a rule decision,
so the merge is the user's call.

After the merge:

- The next portfolio rebuild reprices the whole history of every XLON, XJSE and XSWX book, back to
  2018, and the marts that read `daily_return` follow.
- The 2026-12-26 retrain is the first the gate judges with taxes.
- No champion changes before then.
- The shadow verdict reads holdout IC only, which P14 leaves unchanged.
- The stored `holdout_sharpe`, `holdout_max_drawdown` and `holdout_annual_return` of each model
  run, shown in the model history, include taxes in London, Johannesburg, Paris and Zurich from
  the 2026-12-26 retrain on, and earlier runs' do not. A step in that history at that date is the
  change of cost, not a change in the model.
- With P17 as written, the endpoint's `annualized_gross_return` for every long-only book drops by
  about 0.5% a year, the borrow it never paid. In New York, Frankfurt and Amsterdam this is the
  only figure the merge changes.

## Out of scope

- **Taxes on the investor's own gains, income and dividends**, such as capital gains tax. They
  depend on where the investor lives and the kind of account, not on the market traded. The taxes
  here fall on every buyer alike.
- **Per-company and per-fund exemptions** (decision 1). This includes Spain's own tax on IAG, which
  London lists.
- **The flat costs themselves** (`COST_PER_TURNOVER`, `transaction_cost`, `slippage`). The finding
  could neither confirm nor refute them.
- **Rates before 2018.** That includes France's 0.2% (2012–2016) and the tax's absence before
  August 2012.
- **Rates that change later.** A new rate, such as the UK's planned replacement of stamp duty, is a
  spec change.
- **Smaller fees.** The US SEC fee on sales, about 0.003%, and exchange or clearing fees.
- **The benchmark's buy-and-hold return** in the marts: one purchase, not modelled.
- **`cost_sensitivity`** and `quantpulse sensitivity`. Their configuration's default market is
  XNYS, so they are unchanged. The ablation tools read IC only.
- **A day the book forms positions on but drops** for lack of any next-day return. Today that trade
  is never charged, and the spec's tests do not generate such days.
- **Execution itself:** closing-auction fills, next-day trading, and market impact.
- **Re-deciding past promotions, and training.** Nothing a past retrain trained on changes:
  features, labels, tuning and IC are untouched.
- **Rewriting existing tests, with one exception.** Every new argument defaults to a market with
  no tax, so existing tests keep their results. The exception: `tests/unit/test_shadow.py` stubs
  `pipeline.score_holdout` as `lambda h, w: ...`, which cannot take the market that P16 passes, so
  four of its tests fail with a `TypeError` once P16 is built. That stub is changed to accept the
  market (for example `lambda h, w, *args, **kwargs: ...`), with its assertions unchanged, before
  any code is written, in its own commit. No other existing test changes. The spec's tests are new files.

## Open questions

Both are the user's to decide. The spec is written to the recommended answer, so only the named
lines change if the user decides otherwise.

1. **Is each market's benchmark ETF taxed too?** The UK and South Africa exempt ETFs.
   Recommendation: yes, the same rate on every ticker. It is one ticker per market, it keeps
   the rule the user chose for the stocks, and the gate has no way to tell an ETF from a stock.
   If not: decision 1, the Terms and P5, P10 and P13 gain an ETF exemption, and the Interface a way
   to know which tickers are ETFs.
2. **Is P17's borrow added back only where the book paid it?** Recommendation: yes, so a long-only
   book's gross return stops including about 0.5% a year it never earned. If not: P17 keeps adding
   `borrow_rate × side_weight / 252` to every book, and the last line of "When this merges" goes.
