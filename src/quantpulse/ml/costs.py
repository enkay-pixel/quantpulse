"""Transaction taxes: what a market's government takes on each trade, beside the flat cost.

The flat trading cost (commission and slippage) is charged per unit of one-way turnover and is
the same in every market. The tax is not: London charges 0.5% of every purchase, Johannesburg
0.25%, Paris 0.3% and then 0.4%, and Zurich 0.075% of each side, while New York, Frankfurt and
Amsterdam charge nothing. The rates live on `Exchange.transaction_taxes`; rates, sources and the
measured effect on the books are in docs/findings/trading-costs.md.

A tax on purchases only needs the amount bought, which turnover alone does not give: turnover is
half of bought plus sold. Opening or adding to a long is a purchase, and so is reducing or
covering a short.
"""

import datetime as dt
from collections.abc import Mapping

from quantpulse.data.calendar import tax_rates


def transaction_tax(
    prev: Mapping[str, float], new: Mapping[str, float], exchange: str, on: dt.date
) -> float:
    """Tax on moving from weights `prev` to `new` on trade date `on`, as a fraction of capital.

    `on_buy x bought + on_sell x sold`, where each ticker's change is `new - prev` (a ticker
    missing from a mapping has weight 0), bought sums the rises and sold the falls.
    """
    on_buy, on_sell = tax_rates(exchange, on)
    bought = sold = 0.0
    for ticker in set(prev) | set(new):
        change = new.get(ticker, 0.0) - prev.get(ticker, 0.0)
        if change > 0:
            bought += change
        else:
            sold -= change
    return on_buy * bought + on_sell * sold


def tax_from_turnover(exchange: str, on: dt.date, turnover: float, delta_net: float) -> float:
    """The same tax worked out from a stored day's one-way turnover and its change in net exposure.

    Bought minus sold is the change in net exposure and bought plus sold is twice the turnover,
    so `bought = turnover + delta_net / 2` and `sold = turnover - delta_net / 2`. For when the
    trades themselves are not to hand, as in the books endpoint, which reads stored days.
    """
    on_buy, on_sell = tax_rates(exchange, on)
    return on_buy * (turnover + delta_net / 2) + on_sell * (turnover - delta_net / 2)
