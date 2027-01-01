"""Operational CLI: `quantpulse <command>`. Thin wrappers over the library modules.

Every command is a `_verb()` function doing argument plumbing only; the work lives in
`quantpulse.data`, `.features`, `.ml` and `.options`, where it is importable and unit
tested. If a command grows logic worth testing, that logic belongs in a module and the
command keeps calling it.

**Why the imports sit inside the functions.** Importing lightgbm, mlflow and pandas costs
several seconds. Keeping those imports inside the commands that need them means
`quantpulse --help` and the commands that never touch the ML stack stay fast. The same
convention appears in `orchestration/assets.py` and `orchestration/definitions.py`, where
Dagster re-imports the code location on every daemon reload.
"""

import argparse
import datetime as dt
import logging
import math
import sys
from pathlib import Path

from quantpulse.config import get_settings

logger = logging.getLogger("quantpulse")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _alembic_upgrade() -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    command.upgrade(cfg, "head")
    logger.info("Database migrated to head")


def _sync_universe() -> None:
    from quantpulse.data.universe import load_universe, sync_universe
    from quantpulse.db import get_session

    settings = get_settings()
    path = settings.quantpulse_universe_file
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    entries = load_universe(path)
    with get_session() as session:
        counts = sync_universe(session, entries)
    logger.info("Universe synced: %s (%d configured)", counts, len(entries))


def _backfill(
    start: dt.date | None,
    end: dt.date | None,
    exchange: str | None = None,
    batch_size: int = 25,
    now: dt.datetime | None = None,
) -> None:
    from quantpulse.data.calendar import EXCHANGES, get_exchange
    from quantpulse.data.ingest import (
        fetch_daily_bars,
        fetch_reaches_open_session,
        newest_safe_end,
        upsert_prices,
        wrong_currency,
    )
    from quantpulse.data.universe import active_tickers
    from quantpulse.db import get_session

    settings = get_settings()
    code = get_exchange(exchange).code if exchange else None
    markets = [code] if code else sorted(EXCHANGES)
    start = start or dt.date.fromisoformat(settings.quantpulse_history_start)
    # A stored bar is never rewritten (ADR 0006), so a backfill must not reach a session that has
    # not closed: the vendor would answer with its live price as the close. Each market is judged
    # on its own calendar and clock, so one still trading does not hold back another's end.
    now = now or dt.datetime.now(dt.UTC)
    if end is not None:
        still_open = [m for m in markets if fetch_reaches_open_session(end, now, m)]
        if still_open:
            logger.error(
                "--end %s reaches a session that has not closed in %s — end earlier, or wait for "
                "the close",
                end,
                ", ".join(f"{m} (newest safe end {newest_safe_end(now, m)})" for m in still_open),
            )
            sys.exit(1)
    ends = {m: end or newest_safe_end(now, m) for m in markets}
    before_start = {m: e for m, e in ends.items() if e < start}
    if before_start:
        logger.error(
            "Nothing to fetch from %s: the end comes first in %s",
            start,
            ", ".join(f"{m} ({e})" for m, e in before_start.items()),
        )
        sys.exit(1)
    with get_session() as session:
        by_market = {c: active_tickers(session, c) for c in markets}
    tickers = [t for members in by_market.values() for t in members]
    if not tickers:
        target = code or "any market"
        logger.error("No active tickers for %s — run `quantpulse sync-universe` first", target)
        sys.exit(1)
    # A backfill is how a listing first arrives, so it is where one quoted in a currency other than
    # its market's is refused, before any of its bars are stored.
    refused: dict[str, str] = {}
    for market, members in by_market.items():
        expected = EXCHANGES[market].currency
        wrong, unknown = wrong_currency(members, expected)
        if unknown:
            logger.warning("%s: quote currency unconfirmed for %s", market, ", ".join(unknown))
        refused |= {t: f"{currency}, not {expected}" for t, currency in wrong.items()}
    if refused:
        logger.error(
            "Quoted in another currency than their market's — remove from the universe: %s",
            ", ".join(f"{t} ({why})" for t, why in sorted(refused.items())),
        )
        sys.exit(1)
    total = 0
    for market, members in by_market.items():
        if not members:
            continue
        logger.info(
            "Backfilling %d %s tickers from %s to %s", len(members), market, start, ends[market]
        )
        for i in range(0, len(members), batch_size):
            batch = members[i : i + batch_size]
            bars = fetch_daily_bars(batch, start, ends[market])
            with get_session() as session:
                written = upsert_prices(session, bars)
            total += written
            logger.info("Batch %s..%s: wrote %d rows", batch[0], batch[-1], written)
    logger.info("Backfill complete: %d rows", total)


def _features() -> None:
    from quantpulse.db import get_engine
    from quantpulse.features.engineering import FEATURE_VERSION
    from quantpulse.features.store import refresh_features

    per_market = refresh_features(get_engine(), FEATURE_VERSION)
    if not per_market:
        logger.error("No price bars stored — run `quantpulse backfill` first")
        sys.exit(1)
    for code, r in per_market.items():
        logger.info(
            "%s: %d feature rows, %d new or changed (version %s)",
            code,
            r.computed,
            r.written,
            FEATURE_VERSION,
        )


def _train(exchange: str | None = None) -> None:
    """Retrain every market, or one when named.

    `train_evaluate_promote` handles a single market, so a caller that omits the exchange
    silently gets the default one and a summary that reads like a full retrain. The
    scheduled path loops markets itself; this one has to as well, or the two disagree about
    what "train" means.
    """
    from quantpulse.data.calendar import EXCHANGES, get_exchange
    from quantpulse.data.universe import active_tickers
    from quantpulse.db import get_engine, get_session
    from quantpulse.ml.pipeline import train_evaluate_promote

    settings = get_settings()
    codes = [get_exchange(exchange).code] if exchange else sorted(EXCHANGES)
    for code in codes:
        with get_session() as session:
            if not active_tickers(session, code):
                logger.info("%s: no active tickers — skipping", code)
                continue
            summary = train_evaluate_promote(
                get_engine(),
                session,
                tracking_uri=settings.mlflow_tracking_uri,
                exchange=code,
            )
        for key, value in summary.items():
            logger.info("%-24s %s", key, value)


