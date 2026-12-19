# What the paper books' trading costs leave out (2026-12-14)

**In short:** The paper books charge 0.05% on each unit of position bought or sold, the same in every
market. The aim was to check that figure against bid-ask spreads estimated from the stored daily
prices. That could not be done: daily bars cannot resolve spreads this small in any of our markets.
The study did find a cost the books leave out entirely, the share-trading taxes in London,
Johannesburg, Paris and Zurich. With them added, three of the nine taxed books lose money: the
London daily and long-only books and the Zurich daily book. It also found that on about a fifth of
JSE sessions the stored open price lies outside that day's high–low range.

**Status: measured 2026-12-14 on prices to 2026-12-11; read-only.** The taxes are built into the
books and the gate's backtest by PR #241, to
[specs/transaction-taxes.md](../specs/transaction-taxes.md). The stored books leave them out until
the first rebuild after it merges.

## What the books charge

`COST_PER_TURNOVER = 0.001` in [portfolio.py](../../src/quantpulse/ml/portfolio.py) is charged per
unit of *one-way* turnover. The books define turnover as half the summed position change. On all
21,594 trading book-days the ratio of summed change to stored turnover was 1.998 to 2.003; the
spread comes from rounding in the stored weights. So each unit bought or sold costs **0.05%**, a
0.1% round trip. That equals paying half of a 0.1% bid-ask spread, with no fees and no taxes. The
monthly backtest the promotion gate reads charges the same: 0.0005 commission plus 0.0005 slippage
per unit of one-way turnover, in [backtest.py](../../src/quantpulse/ml/backtest.py).

## Spreads from daily bars: inconclusive

