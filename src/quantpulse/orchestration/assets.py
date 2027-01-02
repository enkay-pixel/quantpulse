"""Dagster assets wrapping the quantpulse library. Assets stay thin: all logic
lives in importable, unit-tested modules.

An asset body should read as "fetch the inputs, call the library, report metadata".
Anything more cannot be tested without standing up Dagster, which a unit test should never
need.

**Why the imports sit inside the asset bodies.** Dagster imports this module to build the
asset graph — on every daemon reload, in the webserver, and in each run process — but the
graph needs only the decorators, not lightgbm or mlflow. Importing `definitions` already
costs ~4.75s; hoisting the ML stack to module scope would add ~4s to work that happens
constantly and mostly does not execute an asset at all. Same convention, same reason, in
`definitions.py` and `cli.py`.
"""

import datetime as dt
from collections.abc import Callable, Iterator
from typing import Any

import dagster as dg
from quantpulse.config import get_settings
from quantpulse.data.calendar import (
    EXCHANGES,
    is_trading_day,
    last_trading_day,
    trading_days,
)
from quantpulse.db import get_engine, get_session

#: Trailing sessions the benchmark freshness check judges. Long enough that a late-arriving
#: bar (JSE bars can land 2+ days after the session) still gets reported while it is
#: recoverable, short enough that one historical hole does not alarm forever.
BENCHMARK_LOOKBACK_SESSIONS = 30

daily_partitions = dg.DailyPartitionsDefinition(
    # The date dimension stays on NY time for continuity with existing keys. It only
    # decides when a calendar date becomes current, and every supported market closes
    # before NY midnight, so each exchange's session is available within its own date.
    start_date="2023-01-01",
    timezone="America/New_York",
    end_offset=1,
)
exchange_partitions = dg.StaticPartitionsDefinition(sorted(EXCHANGES))

#: (date, exchange) — a JSE holiday is not an NYSE holiday, and each market needs its own
#: post-close schedule, so exchange has to be a partition dimension rather than a loop.
market_partitions = dg.MultiPartitionsDefinition(
    {"date": daily_partitions, "exchange": exchange_partitions}
)

RETRY_POLICY = dg.RetryPolicy(max_retries=2, delay=60)

# Features are recomputed daily; predictions should follow within a session or two. A
# larger gap means scoring is silently writing nothing.
MAX_PREDICTION_LAG_DAYS = 4

# Listings a market's newest scored session may leave out while its book is still taken as whole.
# One late name moves a ten-a-side book by at most one position; New York's 2026-10-23 left out 17.
# A listing that a missing day makes unscorable doesn't count towards it: nothing can repair that
# night. Those are bounded by the share scored instead, which must reach catchup.MIN_COVERAGE.
MAX_UNSCORED_LISTINGS = 1


def partition_date_and_exchange(context: dg.AssetExecutionContext) -> tuple[dt.date, str]:
    """Unpack a (date, exchange) partition key."""
    keys = context.partition_key.keys_by_dimension
    return dt.date.fromisoformat(keys["date"]), keys["exchange"]