def _score(replay: bool, exchange: str | None = None) -> None:
    from quantpulse.data.calendar import EXCHANGES, get_exchange
    from quantpulse.db import get_engine, get_session
    from quantpulse.ml.pipeline import score_latest
    from quantpulse.ml.portfolio import rebuild_portfolio, score_history

    settings = get_settings()
    codes = [get_exchange(exchange).code] if exchange else sorted(EXCHANGES)
    total = 0
    for code in codes:
        if replay:
            with get_session() as session:
                total += score_history(
                    get_engine(), session, tracking_uri=settings.mlflow_tracking_uri, exchange=code
                )
            # Separate transaction: the rebuild reads predictions through its own connection.
            with get_session() as session:
                rebuild_portfolio(get_engine(), session, exchange=code)
        else:
            with get_session() as session:
                total += score_latest(
                    get_engine(), session, tracking_uri=settings.mlflow_tracking_uri, exchange=code
                )
    logger.info("Wrote %d predictions", total)


def _options_snapshot(force: bool = False) -> None:
    from quantpulse.data.universe import active_tickers, options_tickers
    from quantpulse.db import get_session
    from quantpulse.options.book import held_contracts
    from quantpulse.options.ingest import OffHoursSnapshotError, snapshot_option_chains

    with get_session() as session:
        # Options-bearing markets only — same narrowing the Dagster asset applies, so the
        # two paths snapshot the same set instead of the CLI also walking the JSE names.
        tickers = options_tickers(session)
        held = held_contracts(session)
        if not tickers:
            # "Nothing synced yet" and "synced, but no market here has options" need
            # different fixes, so don't send both to sync-universe.
            reason = (
                "run `quantpulse sync-universe` first"
                if not active_tickers(session)
                else "no options-bearing market has active members"
            )
            logger.error("No tickers to snapshot — %s", reason)
            sys.exit(1)
    try:
        n = snapshot_option_chains(get_session, tickers, force=force, held=held)
    except OffHoursSnapshotError as exc:
        # A refusal is an expected outcome of running this by hand, not a crash — report
        # it like the other CLI guards rather than dumping a traceback.
        logger.error("%s", exc)
        sys.exit(1)
    logger.info("Wrote %d option quotes", n)


def _short_interest() -> None:
    """Fetch and store short interest by hand — what `research_job` does each weekday morning."""
    from quantpulse.db import get_session
    from quantpulse.research.short_interest import (
        NoShortInterestReturned,
        fetch_short_interest,
        insert_short_interest,
    )
    from quantpulse.research.watchlist import short_interest_tickers

    with get_session() as session:
        tickers = short_interest_tickers(session)
    if not tickers:
        logger.error("No tickers — run `quantpulse sync-universe` first")
        sys.exit(1)
    try:
        rows = fetch_short_interest(tickers)
    except NoShortInterestReturned as exc:
        logger.error("%s", exc)
        sys.exit(1)
    with get_session() as session:
        new = insert_short_interest(session, rows)
    logger.info(
        "Short interest for %d of %d tickers; %d new settlement row(s)",
        len(rows),
        len(tickers),
        new,
    )


def _page_views() -> None:
    """Fetch Wikipedia page views by hand — what `research_job` does each weekday morning, and
    the way to run the first backfill outside the daemon."""
    from quantpulse.db import get_session
    from quantpulse.research.attention import NoPageViewsReturned, refresh_page_views
    from quantpulse.research.watchlist import attention_titles

    try:
        report = refresh_page_views(get_session, attention_titles())
    except NoPageViewsReturned as exc:
        logger.error("%s", exc)
        sys.exit(1)
    logger.info(
        "Page views: %d fetched, %d new rows, %d up to date, skipped %s, failed %s",
        report.fetched,
        report.new_rows,
        report.up_to_date,
        report.skipped or "none",
        report.failed or "none",
    )


def _ownership() -> None:
    """Fetch new insider trades and 5% stakes from SEC EDGAR by hand — what `research_job` does
    each weekday morning, and the way to run the first two-year fill outside the daemon."""
    from quantpulse.db import get_session
    from quantpulse.research.ownership import (
        NoOwnershipReturned,
        SecContactMissing,
        ownership_tickers,
        refresh_ownership,
    )

    with get_session() as session:
        tickers = ownership_tickers(session)
    try:
        report = refresh_ownership(get_session, tickers)
    except (SecContactMissing, NoOwnershipReturned) as exc:
        logger.error("%s", exc)
        sys.exit(1)
    logger.info("Ownership: %s", report)


def _fundamentals() -> None:
    """Fetch company fundamentals from SEC EDGAR by hand — what `research_job` does each weekday
    morning, and the way to run the first fill outside the daemon."""
    from quantpulse.db import get_session
    from quantpulse.research.fundamentals import NoFundamentalsReturned, refresh_fundamentals
    from quantpulse.research.ownership import SecContactMissing, ownership_tickers

    with get_session() as session:
        tickers = ownership_tickers(session)
    try:
        report = refresh_fundamentals(get_session, tickers)
    except (SecContactMissing, NoFundamentalsReturned) as exc:
        logger.error("%s", exc)
        sys.exit(1)
    logger.info("Fundamentals: %s", report)


def _watchlist() -> None:
    """Sync the research watchlist and refresh its bars, and its chains after the close — what
    `watchlist_job` does each weekday evening."""
    from quantpulse.data.calendar import is_post_close
    from quantpulse.db import get_session
    from quantpulse.research.watchlist import (
        WatchlistError,
        capture_watchlist_chains,
        load_watchlist,
        refresh_watchlist_prices,
        sync_watchlist,
    )

    try:
        names = load_watchlist()
        with get_session() as session:
            logger.info("Watchlist: %s", sync_watchlist(session, names))
            logger.info("Bars: %d", refresh_watchlist_prices(session, names))
    except WatchlistError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    if is_post_close():
        logger.info("Chains: %d quotes", capture_watchlist_chains(get_session, names))
    else:
        logger.info("Chains skipped: they are captured only after the US close")