The main estimator was EDGE (Ardia, Guidotti and Kroencke,
[JFE 2024](https://doi.org/10.1016/j.jfineco.2024.103916)). Corwin–Schultz
([JF 2012](https://doi.org/10.1111/j.1540-6261.2012.01729.x)) and Abdi–Ranaldo
([RFS 2017](https://doi.org/10.1093/rfs/hhx084)) were run as cross-checks. All three were ported
from the authors' MIT-licensed reference code ([eguidotti/bidask](https://github.com/eguidotti/bidask)).

**The port works.** On simulated prices with a known spread (100 runs of 250 days at 2% daily
volatility), EDGE's squared estimates, pooled and then rooted, recovered a true 0.05% as 0.07% and
0.2% as 0.205%. Corwin–Schultz read about 0.8% for any true spread below 0.5%, and Abdi–Ranaldo was
too noisy to use at these sizes.

**The data does not.** Pooled full spreads over all stock-years from 2018 to 2026:

| Market | EDGE | EDGE, bad opens blanked | Abdi–Ranaldo | Corwin–Schultz |
|---|---|---|---|---|
| XNYS | 0.48% | 0.48% | 0.54% | 0.58% |
| XLON | 0.27% | 0.26% | 0.16% | 0.59% |
| XSWX | 0.09% | 0.09% | −0.43% | 0.50% |
| XETR | −0.28% | −0.28% | −0.44% | 0.58% |
| XPAR | −0.22% | −0.22% | −0.33% | 0.53% |
| XAMS | −0.35% | −0.35% | −0.49% | 0.58% |
| XJSE | 1.09% | 0.70% | 0.41% | 0.88% |

These numbers cannot be real spreads:

- Three markets have negative estimates, which a real spread cannot be.
- NYSE reads 0.48%, while large US stocks quote about 0.01–0.03%.
- Single years swing by up to ±0.9% (2020 most of all).

Yahoo's daily bars carry biases of a few tenths of a percent, different for each market and year.
That is larger than the 0.1% being tested. **The flat cost is neither confirmed nor refuted.** Don't
re-run this method on these markets.

## JSE opening prices lie outside the day's range

On 15% of stored JSE sessions the open is above that day's high or below its low. Half of
these are above the high, and the median distance outside the range is 0.31%. By year the rate is
0.1% in 2018, 5% in 2019, about 20% in each year from 2020 to 2025, and 12% in 2026. Every other
market is at 0.07% or below.

- Blanking those opens cuts the JSE's EDGE estimate from 1.09% to 0.70%.
- No model feature reads the open price, so the models are unaffected.
- The cause has not been traced.

## Transaction taxes

Read on official pages, 2026-12-14:

| Market | Tax | Rate | Applies to |
|---|---|---|---|
| XLON | Stamp duty reserve tax | 0.5% of purchases | UK-registered companies and foreign companies with a UK share register ([GOV.UK](https://www.gov.uk/tax-buy-shares/buy-shares-electronically)) |
| XJSE | Securities transfer tax | 0.25% of purchases | Every listed share, foreign companies listed in South Africa included; in force since 2008-07-01 ([SARS](https://www.sars.gov.za/types-of-tax/securities-transfer-tax/)) |
| XPAR | Taxe sur les transactions financières | 0.3% of purchases, 0.4% from 2025-04-01 | Companies with their head office in France and a market value above €1bn ([BOFiP rate](https://bofip.impots.gouv.fr/bofip/7575-PGP.html), [the 2025 rise](https://bofip.impots.gouv.fr/bofip/14605-PGP.html/ACTU-2025-00034), [scope](https://bofip.impots.gouv.fr/bofip/7570-PGP.html)) |
| XSWX | Umsatzabgabe (transfer stamp duty) | 0.15% on Swiss securities, half from each party: 0.075% of every purchase and every sale | Only when a Swiss securities dealer is a party or intermediary ([ESTV](https://www.estv.admin.ch/de/umsatzabgabe-kurz-erklaert)) |

New York, Frankfurt and Amsterdam have no such tax. The US SEC fee on sales is about 0.003%.

The UK exempts ETFs
([HMRC's manual](https://www.gov.uk/hmrc-internal-manuals/stamp-taxes-shares-manual/stsm101065)).
South Africa's tax covers shares in a company and members' interests in a close corporation
([SARS](https://www.sars.gov.za/faq/faq-what-constitutes-a-security-for-the-purpose-of-securities-transfer-tax/)),
and a unit in an ETF run as a collective investment scheme is neither. A
[JSE notice](https://clientportal.jse.co.za/Content/JSEHotlinesItems/JSE%20Service%20Hotline%202115%20BDA%20Tax%20Free%20Savings%20and%20Investment%20Account%20(TFSA).pdf)
lists ETFs as exempt.

These taxes fall on the trade: the market's country charges them whoever the buyer is. Taxes on
the investor's own gains, income and dividends depend on where the investor lives and the kind of
account, and nothing here counts them.

Charged on the books' own trades, 2018 to 2026, at each market's rate on every ticker (annual
figures are arithmetic; "after taxes" means after these transaction taxes only):

| Book | Units traded a year | Paper return a year | Taxes a year | After taxes |
|---|---|---|---|---|
| XLON daily | 70 | 4.0% | 17.6% | −13.6% |
| XLON long-only | 104 | 13.1% | 26.1% | −13.0% |
| XLON horizon | 9 | 7.5% | 2.3% | 5.2% |
| XSWX daily | 141 | 4.4% | 10.6% | −6.2% |
| XSWX long-only | 142 | 15.9% | 10.7% | 5.2% |
| XSWX horizon | 16 | 17.8% | 1.2% | 16.6% |
| XJSE daily | 116 | 19.0% | 14.5% | 4.5% |
| XJSE long-only | 107 | 36.9% | 13.4% | 23.5% |
| XJSE horizon | 14 | 28.5% | 1.7% | 26.8% |

Paris has no book yet: none of its candidates has been promoted.

Charging every ticker overstates the taxes a little:

- Four of the forty London names and four of the forty Paris names are registered abroad.
- Each market's benchmark ETF is exempt.
- Swiss duty is due only through a Swiss broker.

The user chose the simpler upper bound on 2026-12-14.

## What this does not show

- That 0.05% is the right charge for the spread. The data cannot tell 0.02% from 0.2%.
- What execution would cost. The books fill at the close, where an order placed in the closing
  auction pays no spread. They ignore that a signal computed after the close can only trade the
  next day.
- Anything about the models: features, labels and IC are untouched by costs.

Evidence: `~/quantpulse-experiments/spread-estimate-asof-2026-12-11/` (`run.py`, `results.md`, the
read-only inputs and every output). Reproduce with `python run.py --selftest` and then
`python run.py --as-of 2026-12-11`, using quantpulse's own `.venv`.
