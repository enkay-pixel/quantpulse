-- Strategy equity next to that market's buy-and-hold benchmark, over the same days. A
-- long/short model that can't beat "just hold the index" should have to say so on its own
-- dashboard.
--
-- The book's return stored on date t is what it earned from close t to the next close, so
-- the index's return beside it runs over that same stretch: from its close on t to its close
-- on the market's next date (`end_date`). Taking the index from the previous close to close t
-- compares two different days, and hides most of the book's beta.
--
-- A day has a row only when the index has both closes. A session without an index close
-- therefore costs two days, the one before it and itself, and no return is taken across it.
-- The newest book day has no row until the index's newest close arrives.
--
-- The benchmark is per market (SPY for NYSE, the Top 40 tracker for the JSE) — comparing
-- a JSE book to SPY would measure the rand and the S&P, not the strategy.
with portfolio as (
    select
        date,
        exchange,
        equity as portfolio_equity,
        phase
    from {{ ref('fct_portfolio_daily') }}
),

benchmarks as (
    {{ benchmark_map() }}
),

-- Every date the market has a bar for, whichever ticker it is. Read from the index's own bars,
-- a gap would take its return across the missing session.
market_dates as (
    select
        exchange,
        date,
        lead(date) over (partition by exchange order by date) as end_date
    from {{ ref('stg_prices') }}
    group by exchange, date
),

benchmark_prices as (
    select
        p.date,
        p.exchange,
        p.close
    from {{ ref('stg_prices') }} as p
    inner join benchmarks as b
        on p.exchange = b.exchange and p.ticker = b.benchmark_ticker
    -- A zero close is a missing one, and so is a null, which this drops too.
    where p.close <> 0
),

joined as (
    select
        p.date,
        p.exchange,
        p.phase,
        p.portfolio_equity,
        s.close as start_close,
        e.close as end_close,
        first_value(s.close) over (
            partition by p.exchange order by p.date
        ) as first_close
    from portfolio as p
    inner join market_dates as d on p.date = d.date and p.exchange = d.exchange
    inner join benchmark_prices as s on d.date = s.date and d.exchange = s.exchange
    inner join benchmark_prices as e on d.end_date = e.date and d.exchange = e.exchange
)

select
    date,
    exchange,
    phase,
    portfolio_equity,
    -- Includes the day's own return, as the book's equity does, so the first row is not 1.
    end_close / first_close as benchmark_equity,
    end_close / start_close - 1 as benchmark_daily_return
from joined