def _options_book() -> None:
    """Rebuild the paper options book by hand — what `options_book_job` does each evening."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine, get_session
    from quantpulse.options.book import rebuild_option_book

    for code, ex in sorted(EXCHANGES.items()):
        if ex.has_options:
            with get_session() as session:
                logger.info("%s: %s", code, rebuild_option_book(get_engine(), session, code))


def _demote(exchange: str, reason: str, version: str | None, dry_run: bool) -> None:
    """Withdraw a promotion and fall back to whatever stands behind it.

    Deliberately manual. Choosing to undo a promotion needs a human judgement about why,
    which is why `--reason` is required and lands in the audit row: a demotion with no
    recorded cause is the kind of history that makes later investigation harder.
    """
    from quantpulse.config import get_settings
    from quantpulse.db import get_session
    from quantpulse.ml import registry
    from quantpulse.ml.promotion import demote_champion

    registry.configure(get_settings().mlflow_tracking_uri)
    try:
        with get_session() as session:
            result = demote_champion(session, exchange, reason, version, dry_run)
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    verb = "would demote" if dry_run else "demoted"
    logger.info(
        "%s %s v%s (%s); champion is now %s",
        result.exchange,
        verb,
        result.demoted_version,
        result.reason,
        f"v{result.fell_back_to}" if result.fell_back_to else "none — market stands down",
    )


def _prune(exchange: str | None) -> None:
    """Select a feature set from evidence and measure it against the full one."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.features.engineering import FEATURE_COLUMNS
    from quantpulse.ml.ablation import RESOLVES_AT_T, forward_select

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            sel = forward_select(engine, code)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        logger.info(
            "%s selected %d of %d: %s",
            sel.exchange,
            len(sel.chosen),
            len(FEATURE_COLUMNS),
            ", ".join(sel.chosen) or "(nothing beat an empty model)",
        )
        logger.info(
            "  holdout IC — pruned %.4f | full %.4f | momentum %.4f (paired over %d seeds)",
            sel.pruned_ic,
            sel.full_ic,
            sel.baseline_ic,
            sel.seeds,
        )
        if sel.delta_t != sel.delta_t:
            verdict = "no set selected — nothing to compare"
        elif sel.delta_t >= RESOLVES_AT_T:
            verdict = (
                f"pruning helps: {sel.delta:+.4f} +/- {sel.delta_se:.4f} (t {sel.delta_t:+.2f})"
            )
        elif sel.delta_t <= -RESOLVES_AT_T:
            verdict = (
                f"pruning hurts: {sel.delta:+.4f} +/- {sel.delta_se:.4f} "
                f"(t {sel.delta_t:+.2f}) — keep the full set"
            )
        else:
            verdict = (
                f"pruning changes nothing that repeats: {sel.delta:+.4f} "
                f"+/- {sel.delta_se:.4f} (t {sel.delta_t:+.2f})"
            )
        logger.info("  %s", verdict)


def _ablation(exchange: str | None) -> None:
    """Report which features earn their place, per market."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.ablation import ablation_report

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = ablation_report(engine, code)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        logger.info(
            "%s full model IC %.4f | deltas paired across %d seeds, |t| >= 2 to count",
            code,
            table.attrs["full_ic"],
            table.attrs["seeds"],
        )
        logger.info(
            "%-22s %-10s %-10s %-7s %-9s %s",
            "feature",
            "delta",
            "std err",
            "t",
            "alone IC",
            "verdict",
        )
        for row in table.to_dict("records"):
            logger.info(
                "%-22s %+-10.4f %-10.4f %+-7.2f %-9.4f %s",
                row["feature"],
                row["delta"],
                row["delta_se"],
                row["delta_t"],
                row["alone_ic"],
                row["verdict"],
            )


def _staleness(exchange: str | None) -> None:
    """Report how fast a frozen model loses skill, per market."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.staleness import staleness_curve

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = staleness_curve(engine, code)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        if table.empty:
            logger.warning("%s: no age bucket had enough dates to score", code)
            continue
        logger.info(
            "%s staleness: %d freeze points x %d seeds",
            code,
            table.attrs["origins"],
            table.attrs["seeds"],
        )
        logger.info("%-14s %-10s %-10s %s", "age (days)", "IC", "std err", "window-fits")
        for row in table.to_dict("records"):
            logger.info(
                "%-14s %+-10.4f %-10.4f %d",
                f"{row['age_start']}-{row['age_end']}",
                row["ic"],
                row["ic_std_error"],
                row["n_windows"],
            )
        first, last = table.iloc[0], table.iloc[-1]
        change = last["ic"] - first["ic"]
        pooled = (first["ic_std_error"] ** 2 + last["ic_std_error"] ** 2) ** 0.5
        resolved = pooled > 0 and abs(change) >= 2 * pooled
        if not resolved:
            logger.info(
                "  no change this window can resolve (%+.4f against %.4f) — measured "
                "staleness does not justify any particular cadence",
                change,
                2 * pooled,
            )
            continue
        if change < 0:
            # The last age at which the model is still better than nothing is the cadence
            # bound: past it the book is running on a model that hurts.
            useful = [r for r in table.to_dict("records") if r["ic"] - 2 * r["ic_std_error"] > 0]
            bound = f"{useful[-1]['age_end']} days" if useful else "less than the first bucket"
            logger.info(
                "  IC falls %+.4f from age %d to age %d (%.1f sd); still positive out to %s, "
                "so retrain before a model is older than that",
                change,
                first["age_start"],
                last["age_end"],
                abs(change) / pooled,
                bound,
            )
        else:
            logger.info(
                "  IC *rises* %+.4f with age (%.1f sd), which is not staleness — a model that "
                "predicts worst when freshest points at the training window, not the cadence",
                change,
                abs(change) / pooled,
            )


def _shadow_forward(exchange: str | None) -> None:
    """Report the shadow run: health every time, results only once the rule can be read.

    The rule reads once, after the last window matures. A report that printed each week's
    difference as it came in would invite reading it early, and under a rule that stops the switch
    only on harm, looking often enough lets noise stop it — so until the verdict is readable this
    shows each week's health and progress and withholds the scores.
    """
    from quantpulse.db import get_engine, get_session
    from quantpulse.ml.shadow_forward import (
        READABLE,
        REGISTERED_MARGINS,
        shadow_forward,
        week_scores,
    )

    engine = get_engine()
    for code in [exchange] if exchange else sorted(REGISTERED_MARGINS):
        with get_session() as session:
            weeks, v = shadow_forward(engine, session, code)
        readable = v["state"] in READABLE
        logger.info("%s shadow run: %s — %s", code, v["state"], v["action"])
        for w in weeks:
            scores = week_scores(w, v["state"])
            logger.info(
                "  %s v%-3s %-15s %2d/21  %s%s",
                w.retrain_date,
                w.candidate_version or "-",
                w.status,
                w.forward_sessions,
                scores,
                f"  ({w.note})" if w.note else "",
            )
        if readable:
            logger.info(
                "  mean difference %+.4f, upper bound %+.4f against margin -%.4f over %d week(s)",
                v["mean_delta"],
                v["upper_bound"],
                v["margin"],
                v["weeks"],
            )