@dg.asset(
    partitions_def=market_partitions,
    retry_policy=RETRY_POLICY,
    group_name="market_data",
    kinds={"python", "postgres"},
)
def raw_prices(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Daily OHLCV bars for one market's active universe, from yfinance.

    A run tagged fill-only (the catch-up sensor's retry of a session missing some tickers)
    fetches just those tickers and inserts without overwriting, so the bars the session
    already has stay exactly as stored. A vendor that still has nothing for them is the
    expected answer there, not a failure; the gap stays reported until it fills or ages out.
    """
    from quantpulse.data.ingest import NoBarsReturned, fetch_daily_bars, upsert_prices
    from quantpulse.data.universe import active_tickers
    from quantpulse.orchestration.catchup import FILL_ONLY_TAG, missing_tickers

    day, exchange = partition_date_and_exchange(context)
    if not is_trading_day(day, exchange):
        return dg.MaterializeResult(
            metadata={"rows": 0, "note": f"not a {exchange} trading day", "exchange": exchange}
        )
    fill_only = context.run.tags.get(FILL_ONLY_TAG) == "true"
    if fill_only:
        tickers = missing_tickers(day, exchange)
        if not tickers:
            return dg.MaterializeResult(
                metadata={"rows": 0, "note": "nothing missing", "exchange": exchange}
            )
    else:
        with get_session() as session:
            tickers = active_tickers(session, exchange, on=day)
    if not tickers:
        # Another market being configured is not an error for this one.
        return dg.MaterializeResult(
            metadata={"rows": 0, "note": f"no active {exchange} tickers", "exchange": exchange}
        )
    try:
        bars = fetch_daily_bars(tickers, day, day)
    except NoBarsReturned:
        if not fill_only:
            raise
        return dg.MaterializeResult(
            metadata={
                "rows": 0,
                "note": f"vendor still has no bar for {', '.join(tickers)}",
                "date": str(day),
                "exchange": exchange,
            }
        )
    with get_session() as session:
        rows = upsert_prices(session, bars, overwrite=not fill_only)
    return dg.MaterializeResult(
        metadata={
            "rows": rows,
            "tickers": len(bars["ticker"].unique()) if not bars.empty else 0,
            "date": str(day),
            "exchange": exchange,
            "fill_only": fill_only,
        }
    )


@dg.asset_check(asset=raw_prices, blocking=False)
def recent_prices_quality() -> dg.AssetCheckResult:
    """Data-quality gate over the trailing 30 trading days of stored bars."""
    import pandas as pd

    from quantpulse.data.quality import failed_checks, run_quality_checks
    from quantpulse.data.universe import active_tickers

    metadata: dict[str, dg.MetadataValue] = {}
    any_failed = False
    for exchange in sorted(EXCHANGES):
        end = last_trading_day(exchange=exchange)
        with get_session() as session:
            # Listed on the window's last day: a delisted ticker's bars stop, which completeness
            # would otherwise report on every run until they leave the window.
            tickers = active_tickers(session, exchange, on=end)
        if not tickers:
            continue  # market not configured yet; nothing to judge
        days = trading_days(end - dt.timedelta(days=45), end, exchange)[-30:]
        bars = pd.read_sql(
            "SELECT p.ticker, p.date, p.open, p.high, p.low, p.close, p.volume FROM prices p "
            "JOIN universe u ON u.ticker = p.ticker AND u.exchange = %(ex)s "
            "WHERE p.date >= %(start)s",
            get_engine(),
            params={"start": days[0].isoformat(), "ex": exchange},
        )
        results = run_quality_checks(bars, days, tickers)
        any_failed = any_failed or bool(failed_checks(results))
        for r in results:
            metadata[f"{exchange}/{r.name}"] = dg.MetadataValue.json(
                {"passed": bool(r.passed), **r.details}
            )
    return dg.AssetCheckResult(passed=not any_failed, metadata=metadata)


@dg.asset_check(asset=raw_prices, blocking=False)
def benchmark_freshness() -> dg.AssetCheckResult:
    """Every session a market ingested must also have a bar for that market's benchmark.

    Separate from `recent_prices_quality` because a benchmark hole is invisible there: the
    catch-up sensor's coverage floor is a *share* of the universe, so 28 of 29 JSE names
    clears 0.8 comfortably and never retries, and the per-ticker completeness ratio gives a
    single absent day 0.967 against a 0.95 threshold. Both correctly ignore one missing
    ticker. But when that ticker is the benchmark, the inner joins in `fct_alpha_beta` and
    `fct_portfolio_vs_benchmark` drop two days from the CAPM decomposition, so the
    gap only shows up as two marts quietly disagreeing about the live day count.

    Non-blocking on purpose: a stale benchmark makes the alpha numbers thinner, not wrong,
    and must not stop the ingest.
    """
    from sqlalchemy import text

    from quantpulse.data.calendar import get_exchange
    from quantpulse.data.quality import benchmark_gaps

    metadata: dict[str, dg.MetadataValue] = {}
    any_failed = False
    with get_engine().connect() as conn:
        for exchange in sorted(EXCHANGES):
            benchmark = get_exchange(exchange).benchmark
            end = last_trading_day(exchange=exchange)
            window_start = end - dt.timedelta(days=45)
            # Sessions this market actually has data for — not the calendar. A day nobody
            # ingested is an outage the catch-up sensor owns; flagging it here as well
            # would fire two alarms for one cause.
            sessions = [
                row.date
                for row in conn.execute(
                    text(
                        "SELECT p.date FROM prices p "
                        "JOIN universe u ON u.ticker = p.ticker AND u.exchange = :ex "
                        "WHERE p.date >= :start GROUP BY p.date ORDER BY p.date"
                    ),
                    {"start": window_start, "ex": exchange},
                ).all()
            ][-BENCHMARK_LOOKBACK_SESSIONS:]
            if not sessions:
                continue  # market not ingesting yet; nothing to judge
            bars = conn.execute(
                text("SELECT date FROM prices WHERE ticker = :t AND date >= :start"),
                {"t": benchmark, "start": window_start},
            ).all()
            in_universe = (
                conn.execute(
                    text("SELECT count(*) FROM universe WHERE ticker = :t AND active"),
                    {"t": benchmark},
                ).scalar_one()
                > 0
            )
            result = benchmark_gaps(benchmark, sessions, [r.date for r in bars], in_universe)
            any_failed = any_failed or not result.passed
            metadata[exchange] = dg.MetadataValue.json(
                {"passed": bool(result.passed), **result.details}
            )
    return dg.AssetCheckResult(passed=not any_failed, metadata=metadata)


@dg.asset(deps=[raw_prices], group_name="features", kinds={"python", "postgres"})
def features() -> dg.MaterializeResult:
    """Engineered feature rows recomputed over the full stored history, one market at a time."""
    from quantpulse.features.engineering import FEATURE_VERSION
    from quantpulse.features.store import refresh_features

    per_market = refresh_features(get_engine(), FEATURE_VERSION)
    if not per_market:
        raise ValueError("No price bars stored")
    return dg.MaterializeResult(
        metadata={
            "rows": sum(r.computed for r in per_market.values()),
            "written": sum(r.written for r in per_market.values()),
            **{f"rows_{code}": r.computed for code, r in per_market.items()},
            "latest_date": str(max(r.latest_date for r in per_market.values())),
            "version": FEATURE_VERSION,
        }
    )


@dg.asset(deps=[features], group_name="serving", kinds={"python", "mlflow"})
def predictions() -> dg.MaterializeResult:
    """Champion-model scores for the latest feature date, per market."""
    from quantpulse.ml.pipeline import score_latest

    settings = get_settings()
    per_exchange = {}
    for exchange in sorted(EXCHANGES):
        with get_session() as session:
            per_exchange[exchange] = score_latest(
                get_engine(),
                session,
                tracking_uri=settings.mlflow_tracking_uri,
                exchange=exchange,
            )
    return dg.MaterializeResult(
        metadata={
            "rows": sum(per_exchange.values()),
            **{f"rows_{k}": v for k, v in per_exchange.items()},
            "note": "0 rows means that market has no champion model yet",
        }
    )


@dg.asset_check(asset=predictions, blocking=False)
def predictions_are_current() -> dg.AssetCheckResult:
    """Catch a market whose predictions have quietly stopped updating, or skipped a day.

    A market can have data, features and a universe yet scoring finds no champion — the
    registry name changed, say. Scoring then writes nothing while the dashboard keeps serving
    yesterday's predictions as if they were today's. That is the worst kind of failure here:
    nothing errors, the numbers just stop moving.

    A market that has never had a champion is different: no predictions is what it should
    have, whether it is newly configured or its first candidates all failed the gate
    (Frankfurt, Paris and Amsterdam from 2026-10-28). Failing on it kept the check red every
    night, and a check that is already red cannot report a market that really has gone stale.
    So it is listed under `awaiting_first_champion` and passes. Once any model has been
    promoted there, no predictions at all fails again.

    Lag alone is not enough. Comparing only the two *maxima* is blind to a hole in the
    middle: when a session goes unscored, the next night's run pushes both maxima forward
    and the check passes while the live track record is quietly a day short. So gaps are
    counted too — any feature date inside the scoring window with
    no predictions at all.
    """
    import pandas as pd

    from quantpulse.data.universe import active_tickers
    from quantpulse.ml.pipeline import SCORING_LOOKBACK_DAYS

    rows = pd.read_sql(
        "SELECT u.exchange, max(p.date) AS latest_prediction, "
        "(SELECT max(f.date) FROM features f JOIN universe fu ON fu.ticker = f.ticker "
        " AND fu.exchange = u.exchange) AS latest_feature "
        "FROM predictions p JOIN universe u ON u.ticker = p.ticker GROUP BY u.exchange",
        get_engine(),
    )
    # Shadow rows never decide, so `run_type` is belt and braces here.
    ever_promoted = set(
        pd.read_sql(
            "SELECT DISTINCT exchange FROM model_runs "
            "WHERE run_type = 'train' AND decision = 'promoted'",
            get_engine(),
        )["exchange"]
    )
    metadata: dict[str, dg.MetadataValue] = {}
    stale = []
    awaiting = []
    with get_session() as session:
        configured = {e for e in sorted(EXCHANGES) if active_tickers(session, e)}
    seen = set(rows["exchange"]) if not rows.empty else set()
    for exchange in sorted(configured):
        if exchange not in seen:
            if exchange in ever_promoted:
                stale.append(f"{exchange}: no predictions at all, though a model was promoted")
            else:
                awaiting.append(exchange)
            continue
        row = rows[rows["exchange"] == exchange].iloc[0]
        lag = (row["latest_feature"] - row["latest_prediction"]).days
        metadata[f"{exchange}/lag_days"] = dg.MetadataValue.int(int(lag))
        if lag > MAX_PREDICTION_LAG_DAYS:
            stale.append(
                f"{exchange}: predictions {lag}d behind features "
                f"({row['latest_prediction']} vs {row['latest_feature']}) — likely no champion"
            )
        gaps = _unscored_dates(exchange, row["latest_feature"], SCORING_LOOKBACK_DAYS)
        metadata[f"{exchange}/unscored_days"] = dg.MetadataValue.int(len(gaps))
        if gaps:
            stale.append(f"{exchange}: {len(gaps)} feature date(s) never scored: {gaps[:5]}")
    if awaiting:
        metadata["awaiting_first_champion"] = dg.MetadataValue.json(awaiting)
    return dg.AssetCheckResult(
        passed=not stale,
        metadata={**metadata, **({"stale": dg.MetadataValue.json(stale)} if stale else {})},
    )


@dg.asset_check(asset=predictions, blocking=False)
def predictions_cover_priced_listings() -> dg.AssetCheckResult:
    """Report a market whose newest scored session left out listings that had a bar.

    `predictions_are_current` counts dates; this counts names. Processing scores whatever bars
    have arrived by 19:00 New York, and a vendor that delivers late leaves the rest unscored: New
    York's 2026-10-23 was scored on 33 of its 50 listings, so its book formed on two thirds of
    the market, and nothing reported it (docs/findings/partial-cross-sections.md). The late-bars
    sensor re-scores such a session while it can; this says when one happened, either way.

    A listing without a bar 1, 5, 21 or 63 sessions earlier can't be scored, and there is nothing
    to repair. Those are listed under `unscored_after_gap` and not counted. So a market fails on
    either of two things: more than one other listing left out, or fewer than 80% of its priced
    listings scored, whatever the reason (docs/specs/unscored-after-gap.md).
    """
    from quantpulse.data.universe import active_tickers
    from quantpulse.orchestration.catchup import (
        MIN_COVERAGE,
        explained_by_gap,
        newest_scored_session,
        priced_listings,
        unscored_listings,
    )

    metadata: dict[str, dg.MetadataValue] = {}
    short = []
    with get_session() as session:
        configured = [e for e in sorted(EXCHANGES) if active_tickers(session, e)]
    for exchange in configured:
        day = newest_scored_session(exchange)
        if day is None:
            continue  # no champion yet: predictions_are_current reports that
        unscored = unscored_listings(day, exchange)
        after_gap = explained_by_gap(unscored, day, exchange)
        left_out = [ticker for ticker in unscored if ticker not in after_gap]
        metadata[f"{exchange}/unscored_listings"] = dg.MetadataValue.int(len(left_out))
        metadata[f"{exchange}/unscored_after_gap"] = dg.MetadataValue.json(after_gap)
        priced = priced_listings(day, exchange)
        scored = priced - len(unscored)
        thin = priced > 0 and scored / priced < MIN_COVERAGE
        if len(left_out) > MAX_UNSCORED_LISTINGS or thin:
            entry = (
                f"{exchange} {day}: {len(unscored)} listing(s) with a bar not scored "
                f"({scored} of {priced} scored, {len(after_gap)} after a gap)"
            )
            short.append(f"{entry}: {', '.join(left_out[:8])}" if left_out else entry)
    return dg.AssetCheckResult(
        passed=not short,
        metadata={**metadata, **({"short": dg.MetadataValue.json(short)} if short else {})},
    )


def _unscored_dates(exchange: str, latest_feature: dt.date, lookback: int) -> list[str]:
    """Feature dates in the scoring window that have no predictions at all."""
    from sqlalchemy import text

    from quantpulse.ml.pipeline import dates_with_predictions

    window_start = latest_feature - dt.timedelta(days=lookback)
    with get_engine().connect() as conn:
        feature_dates = {
            r.date
            for r in conn.execute(
                text(
                    "SELECT DISTINCT f.date FROM features f "
                    "JOIN universe u ON u.ticker = f.ticker AND u.exchange = :ex "
                    "WHERE f.date >= :since"
                ),
                {"ex": exchange, "since": window_start},
            ).all()
        }
    scored = dates_with_predictions(get_engine(), exchange, window_start)
    return [str(d) for d in sorted(feature_dates - scored)]


@dg.asset(deps=[predictions], group_name="serving", kinds={"python", "postgres"})
def portfolio_equity(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Simulated paper books rebuilt from the prediction trail, per market.

    Each market is rebuilt in its own session. A market that fails keeps its previous books, is
    recorded as an alert and named in the metadata, and the rest are still written. The step then
    finishes, because dbt depends on it and a failed step would skip the marts for every market.
    It fails only when no market's books were rebuilt. Until 2026-11-08 one market's failure
    stopped every market's books and the marts with them (incident 41).
    """
    from quantpulse.ml.portfolio import rebuild_portfolio
    from quantpulse.monitoring.alerts import record_failure

    per_exchange: dict[str, int] = {}
    failed: dict[str, str] = {}
    for exchange in sorted(EXCHANGES):
        try:
            with get_session() as session:
                per_exchange[exchange] = rebuild_portfolio(get_engine(), session, exchange=exchange)
        except Exception as exc:  # one market's books must not stop the others'
            failed[exchange] = f"{type(exc).__name__}: {exc}"
            context.log.error("%s paper books not rebuilt: %s", exchange, failed[exchange])
    if failed:
        summary = "; ".join(f"{ex}: {err}" for ex, err in failed.items())
        if not per_exchange:
            raise RuntimeError(f"No market's paper books were rebuilt. {summary}")
        record_failure(
            "portfolio_equity",
            context.run.run_id,
            f"Paper books not rebuilt for {', '.join(failed)}; the other markets were. {summary}",
        )
    return dg.MaterializeResult(
        metadata={
            "snapshots": sum(per_exchange.values()),
            **{f"snapshots_{k}": v for k, v in per_exchange.items()},
            "failed_markets": ", ".join(failed) or "none",
        }
    )


@dg.asset(deps=[features], group_name="monitoring", kinds={"python"})
def drift_report() -> dg.MaterializeResult:
    """KS/PSI feature drift vs. reference history, per market; feeds the retraining sensor.

    Per market rather than pooled: a mixture of two markets' feature distributions is a
    description of neither, and it halved the measured signal (see `monitoring.drift`).
    """
    from quantpulse.data.universe import active_tickers
    from quantpulse.monitoring.drift import run_drift_check

    metadata: dict[str, dg.MetadataValue] = {}
    for exchange in sorted(EXCHANGES):
        with get_session() as session:
            if not active_tickers(session, exchange):
                continue  # market not configured yet
            report = run_drift_check(get_engine(), session, exchange=exchange)
        metadata[f"{exchange}/share_drifted"] = dg.MetadataValue.float(report.share_drifted)
        metadata[f"{exchange}/drifted"] = dg.MetadataValue.bool(report.drifted)
        metadata[f"{exchange}/n_features"] = dg.MetadataValue.int(len(report.features))
    if not metadata:
        raise ValueError("No configured market has tickers — run `quantpulse sync-universe`")
    return dg.MaterializeResult(metadata=metadata)


@dg.asset(deps=[raw_prices], group_name="options", kinds={"python", "postgres"})
def option_chains(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Snapshot live option chains + Greeks. No free history exists, so each run
    grows our own options dataset going forward.

    Only markets with `has_options` are snapshotted: no free JSE chain data exists from
    any vendor we can use, so this stays a US-only layer by necessity.

    Outside the post-close window the capture refuses, and this records the alert a failed run
    would have and finishes. dbt depends on this asset, so failing would also skip the marts,
    for a snapshot no retry can take (incident 39). Anything else the capture raises still
    fails the run.

    On a day NYSE does not trade there is nothing to capture, so the refusal is not a miss as
    long as the last session's snapshot is complete: it finishes without the alert. A missing or
    thin snapshot for that session still alerts, since that is a hole.
    """
    from sqlalchemy import func, select

    from quantpulse.data.calendar import is_trading_day, last_closed_session, market_today
    from quantpulse.data.universe import options_tickers
    from quantpulse.db import HeldOptionQuote
    from quantpulse.monitoring.alerts import record_failure
    from quantpulse.options.book import held_contracts
    from quantpulse.options.ingest import OffHoursSnapshotError, snapshot_option_chains
    from quantpulse.orchestration.catchup import option_snapshot_incomplete

    with get_session() as session:
        tickers = options_tickers(session)
        # The paper options book's open spreads, kept at any strike (ADR 0008).
        held = held_contracts(session)
    if not tickers:
        return dg.MaterializeResult(metadata={"quotes": 0, "note": "no options-bearing market"})
    try:
        rows = snapshot_option_chains(get_session, tickers, held=held)  # commits per ticker
    except OffHoursSnapshotError as exc:
        # The processing run still runs the night after a NYSE holiday, for the markets that
        # traded, and lands on a day the gate refuses from start to finish. On Thanksgiving
        # (2026-11-27 02:00 SAST) that raised the same alert as a capture lost to an outage, and
        # every US holiday would repeat it. Checked on the gate's own (default, XNYS) clock.
        today = market_today()
        if not is_trading_day(today):
            last = last_closed_session()
            if option_snapshot_incomplete(last) is None:
                note = f"{today} is not a NYSE session; {last}'s snapshot is complete"
                context.log.info("No chains to capture: %s", note)
                return dg.MaterializeResult(metadata={"quotes": 0, "skipped": note})
        record_failure("option_chains", context.run.run_id, f"No chains captured: {exc}")
        context.log.warning("No chains captured: %s", exc)
        return dg.MaterializeResult(metadata={"quotes": 0, "skipped": str(exc)})
    with get_session() as session:
        kept = session.scalar(
            select(func.count())
            .select_from(HeldOptionQuote)
            .where(HeldOptionQuote.snapshot_date == market_today())
        )
    return dg.MaterializeResult(
        metadata={
            "quotes": rows,
            "tickers": len(tickers),
            "held_contracts": sum(len(c) for c in held.values()),
            "held_quotes": kept or 0,
        }
    )


@dg.asset(group_name="research", kinds={"python", "postgres"})
def short_interest() -> dg.MaterializeResult:
    """Short interest for the names with option chains and the watchlist's US names (ADR 0007).

    Nothing downstream of the model reads it: it feeds the positioning page, never a feature.
    Insert-only, so a run that finds no new settlement date stores nothing and is not a failure.
    """
    from quantpulse.research.short_interest import fetch_short_interest, insert_short_interest
    from quantpulse.research.watchlist import short_interest_tickers

    with get_session() as session:
        tickers = short_interest_tickers(session)
    if not tickers:
        return dg.MaterializeResult(metadata={"new_rows": 0, "note": "no options-bearing market"})
    rows = fetch_short_interest(tickers)
    with get_session() as session:
        new = insert_short_interest(session, rows)
    return dg.MaterializeResult(
        metadata={"tickers": len(tickers), "with_short_interest": len(rows), "new_rows": new}
    )


@dg.asset(group_name="research", kinds={"python", "postgres"})
def page_views() -> dg.MaterializeResult:
    """Daily Wikipedia views of each stock's article — public attention, both markets (ADR 0007).

    The first run backfills from 2018, one ticker at a time; later runs fetch only the days since
    the newest stored. A title that has become a redirect is skipped and named in the metadata,
    because its count would be wrong rather than missing.
    """
    from quantpulse.research.attention import refresh_page_views
    from quantpulse.research.watchlist import attention_titles

    report = refresh_page_views(get_session, attention_titles())
    return dg.MaterializeResult(
        metadata={
            "fetched": report.fetched,
            "new_rows": report.new_rows,
            "up_to_date": report.up_to_date,
            "skipped_titles": ", ".join(f"{t} ({s})" for t, s in report.skipped.items()) or "none",
            "failed": ", ".join(f"{t} ({r})" for t, r in report.failed.items()) or "none",
        }
    )


@dg.multi_asset(
    specs=[
        dg.AssetSpec("insider_transactions", group_name="research", kinds={"python", "postgres"}),
        dg.AssetSpec("holder_filings", group_name="research", kinds={"python", "postgres"}),
    ]
)
def ownership() -> Iterator[dg.MaterializeResult]:
    """Insider trades (Form 4) and stakes over 5% (Schedules 13D and 13G) from SEC EDGAR, for the
    US stocks the research pages cover (ADR 0007). One pass fills both tables, since one filing
    list per company names both kinds.

    Insert-only by accession, so a morning with no new filing stores nothing and is not a failure.
    Fails, naming the setting, when no SEC contact is configured: EDGAR refuses requests without
    one, so running anyway would only collect refusals.
    """
    from quantpulse.research.ownership import ownership_tickers, refresh_ownership

    with get_session() as session:
        tickers = ownership_tickers(session)
    report = refresh_ownership(get_session, tickers)
    shared: dict[str, str | int] = {
        "tickers": report.tickers,
        "no_cik": ", ".join(report.no_cik) or "none",
        "failed": ", ".join(f"{t} ({r})" for t, r in report.failed.items()) or "none",
    }
    yield dg.MaterializeResult(
        asset_key="insider_transactions", metadata={**shared, "new_trades": report.trades}
    )
    yield dg.MaterializeResult(
        asset_key="holder_filings", metadata={**shared, "new_filings": report.holder_filings}
    )


@dg.asset(group_name="research", kinds={"python", "postgres"})
def financial_facts() -> dg.MaterializeResult:
    """Company fundamentals from SEC EDGAR's XBRL facts, for the US stocks the research pages cover
    (ADR 0007): revenue, profit, cash flow and the balance sheet from each 10-K and 10-Q.

    A company's facts are fetched again only when it has filed a statement newer than those
    stored, so most mornings read a filing list per company and nothing more. Insert-only.
    """
    from quantpulse.research.fundamentals import refresh_fundamentals
    from quantpulse.research.ownership import ownership_tickers

    with get_session() as session:
        tickers = ownership_tickers(session)
    report = refresh_fundamentals(get_session, tickers)
    return dg.MaterializeResult(
        metadata={
            "tickers": report.tickers,
            "refreshed": ", ".join(report.refreshed) or "none",
            "up_to_date": report.up_to_date,
            "new_facts": report.facts,
            "no_cik": ", ".join(report.no_cik) or "none",
            "failed": ", ".join(f"{t} ({r})" for t, r in report.failed.items()) or "none",
        }
    )


@dg.asset(group_name="research", kinds={"python", "postgres"})
def watchlist() -> dg.MaterializeResult:
    """Sync configs/watchlist.yaml into the `watchlist` table — the research watchlist (ADR 0007).

    Names the research branch follows that the model does not. A name already in the universe
    fails the run, since following it twice would blur which numbers belong to the model.
    """
    from quantpulse.research.watchlist import load_watchlist, sync_watchlist

    with get_session() as session:
        result = sync_watchlist(session, load_watchlist())
    return dg.MaterializeResult(
        metadata={"names": result["names"], "removed": ", ".join(result["removed"]) or "none"}
    )


@dg.asset(deps=[watchlist], group_name="research", kinds={"python", "postgres"})
def watchlist_prices() -> dg.MaterializeResult:
    """Daily bars for the watchlist's names, refetched in full so adjustments are picked up."""
    from quantpulse.research.watchlist import load_watchlist, refresh_watchlist_prices

    names = load_watchlist()
    with get_session() as session:
        rows = refresh_watchlist_prices(session, names)
    return dg.MaterializeResult(metadata={"names": len(names), "bars": rows})


@dg.asset(deps=[watchlist], group_name="research", kinds={"python", "postgres"})
def watchlist_chains() -> dg.MaterializeResult:
    """The watchlist's option chains, in the universe's band, for the Positioning tab.

    Like the universe's capture, refused before the close and failed when no name returns a
    chain at all, since an evening's marks cannot be fetched again later.
    """
    from quantpulse.research.watchlist import capture_watchlist_chains, load_watchlist

    names = load_watchlist()
    rows = capture_watchlist_chains(get_session, names)  # commits per name
    return dg.MaterializeResult(
        metadata={"optioned_names": sum(n.has_options for n in names), "quotes": rows}
    )


@dg.asset(
    deps=[portfolio_equity, option_chains], group_name="options_book", kinds={"python", "postgres"}
)
def option_book() -> dg.MaterializeResult:
    """The paper options book (ADR 0008): the stock signal held through spreads instead of shares.

    Rebuilt in full each evening from the share book's positions and the captured chains, like the
    share books. Never a model input, and in its own job so a failure here holds up nothing else.
    """
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.options.book import rebuild_option_book

    metadata: dict[str, str | int | float] = {}
    for code, ex in sorted(EXCHANGES.items()):
        if not ex.has_options:
            continue
        with get_session() as session:
            result = rebuild_option_book(get_engine(), session, code)
        for key, value in result.items():
            if value is not None:
                metadata[f"{code}_{key}"] = float(value) if isinstance(value, float) else value
    return dg.MaterializeResult(metadata=metadata)


@dg.asset_check(asset=option_chains, blocking=False)
def option_snapshot_quality() -> dg.AssetCheckResult:
    """Guard the options dataset: coverage, plausible IV (catches stale/pre-market
    snapshots), traded contracts present, and no missing Greeks."""
    import pandas as pd

    from quantpulse.data.quality import failed_checks
    from quantpulse.data.universe import options_tickers
    from quantpulse.options.quality import run_option_quality_checks

    with get_session() as session:
        # Must match what the asset snapshots, or coverage is scored against the wrong
        # denominator.
        n_tickers = len(options_tickers(session))
    if not n_tickers:
        return dg.AssetCheckResult(passed=True, metadata={"note": "no options-bearing market"})
    quotes = pd.read_sql(
        "SELECT ticker, implied_volatility, open_interest, delta, gamma, theta, vega, "
        "theo_value FROM option_quotes WHERE snapshot_date = "
        "(SELECT max(snapshot_date) FROM option_quotes)",
        get_engine(),
    )
    results = run_option_quality_checks(quotes, n_tickers)
    return dg.AssetCheckResult(
        passed=not failed_checks(results),
        metadata={
            r.name: dg.MetadataValue.json({"passed": bool(r.passed), **r.details}) for r in results
        },
    )


@dg.asset(group_name="monitoring", kinds={"python", "postgres"})
def resource_report() -> dg.MaterializeResult:
    """Database growth and memory headroom, expressed as runway rather than raw bytes.

    Materialization metadata is the storage: Dagster charts numeric metadata over time, so
    the trend is visible without a new container or a metrics stack.

    Memory is the daemon container's, not one process's. Each run's worker and every one of its
    steps is a separate process under the cap beside the daemon and its code server, and the
    cgroup counts page cache against the cap too. So the figures are the container's own kill,
    cap-hit and stall counters, plus the heaviest recent run estimated from the steps' recorded
    peaks (`step_memory`).
    """
    from quantpulse.monitoring.resources import check_headroom, collect_resource_report

    report = collect_resource_report(get_engine())
    breaches = check_headroom(report)
    gb = 1024**3
    metadata: dict[str, float | int | str] = {
        f"db_{name}_mb": round(size / 1024**2, 1) for name, size in report.database_bytes.items()
    }
    metadata["total_gb"] = round(sum(report.database_bytes.values()) / gb, 3)
    if report.bytes_per_day:
        metadata["growth_mb_per_day"] = round(report.bytes_per_day / 1024**2, 2)
    if report.runway_days is not None:
        metadata["runway_days"] = round(report.runway_days)
        metadata["runway_years"] = round(report.runway_days / 365, 1)
    mb = 1024**2
    container = report.container
    if container.limit_bytes:
        metadata["memory_cap_mb"] = round(container.limit_bytes / mb)
    if container.oom_kills is not None:
        metadata["memory_oom_kills"] = container.oom_kills
    if container.limit_hits is not None:
        metadata["memory_cap_hits"] = container.limit_hits
    if container.stall_fraction is not None:
        metadata["memory_stall_pct"] = round(container.stall_fraction * 100, 4)
    if report.heaviest_run is not None:
        metadata["heaviest_run_job"] = report.heaviest_run.job_name
        metadata["heaviest_run_mb"] = round(report.heaviest_run.bytes / mb)
        metadata["heaviest_run_steps_at_once"] = report.heaviest_run.concurrent_steps
    if report.memory_fraction is not None:
        metadata["memory_pct_of_cap"] = round(report.memory_fraction * 100, 1)
    if report.largest_step is not None:
        metadata["largest_step"] = report.largest_step.step_key
        metadata["largest_step_mb"] = round(report.largest_step.peak_rss_bytes / mb)
    metadata["breaches"] = len(breaches)
    for breach in breaches:
        metadata[f"breach_{breach.name}"] = breach.detail
    return dg.MaterializeResult(metadata=metadata)


@dg.asset_check(asset=resource_report, blocking=False)
def resource_headroom() -> dg.AssetCheckResult:
    """Fail when runway or memory headroom drops below its floor.

    Non-blocking on purpose: running low on disk is a reason to be told, not a reason to
    stop collecting the options history that is using the disk.
    """
    from quantpulse.monitoring.resources import check_headroom, collect_resource_report

    breaches = check_headroom(collect_resource_report(get_engine()))
    return dg.AssetCheckResult(
        passed=not breaches,
        metadata={b.name: b.detail for b in breaches} or {"status": "all within limits"},
    )


def run_shadow(
    exchange: str,
    log: Any,
    record: Callable[..., dict[str, object]] | None = None,
) -> dict[str, object]:
    """Fit and record the shadow configuration for one market. Never raises.

    The shadow is a comparison riding along with the retrain, so it must not be able to fail
    the retrain: whatever goes wrong — a fit that errors, a row the table refuses — is logged and
    reported in the run's metadata, and the production result already committed stands. Its own
    session rolls back on error, so a failed shadow leaves no row behind either.

    `record` is the function that does the work, passed in so the isolation can be tested with
    one that fails.
    """
    if record is None:
        from quantpulse.ml.shadow import record_shadow

        record = record_shadow
    try:
        with get_session() as session:
            return record(get_engine(), session, exchange)
    except Exception as exc:  # the one place a broad catch is the point
        log.warning("%s shadow failed and was skipped; production is unaffected: %s", exchange, exc)
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}


@dg.asset(group_name="training", kinds={"python", "mlflow"}, op_tags={"compute": "heavy"})
def champion_model(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Train a challenger per market, evaluate on holdout backtest, promote if it wins.

    One champion per exchange: different sessions, currencies and dynamics, and pooling
    them would muddle attribution for no gain in data we are short of.

    Scoped by the run's `exchange` tag when one is set. The drift sensor measures and fires
    per market, so without this a drift reading on one market would retrain the other too —
    retraining on evidence about neither. An untagged run, such as the weekly schedule,
    still covers every market.
    """
    from quantpulse.data.universe import active_tickers
    from quantpulse.ml.pipeline import train_evaluate_promote

    settings = get_settings()
    metadata: dict[str, dg.MetadataValue] = {}
    targeted = context.run.tags.get("exchange")
    if targeted and targeted not in EXCHANGES:
        # Fail rather than silently widening to every market: a typo'd or renamed code
        # would otherwise read as a routine full retrain and cost two Optuna budgets.
        raise ValueError(f"run tagged for unknown exchange {targeted!r}")
    selected = [targeted] if targeted else sorted(EXCHANGES)
    context.log.info("Retraining %s", selected)
    for exchange in selected:
        with get_session() as session:
            if not active_tickers(session, exchange):
                continue  # market not configured yet
            summary = train_evaluate_promote(
                get_engine(),
                session,
                tracking_uri=settings.mlflow_tracking_uri,
                exchange=exchange,
            )
        for key, value in summary.items():
            metadata[f"{exchange}/{key}"] = dg.MetadataValue.text(str(value))
        # Only once the block above has exited — that exit is the production commit. The shadow
        # gets a session of its own, so nothing it does can roll back the row it rides beside.
        for key, value in run_shadow(exchange, context.log).items():
            metadata[f"{exchange}/shadow/{key}"] = dg.MetadataValue.text(str(value))
    if not metadata:
        raise ValueError("No configured market has tickers — run `quantpulse sync-universe`")
    return dg.MaterializeResult(metadata=metadata)


@dg.asset_check(asset=champion_model, blocking=False)
def champion_registry_agrees() -> dg.AssetCheckResult:
    """MLflow's `@champion` alias must name the same version the audit trail does.

    Two systems record which model is champion, and they are updated separately. MLflow's
    alias decides what `load_champion` deserializes and therefore what actually scores;
    `model_runs` decides what the dashboard reports and what `fct_portfolio_daily` uses to
    date the `backfilled` boundary. Nothing spans both writes: `train_evaluate_promote`
    sets the alias first and commits the audit row after, so a failure between them leaves
    MLflow promoted and Postgres silent — the dashboard would keep naming the old champion
    while the new one wrote every prediction, and every number on screen would be attributed
    to a model that did not produce it.

    Reports, never repairs. Choosing which of two disagreeing records is right means
    knowing whether the promotion was intended, and that is not a decision to automate on a
    registry the scoring pipeline deserializes.
    """
    from quantpulse.data.universe import active_tickers
    from quantpulse.ml import registry
    from quantpulse.ml.promotion import audit_champion

    settings = get_settings()
    registry.configure(settings.mlflow_tracking_uri)

    metadata: dict[str, dg.MetadataValue] = {}
    disagreements = []
    for exchange in sorted(EXCHANGES):
        with get_session() as session:
            if not active_tickers(session, exchange):
                continue  # market not configured yet
            audited = audit_champion(session, exchange)
            # Read inside the session: the ORM expires attributes on commit, so touching
            # this after the block raises DetachedInstanceError.
            audit_version = audited.model_version if audited else None
        try:
            live = registry.get_champion(exchange=exchange)
            alias_version = live.version if live else None
        except Exception as exc:  # registry unreachable is itself worth reporting
            metadata[exchange] = dg.MetadataValue.json({"error": f"{type(exc).__name__}: {exc}"})
            disagreements.append(f"{exchange}: registry unreachable")
            continue
        agrees = str(audit_version) == str(alias_version)
        metadata[exchange] = dg.MetadataValue.json(
            {"audit_trail": audit_version, "mlflow_alias": alias_version, "agrees": agrees}
        )
        if not agrees:
            disagreements.append(
                f"{exchange}: audit says v{audit_version}, MLflow @champion is v{alias_version}"
            )
    if disagreements:
        metadata["disagreements"] = dg.MetadataValue.text("; ".join(disagreements))
    return dg.AssetCheckResult(passed=not disagreements, metadata=metadata)
