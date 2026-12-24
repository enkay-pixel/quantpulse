-- Strategy equity next to that market's buy-and-hold benchmark, over the same days. A
-- long/short model that can't beat "just hold the index" should have to say so on its own
-- dashboard.
--
-- The book's return stored on date t is what it earned from close t to the next close, so
-- the index's return beside it runs over that same stretch: from its close on t to its close
-- on the market's next date. Taking the index from the previous close to close t compares two
-- different days, and hides most of the book's beta.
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

-- The index's close on every date the market has a bar for, whichever ticker it is: null where the
-- index has none, and a zero close is a missing one. Read from the index's own bars alone, a gap
-- would take its return across the missing session.
--
-- One pass over the prices, then one join to the book, on purpose. Joining the index's closes
-- twice, once per end of the day, gives the same rows, but Postgres expects far fewer of them than
-- there are and can compare every book day with every market date: over 5 seconds on the stored
-- data against under 0.1, growing with the square of the history. No test would notice.
market_closes as (
    select
        p.exchange,
        p.date,
        max(p.close) filter (
            where p.ticker = b.benchmark_ticker and p.close <> 0
        ) as start_close
    from {{ ref('stg_prices') }} as p
    inner join benchmarks as b on p.exchange = b.exchange
    group by p.exchange, p.date
),

index_days as (
    select
        exchange,
        date,
        start_close,
        lead(start_close) over (partition by exchange order by date) as end_close
    from market_closes
),

joined as (
    select
        p.date,
        p.exchange,
        p.phase,
        p.portfolio_equity,
        d.start_close,
        d.end_close,
        first_value(d.start_close) over (
            partition by p.exchange order by p.date
        ) as first_close
    from portfolio as p
    inner join index_days as d on p.date = d.date and p.exchange = d.exchange
    where d.start_close is not null and d.end_close is not null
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