def _champion_forward(exchange: str, version: str, data_end: str, as_of: str) -> None:
    """Report one model version against the standing competitor on sessions it never saw."""
    import datetime as dt

    from quantpulse.db import get_engine
    from quantpulse.ml.champion_forward import champion_forward

    series = champion_forward(
        get_engine(),
        exchange,
        version,
        dt.date.fromisoformat(data_end),
        dt.date.fromisoformat(as_of),
    )
    a = series.attrs
    logger.info(
        "%s v%s vs %s: holdout ended %s; forward %s to %s, pinned at %s",
        exchange,
        version,
        a["competitor"],
        a["holdout_end"],
        a["first"],
        a["last"],
        a["as_of"],
    )
    logger.info(
        "  holdout IC replayed %.6f vs recorded %s — %s",
        a["replayed_holdout_ic"],
        a["recorded_holdout_ic"],
        "reproduced" if a["holdout_reproduced"] else "NOT REPRODUCED: the replay is not that model",
    )
    logger.info(
        "  served on %d sessions (%d rows); largest gap between replay and served score %.2e",
        a["served_sessions"],
        a["served_rows"],
        a["max_replay_gap"],
    )
    for label in ("replayed", "served"):
        r = a[label]
        if r["state"] == "too_few_sessions":
            logger.info("  %-8s %d session(s) — too few to compare", label, r["sessions"])
            continue
        logger.info(
            "  %-8s %d sessions: model %+.4f, %s %+.4f, difference %+.4f ± %.4f "
            "(95%% one-sided %+.4f to %+.4f) — %s",
            label,
            r["sessions"],
            r["model_ic"],
            a["competitor"],
            r["competitor_ic"],
            r["mean_delta"],
            r["std_error"],
            r["lower_bound"],
            r["upper_bound"],
            r["state"],
        )
        logger.info(
            "           by 21-session block: %s",
            ", ".join(f"{b:+.4f}" for b in r["block_deltas"]),
        )
        if r["sessions_needed"]:
            logger.info(
                "           unresolved: the same mean would need about %.0f sessions in all",
                r["sessions_needed"],
            )


def _verdict_dir(arg: str | None) -> Path:
    """Where the weekly shadow job saves the verdict; the same default the job uses."""
    import os

    if arg:
        return Path(arg)
    default = Path.home() / "quantpulse-experiments" / "shadow-run"
    return Path(os.environ.get("SHADOW_FORWARD_DIR", str(default)))


def _decisions(verdict_dir: str | None) -> None:
    """Report each standing decision's reopen conditions, and whether any has fired."""
    from quantpulse.config import get_settings
    from quantpulse.db import get_engine
    from quantpulse.monitoring.decisions import collect, evaluate, load

    decisions = load(get_settings().quantpulse_decisions_file)
    outcomes = evaluate(decisions, collect(get_engine(), _verdict_dir(verdict_dir)))
    for o in outcomes:
        logger.info("%-7s %s: %s — %s", o.state.upper(), o.decision.id, o.decision.title, o.detail)
    fired = [o for o in outcomes if o.state == "fired"]
    logger.info(
        "%d decision(s), %d condition(s) fired%s",
        len(decisions),
        len(fired),
        "" if not fired else " — revisit them and update configs/decisions.yaml and the roadmap",
    )


def _status(verdict_dir: str | None) -> None:
    """Freshness, coverage, champions, the shadow run, decisions and the dates ahead."""
    from quantpulse.config import get_settings
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.monitoring.decisions import collect, evaluate, load
    from quantpulse.monitoring.status import (
        live_sessions_reached,
        market_lines,
        market_status,
        next_retrain,
        shadow_verdict_eta,
    )

    engine = get_engine()
    for code in sorted(EXCHANGES):
        for line in market_lines(market_status(engine, code)):
            print(line)

    snapshot = collect(engine, _verdict_dir(verdict_dir))
    outcomes = evaluate(load(get_settings().quantpulse_decisions_file), snapshot)
    fired = [o for o in outcomes if o.state == "fired"]
    unknown = [o for o in outcomes if o.state == "unknown"]
    print("decisions: " + (f"{len(fired)} reopened" if fired else "none reopened"))
    for o in fired + unknown:
        print(f"  {o.state.upper()} {o.decision.id}: {o.detail}")

    ahead = [(next_retrain(), "weekly retrain, with its shadow")]
    for o in outcomes:
        if o.state == "armed" and o.condition.type == "live_sessions_at_least":
            ex = o.condition.params["exchange"]
            live = snapshot.live.get(ex)
            need = int(o.condition.params["sessions"])
            # Only the near ones: a date a year out from a few weeks' pace is not a schedule.
            if live and live.end_date and need - live.sessions <= 60:
                eta = live_sessions_reached(live.end_date, live.sessions, need, ex)
                ahead.append(
                    (eta, f"{o.decision.id} reaches {need} {ex} live sessions, with this close")
                )
    ahead.append((shadow_verdict_eta(), "shadow run verdict readable, about"))
    print("ahead:")
    for day, what in sorted(ahead):
        print(f"  {day} {what}")


def _forward_vrp(exchange: str, first: str, as_of: str) -> None:
    """Report implied volatility against the volatility that then arrived."""
    import datetime as dt

    from quantpulse.db import get_engine
    from quantpulse.options.forward_vrp import forward_vrp

    _, r = forward_vrp(
        get_engine(), dt.date.fromisoformat(as_of), dt.date.fromisoformat(first), exchange
    )
    logger.info(
        "%s forward variance risk premium: snapshots %s to %s (%d rows, %d tickers), pinned at %s",
        exchange,
        r["first"],
        r["last"],
        r["rows"],
        r["tickers"],
        as_of,
    )
    logger.info(
        "  mean implied %.4f, forward realized %.4f, trailing realized %.4f",
        r["mean_atm_iv"],
        r["mean_forward_vol"],
        r["mean_trailing_vol"],
    )
    if not r["units_ok"]:
        logger.error(
            "  units check FAILED: forward realized vol is not an annual figure — stopping"
        )
        sys.exit(1)
    h = r["headline"]
    if h["state"] == "too_few_days":
        logger.info("  %d snapshot day(s) — too few to read", h["days"])
        return
    logger.info(
        "  day level, %d days: premium %+.4f ± %.4f (95%% one-sided %+.4f to %+.4f) — %s",
        h["days"],
        h["mean"],
        h["std_error"],
        h["lower_bound"],
        h["upper_bound"],
        h["state"],
    )
    if h["days_needed"]:
        logger.info(
            "  unresolved: the same mean would need about %.0f days in all", h["days_needed"]
        )
    logger.info(
        "  alongside: ticker-day mean %+.4f; trailing premium on the same rows %+.4f; "
        "mean absolute error against what arrived — implied %.4f, trailing %.4f",
        r["ticker_day_mean"],
        r["trailing_premium_same_rows"],
        r["mae_implied"],
        r["mae_trailing"],
    )


FACTOR_FETCH_MARGIN_DAYS = 14  # factor closes before the first bar, so its first pair has an F(d0)


def _outside_info(as_of: str, out: Path) -> None:
    """Run the pre-registered outside-information study (docs/specs/outside-information.md)."""
    import dataclasses
    import os
    import time

    import pandas as pd

    from quantpulse.ml import outside_information as study

    summary_path = out / "summary.csv"
    if summary_path.exists():
        raise SystemExit(f"{summary_path} exists: a finished run is never overwritten")
    started = time.monotonic()
    inputs = out / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    log_path = out / "run.log"
    commit = os.environ.get("QUANTPULSE_COMMIT") or "unknown"
    log_path.write_text(f"as-of: {as_of}\ncommit: {commit}\n")

    def log(line: str) -> None:
        with log_path.open("a") as handle:
            handle.write(line + "\n")

    bars, page_views = study.load_inputs(study.get_engine(), as_of)
    factor_path = inputs / "factor_bars.csv"
    if not factor_path.exists():
        start = pd.to_datetime(bars["date"]).min().date()
        start -= dt.timedelta(days=FACTOR_FETCH_MARGIN_DAYS)
        fetched = study.fetch_factor_bars(start, dt.date.fromisoformat(as_of))
        fetched.to_csv(factor_path, index=False)
    # Read back even after a fetch, so a run on saved bars sees exactly what this one saw.
    factor_bars = pd.read_csv(factor_path, float_precision="round_trip")
    factor_bars["date"] = pd.to_datetime(factor_bars["date"]).dt.date

    cells_path = out / "cells.csv"
    pd.DataFrame(columns=study.CELL_COLUMNS).to_csv(cells_path, index=False)

    def on_market(code: str, cells: pd.DataFrame) -> None:
        cells.to_csv(cells_path, mode="a", header=False, index=False)
        origins = sorted(set(cells["origin_date"]))
        dates = " ".join(d.isoformat() for d in origins) if origins else "no origins"
        log(f"{code}: {dates}")
        logger.info("%s: %d cells written", code, len(cells))

    _, summary = study.outside_information(
        as_of, bars, page_views, factor_bars, on_market=on_market
    )
    pd.DataFrame([dataclasses.asdict(row) for row in summary]).to_csv(summary_path, index=False)
    log(f"seconds: {time.monotonic() - started:.0f}")
    logger.info("Outside information: %d summary rows in %s", len(summary), out)


def _fixed_defaults(exchange: str | None, n_origins: int, as_of: str | None) -> None:
    """Report whether a fixed configuration is non-inferior to the tuned candidate."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.fixed_defaults import CANDIDATE, CONTROL, fixed_defaults

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = fixed_defaults(engine, code, n_origins=n_origins, as_of=as_of)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        if table.empty:
            logger.warning("%s: no arm had origins to compare", code)
            continue
        margin = table.attrs["margin"]
        logger.info(
            "%s fixed defaults: %d origins x %d seeds, %s to %s, margin %.4f",
            code,
            table.attrs["origins"],
            table.attrs["seeds"],
            table.attrs["first_origin"],
            table.attrs["last_origin"],
            margin,
        )
        logger.info(
            "%-14s %-8s %-9s %-7s %-10s %-9s %-6s %s",
            "arm",
            "holdout",
            f"vs {CONTROL}",
            "t",
            "worst(95)",
            "verdict",
            "fits",
            "favours",
        )
        for row in table.to_dict("records"):
            se = row["std_error"]
            if row["arm"] == CONTROL:
                verdict = "control"
            else:
                verdict = "OK" if row["non_inferior"] else "not shown"
            logger.info(
                "%-14s %-8.4f %+-9.4f %-+7.2f %+-10.4f %-9s %-6d %d/%d",
                row["arm"],
                row["mean_holdout_ic"],
                row["mean_delta"],
                row["mean_delta"] / se if se else float("nan"),
                row["lower_bound"],
                verdict,
                row["fits_per_candidate"],
                row["n_favour"],
                row["n_origins"],
            )
        spread = table.attrs["paired_seed_spread"]
        logger.info(
            "  paired seed spread (the floor a paired difference must clear): %s",
            ", ".join(f"{k} {v:.4f}" for k, v in spread.items()),
        )
        cand = next((r for r in table.to_dict("records") if r["arm"] == CANDIDATE), None)
        if cand is None:
            continue
        # The verdict is read off the pre-registered candidate only. The other fixed arm is shown
        # for whether the particular fixed point matters, and is never eligible: picking whichever
        # fixed arm scored better would be selecting on the holdout by a shorter route.
        if cand["non_inferior"]:
            logger.info(
                "  %s is non-inferior: its worst plausible loss %+.4f is inside the margin -%.4f, "
                "at %d fit(s) a candidate against %d — replacing the tuner is supported on this "
                "evidence, subject to a live check",
                CANDIDATE,
                cand["lower_bound"],
                margin,
                cand["fits_per_candidate"],
                next(
                    r["fits_per_candidate"] for r in table.to_dict("records") if r["arm"] == CONTROL
                ),
            )
        else:
            logger.info(
                "  %s is not shown non-inferior: its worst plausible loss %+.4f is beyond the "
                "margin -%.4f — keep the tuner on this market",
                CANDIDATE,
                cand["lower_bound"],
                margin,
            )


def _tuning_budget(exchange: str | None, n_origins: int, as_of: str | None) -> None:
    """Report whether the tuner's budget, or its search at all, buys a better candidate."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.tuning_budget import CONTROL, tuning_budget

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = tuning_budget(engine, code, n_origins=n_origins, as_of=as_of)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        if table.empty:
            logger.warning("%s: no rule had enough shared origins to compare", code)
            continue
        floor = table.attrs["seed_spread"]
        logger.info(
            "%s tuning budget: %d origins x %d seeds, %s to %s",
            code,
            table.attrs["origins"],
            table.attrs["seeds"],
            table.attrs["first_origin"],
            table.attrs["last_origin"],
        )
        logger.info(
            "%-11s %-11s %-9s %-9s %-7s %-7s %s",
            "rule",
            "sees",
            "holdout",
            f"vs {CONTROL}",
            "t",
            "autocorr",
            "favours",
        )
        for row in table.to_dict("records"):
            se = row["std_error"]
            logger.info(
                "%-11s %-11s %-9.4f %+-9.4f %-+7.2f %-+7.2f %d/%d",
                row["rule"],
                row["sees"],
                row["mean_holdout_ic"],
                row["mean_delta"],
                row["mean_delta"] / se if se else float("nan"),
                row["delta_autocorr"],
                row["n_favour"],
                row["n_origins"],
            )
        # The floor belongs to this procedure and is measured on this run, so it is printed with
        # the table rather than left to be looked up: every line above is read against it.
        logger.info(
            "  seed spread %.4f — the floor these differences must clear; origin sd %.4f "
            "against per-fit sd %.4f",
            floor,
            table.attrs["control_origin_sd"],
            table.attrs["control_fit_sd"],
        )
        biggest = max(
            (r for r in table.to_dict("records") if r["sees"] == "cv_ic"),
            key=lambda r: abs(r["mean_delta"]),
        )
        if abs(biggest["mean_delta"]) < floor:
            logger.info(
                "  every arm differs from %s by less than the seed moves it (%.4f < %.4f), so "
                "this run is underpowered to rank them rather than evidence that they agree",
                CONTROL,
                abs(biggest["mean_delta"]),
                floor,
            )
        blind = [r for r in table.to_dict("records") if r["rule"].startswith("rand")]
        if blind and max(r["mean_delta"] for r in blind) >= 0:
            logger.info(
                "  a sampler that never reads the objective is not worse than %s — the informed "
                "trials are carrying nothing, so a larger budget is the wrong lever",
                CONTROL,
            )

        transfer = table.attrs.get("transfer")
        if transfer is None or transfer.empty:
            return
        logger.info("%s: does a fold score order the holdout? (Spearman within a cell)", code)
        logger.info(
            "%-13s %-15s %-10s %-8s %-7s %-10s %s",
            "what",
            "ordered on",
            "trials",
            "rho",
            "t",
            "corrected",
            "positive",
        )
        for row in transfer.to_dict("records"):
            se = row["std_error"]
            bound = row.get("disattenuated")
            # A correlation cannot exceed 1 in magnitude, so a correction that lands outside that
            # range is not a large correlation — it is the formula failing because the reliability
            # it divides by is too small or too noisily estimated to correct against.
            if bound is None or bound != bound:
                shown = "-"
            elif abs(bound) > 1:
                shown = "invalid"
            else:
                shown = f"{bound:+.3f}"
            logger.info(
                "%-13s %-15s %-10s %+-8.3f %-+7.2f %-10s %d/%d",
                row["name"],
                row["against"],
                row["trials"],
                row["mean_rho"],
                row["mean_rho"] / se if se else float("nan"),
                shown,
                row["n_positive"],
                row["n_origins"],
            )
        rows = {r["name"]: r for r in transfer.to_dict("records")}

        def t_of(row: dict[str, float] | None) -> float:
            if not row or not row["std_error"]:
                return float("nan")
            return float(row["mean_rho"]) / float(row["std_error"])

        cv, rel = rows.get("cv_all"), rows.get("reliability")
        # Reliability is the control that does not depend on any capped parameter: a measure
        # cannot correlate with anything more strongly than it correlates with itself. Without
        # it, "the folds carry no information" and "the holdout score is not reproducible enough
        # to correlate with anything" are indistinguishable, and only the first is a finding.
        if cv and rel:
            cv_t, rel_t = t_of(cv), t_of(rel)
            bound = cv.get("disattenuated")
            if abs(rel_t) < 2 or rel["mean_rho"] <= 0:
                logger.info(
                    "  the holdout score does not reproduce across seeds (rho %+.3f, t %+.2f), so "
                    "nothing can be shown to correlate with it — the fold question is unanswerable "
                    "at trial level, and the arm comparisons are reading mostly fit noise",
                    rel["mean_rho"],
                    rel_t,
                )
            elif bound is not None and bound == bound and abs(bound) > 1:
                logger.info(
                    "  holdout reliability rho %+.3f (t %+.2f) resolves but is too small to "
                    "correct against — the corrected fold correlation lands at %+.3f, outside the "
                    "range a correlation can take, so rule 3 cannot fire on it and the fold "
                    "question stays unanswered; what the low reliability says about the arms is "
                    "the finding",
                    rel["mean_rho"],
                    rel_t,
                    bound,
                )
            elif abs(cv_t) < 2 and bound is not None and bound == bound and abs(bound) < 0.2:
                logger.info(
                    "  the holdout score reproduces (rho %+.3f, t %+.2f) and the folds still do "
                    "not order it (rho %+.3f, corrected for that reliability at most %+.3f) — a "
                    "real null, so no rule selecting on fold IC can work",
                    rel["mean_rho"],
                    rel_t,
                    cv["mean_rho"],
                    bound,
                )
            else:
                logger.info(
                    "  holdout reliability rho %+.3f (t %+.2f); fold correlation rho %+.3f "
                    "(t %+.2f), corrected %s — neither a clean null nor a clean effect",
                    rel["mean_rho"],
                    rel_t,
                    cv["mean_rho"],
                    cv_t,
                    f"{bound:+.3f}" if bound is not None and bound == bound else "n/a",
                )
        # The learning rate stays as a secondary control, with the caveat that a market whose
        # ceiling compresses its range cannot supply one.
        lr = rows.get("lr_all")
        if lr:
            logger.info(
                "  secondary control, learning rate vs holdout: rho %+.3f (t %+.2f)",
                lr["mean_rho"],
                t_of(lr),
            )


def _retrain_value(exchange: str | None) -> None:
    """Report whether a freshly fitted model beats an older one on the same window."""
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.retrain_value import retrain_value

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = retrain_value(engine, code)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        if table.empty:
            logger.warning("%s: no lag had enough shared windows to compare", code)
            continue
        logger.info(
            "%s retrain value: %d origins x %d seeds",
            code,
            table.attrs["origins"],
            table.attrs["seeds"],
        )
        logger.info(
            "%-12s %-11s %-10s %-7s %s", "lag (days)", "fresh-stale", "std err", "t", "favour fresh"
        )
        for row in table.to_dict("records"):
            se = row["std_error"]
            logger.info(
                "%-12d %+-11.4f %-10.4f %-+7.2f %d/%d",
                row["lag_days"],
                row["mean_delta"],
                se,
                row["mean_delta"] / se if se else float("nan"),
                row["n_favour_fresh"],
                row["n_windows"],
            )
        worst = min(table.to_dict("records"), key=lambda r: r["mean_delta"])
        if worst["mean_delta"] + 2 * worst["std_error"] < 0:
            logger.info(
                "  retraining costs %+.4f IC at a lag of %d days and the window resolves it — "
                "a fresher model is not automatically a better one, so the cadence rests on "
                "the promotion gate rather than on freshness",
                worst["mean_delta"],
                worst["lag_days"],
            )
        else:
            logger.info(
                "  no lag shows a difference this window can resolve — retraining is not "
                "measurably better than leaving the model alone"
            )


def _baseline(exchange: str | None) -> None:
    """Compare the champion against simpler models on one shared holdout.

    The question the ML Test Score audit found unanswered: does the LightGBM layer beat a
    momentum rule? Reports every competitor on the same exam so the answer is comparable
    rather than anecdotal.
    """
    from quantpulse.config import get_settings
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.db import get_engine
    from quantpulse.ml.baselines import compare_baselines

    engine = get_engine()
    for code in [exchange] if exchange else sorted(EXCHANGES):
        try:
            table = compare_baselines(engine, code, tracking_uri=get_settings().mlflow_tracking_uri)
        except ValueError as exc:
            logger.error("%s: %s", code, exc)
            continue
        logger.info(
            "%s holdout %s -> %s (%s sessions)",
            code,
            table.attrs["holdout_start"],
            table.attrs["holdout_end"],
            table.attrs["holdout_days"],
        )
        logger.info("%-22s %-9s %-9s %-9s %-9s", "model", "IC", "sharpe", "ann.ret", "max dd")
        for row in table.to_dict("records"):
            logger.info(
                "%-22s %-9.4f %-9.2f %-8.2f%% %-8.2f%%",
                row["model"],
                row["holdout_ic"],
                row["holdout_sharpe"],
                row["holdout_annual_return"] * 100,
                row["holdout_max_drawdown"] * 100,
            )


def _sensitivity() -> None:
    """Report how the backtest holds up across trading-cost and borrow assumptions."""
    import pandas as pd
    from sqlalchemy import func, select

    from quantpulse.db import Price, get_engine
    from quantpulse.db.scores import newest_scores
    from quantpulse.ml.sensitivity import breakeven_cost, cost_sensitivity

    scores = newest_scores().subquery()
    in_21_days = func.lead(Price.close, 21).over(partition_by=Price.ticker, order_by=Price.date)
    returns = select(
        Price.ticker, Price.date, (in_21_days / Price.close - 1).label("fwd_ret")
    ).subquery()
    panel = pd.read_sql(
        select(scores.c.date, scores.c.ticker, scores.c.score.label("pred"), returns.c.fwd_ret)
        .join(returns, (returns.c.ticker == scores.c.ticker) & (returns.c.date == scores.c.date))
        .where(returns.c.fwd_ret.is_not(None)),
        get_engine(),
    )
    if panel.empty:
        logger.error('No scored panel available — see docs/runbook.md, "Replaying a market", first')
        sys.exit(1)

    rows = cost_sensitivity(panel)
    logger.info(
        "%-12s %-10s %-12s %-8s %-10s", "round-trip", "borrow", "annual ret", "sharpe", "max dd"
    )
    for r in rows:
        logger.info(
            "%-12.2f%% %-9.1f%% %-11.2f%% %-8.2f %-9.2f%%",
            r.round_trip_cost * 100,
            r.borrow_rate * 100,
            r.annual_return * 100,
            r.sharpe,
            r.max_drawdown * 100,
        )
    be = breakeven_cost(rows)
    ceiling = max(r.round_trip_cost for r in rows)
    if be is None:
        summary = "never profitable — no edge to erode"
    elif math.isinf(be):
        summary = f"above {ceiling * 100:.2f}% — still profitable at the harshest cost tested"
    else:
        summary = f"{be * 100:.2f}%"
    logger.info("Breakeven round-trip cost (no borrow): %s", summary)


def _quality(start: dt.date, end: dt.date) -> None:
    import pandas as pd

    from quantpulse.data.calendar import trading_days
    from quantpulse.data.quality import failed_checks, run_quality_checks
    from quantpulse.data.universe import active_tickers
    from quantpulse.db import get_engine, get_session

    with get_session() as session:
        tickers = active_tickers(session)
    bars = pd.read_sql(
        "SELECT ticker, date, open, high, low, close, volume FROM prices "
        "WHERE date BETWEEN %(start)s AND %(end)s",
        get_engine(),
        params={"start": start, "end": end},
    )
    results = run_quality_checks(bars, trading_days(start, end), tickers)
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        logger.info("%-18s %s %s", r.name, status, r.details or "")
    if failed_checks(results):
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="quantpulse")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Run Alembic migrations to head")
    sub.add_parser("sync-universe", help="Sync configs/universe.yaml into the database")

    backfill = sub.add_parser("backfill", help="Fetch and upsert daily bars for the universe")
    backfill.add_argument("--start", type=dt.date.fromisoformat, default=None)
    backfill.add_argument(
        "--end",
        type=dt.date.fromisoformat,
        default=None,
        help="Last date to fetch. Default: each market's newest closed session, or the one before "
        "it while that market trades. A date whose fetch would reach a session that has not "
        "closed is refused",
    )
    backfill.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")

    quality = sub.add_parser("quality", help="Run data-quality checks on stored prices")
    quality.add_argument("--start", type=dt.date.fromisoformat, required=True)
    quality.add_argument("--end", type=dt.date.fromisoformat, required=True)

    sub.add_parser("features", help="Compute and store features from ingested bars")
    sub.add_parser(
        "short-interest", help="Fetch short interest for the options-bearing names (research)"
    )
    sub.add_parser("page-views", help="Fetch Wikipedia page views for every market (research)")
    sub.add_parser("options-book", help="Rebuild the paper options book (ADR 0008)")
    sub.add_parser("watchlist", help="Sync the research watchlist and refresh its data")
    sub.add_parser("ownership", help="Fetch insider trades and 5%% stakes from SEC EDGAR")
    sub.add_parser("fundamentals", help="Fetch company fundamentals from SEC EDGAR's XBRL facts")
    options_snapshot = sub.add_parser(
        "options-snapshot", help="Snapshot live option chains for the universe"
    )
    options_snapshot.add_argument(
        "--force",
        action="store_true",
        help=(
            "Snapshot even before the close. Testing only: off-hours IV is stale and "
            "overwrites good post-close rows for the same snapshot_date."
        ),
    )
    sub.add_parser("sensitivity", help="Backtest sensitivity to trading cost and borrow rate")
    base = sub.add_parser("baseline", help="Compare the champion against simpler models")
    stale = sub.add_parser("staleness", help="Report how fast a frozen model loses skill")
    stale.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    retr = sub.add_parser(
        "retrain-value", help="Report whether retraining beats leaving a model alone"
    )
    retr.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    budget = sub.add_parser(
        "tuning-budget",
        help="Report whether the tuner's trial budget or its search buys a better candidate",
    )
    budget.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    fixed = sub.add_parser(
        "fixed-defaults",
        help="Report whether a fixed configuration can replace the tuner (non-inferiority)",
    )
    fixed.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    fixed.add_argument("--origins", type=int, default=20, help="Rolling origins per market")
    outside = sub.add_parser(
        "outside-info",
        help="Run the pre-registered outside-information study (attention and exposures)",
    )
    outside.add_argument("--as-of", required=True, help="Cut every input at this date (YYYY-MM-DD)")
    outside.add_argument(
        "--out", required=True, type=Path, help="Folder for inputs, cells, summary and run.log"
    )
    fwd = sub.add_parser(
        "shadow-forward",
        help="Report the shadow run's forward evidence (results hidden until the window closes)",
    )
    fwd.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    stat = sub.add_parser(
        "status", help="Freshness, coverage, champions, the shadow run and the dates ahead"
    )
    stat.add_argument("--verdict-dir", default=None, help="Shadow verdict directory")
    dec = sub.add_parser("decisions", help="Report whether any standing decision has reopened")
    dec.add_argument("--verdict-dir", default=None, help="Shadow verdict directory")
    fvrp = sub.add_parser(
        "forward-vrp",
        help="Report implied volatility against the volatility that then arrived",
    )
    fvrp.add_argument("--exchange", default="XNYS", help="Market with option data (XNYS)")
    fvrp.add_argument("--first", required=True, help="First snapshot date (YYYY-MM-DD)")
    fvrp.add_argument(
        "--as-of",
        required=True,
        help="Score only windows closed by this session (YYYY-MM-DD), so a rerun reproduces it",
    )
    champ = sub.add_parser(
        "champion-forward",
        help="Score one model version against the standing competitor on sessions it never saw",
    )
    champ.add_argument("--exchange", required=True, help="Market code, e.g. XJSE")
    champ.add_argument("--version", required=True, help="Registered model version, e.g. 3")
    champ.add_argument(
        "--data-end",
        required=True,
        help="Last session of the data the version was fitted on (YYYY-MM-DD)",
    )
    champ.add_argument(
        "--as-of",
        required=True,
        help="Score only labels matured by this session (YYYY-MM-DD), so a rerun reproduces it",
    )
    fixed.add_argument(
        "--as-of",
        default=None,
        help="Truncate the panel to this date (YYYY-MM-DD) so a run reproduces an earlier one",
    )
    budget.add_argument(
        "--origins",
        type=int,
        default=20,
        help="Rolling origins per market (hours of compute — 20 took about 5)",
    )
    budget.add_argument(
        "--as-of",
        default=None,
        help="Truncate the panel to this date (YYYY-MM-DD) so a run reproduces an earlier one",
    )
    abl = sub.add_parser("ablation", help="Report which features earn their place")
    prn = sub.add_parser("prune", help="Select a feature set from evidence and measure it")
    prn.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    abl.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    dem = sub.add_parser("demote", help="Withdraw a promotion and fall back")
    dem.add_argument("--exchange", required=True, help="Market code, e.g. XJSE")
    dem.add_argument("--reason", required=True, help="Why — recorded in the audit row")
    dem.add_argument("--version", default=None, help="Version to demote (default: champion)")
    dem.add_argument("--dry-run", action="store_true", help="Report the plan, change nothing")
    base.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    trn = sub.add_parser("train", help="Train, evaluate, and maybe promote a model")
    trn.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")
    score = sub.add_parser("score", help="Score features with the champion model")
    score.add_argument(
        "--replay",
        action="store_true",
        help="Score the full feature history (pre-champion dates are an in-sample replay). Always "
        "name one market with --exchange, or every market is replayed. Never replay a market once "
        "a version other than its current champion has scored any of its days: the paper books "
        "lose their live record (docs/runbook.md, Replaying a market)",
    )
    score.add_argument("--exchange", default=None, help="Limit to one market, e.g. XJSE")

    args = parser.parse_args(argv)
    if args.command == "init-db":
        _alembic_upgrade()
    elif args.command == "sync-universe":
        _sync_universe()
    elif args.command == "backfill":
        _backfill(args.start, args.end, args.exchange)
    elif args.command == "quality":
        _quality(args.start, args.end)
    elif args.command == "features":
        _features()
    elif args.command == "options-snapshot":
        _options_snapshot(args.force)
    elif args.command == "short-interest":
        _short_interest()
    elif args.command == "page-views":
        _page_views()
    elif args.command == "options-book":
        _options_book()
    elif args.command == "watchlist":
        _watchlist()
    elif args.command == "ownership":
        _ownership()
    elif args.command == "fundamentals":
        _fundamentals()
    elif args.command == "sensitivity":
        _sensitivity()
    elif args.command == "baseline":
        _baseline(args.exchange)
    elif args.command == "ablation":
        _ablation(args.exchange)
    elif args.command == "prune":
        _prune(args.exchange)
    elif args.command == "staleness":
        _staleness(args.exchange)
    elif args.command == "retrain-value":
        _retrain_value(args.exchange)
    elif args.command == "tuning-budget":
        _tuning_budget(args.exchange, args.origins, args.as_of)
    elif args.command == "shadow-forward":
        _shadow_forward(args.exchange)
    elif args.command == "status":
        _status(args.verdict_dir)
    elif args.command == "decisions":
        _decisions(args.verdict_dir)
    elif args.command == "forward-vrp":
        _forward_vrp(args.exchange, args.first, args.as_of)
    elif args.command == "champion-forward":
        _champion_forward(args.exchange, args.version, args.data_end, args.as_of)
    elif args.command == "fixed-defaults":
        _fixed_defaults(args.exchange, args.origins, args.as_of)
    elif args.command == "outside-info":
        _outside_info(args.as_of, args.out)
    elif args.command == "demote":
        _demote(args.exchange, args.reason, args.version, args.dry_run)
    elif args.command == "train":
        _train(args.exchange)
    elif args.command == "score":
        _score(args.replay, args.exchange)


if __name__ == "__main__":
    main()
