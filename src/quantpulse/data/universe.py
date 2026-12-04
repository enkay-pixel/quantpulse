"""Load the configured trading universe and sync it into the database."""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from quantpulse.data.calendar import DEFAULT_EXCHANGE, EXCHANGES, get_exchange
from quantpulse.db import UniverseMember


@dataclass(frozen=True)
class UniverseEntry:
    ticker: str
    asset_type: str  # 'stock' | 'etf'
    exchange: str = DEFAULT_EXCHANGE
    last_session: dt.date | None = None  # set once delisted: the last session it traded


def is_listed(last_session: dt.date | None, day: dt.date) -> bool:
    """Whether a ticker with this last session could have a bar on `day`."""
    return last_session is None or day <= last_session


def _parse_delisted(raw: Any, tickers: set[str]) -> dict[str, dt.date]:
    """The `delisted:` block, as ticker -> last session. Every ticker must be in the universe:
    a delisting is recorded on a member, and a typo would otherwise be silently ignored."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("`delisted:` must map each ticker to its last session (YYYY-MM-DD)")
    parsed: dict[str, dt.date] = {}
    for ticker, value in raw.items():
        name = str(ticker).upper()
        if name not in tickers:
            raise ValueError(f"Delisted ticker {name} is not in the universe")
        if isinstance(value, dt.datetime) or not isinstance(value, dt.date | str):
            raise ValueError(f"Delisted ticker {name} needs a last session date, got {value!r}")
        try:
            parsed[name] = value if isinstance(value, dt.date) else dt.date.fromisoformat(value)
        except ValueError:
            raise ValueError(
                f"Delisted ticker {name}: {value!r} is not a YYYY-MM-DD date"
            ) from None
    return parsed


def load_universe(path: Path) -> list[UniverseEntry]:
    """Parse the universe file.

    Accepts both shapes: the flat `etfs:`/`stocks:` layout (treated as the default
    exchange) and the nested `exchanges: {CODE: {etfs, stocks}}` layout. A top-level
    `delisted: {TICKER: last session}` marks members that stopped trading; they stay in
    the universe, so their history keeps training their market's models.
    """
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"Universe file {path} must be a mapping")

    blocks: list[tuple[str, Any]]
    if "exchanges" in raw:
        blocks = [(code.upper(), block or {}) for code, block in (raw["exchanges"] or {}).items()]
    else:
        blocks = [(DEFAULT_EXCHANGE, raw)]

    entries: list[UniverseEntry] = []
    for code, block in blocks:
        get_exchange(code)  # reject typos here rather than at ingest time
        for asset_type, key in (("etf", "etfs"), ("stock", "stocks")):
            for ticker in block.get(key) or []:
                entries.append(
                    UniverseEntry(ticker=str(ticker).upper(), asset_type=asset_type, exchange=code)
                )
    if not entries:
        raise ValueError(f"Universe file {path} contains no tickers")
    tickers = [e.ticker for e in entries]
    duplicates = {t for t in tickers if tickers.count(t) > 1}
    if duplicates:
        raise ValueError(f"Duplicate tickers in universe: {sorted(duplicates)}")
    delisted = _parse_delisted(raw.get("delisted"), set(tickers))
    return [replace(e, last_session=delisted.get(e.ticker)) for e in entries]


def sync_universe(session: Session, entries: list[UniverseEntry]) -> dict[str, int]:
    """Upsert configured entries; deactivate members that left the file. Returns counts."""
    existing = {m.ticker: m for m in session.scalars(select(UniverseMember))}
    configured = {e.ticker for e in entries}
    added = updated = deactivated = 0
    for entry in entries:
        member = existing.get(entry.ticker)
        if member is None:
            session.add(
                UniverseMember(
                    ticker=entry.ticker,
                    asset_type=entry.asset_type,
                    exchange=entry.exchange,
                    active=True,
                    last_session=entry.last_session,
                )
            )
            added += 1
        elif (
            not member.active
            or member.asset_type != entry.asset_type
            or member.exchange != entry.exchange
            or member.last_session != entry.last_session
        ):
            member.active = True
            member.asset_type = entry.asset_type
            member.exchange = entry.exchange
            member.last_session = entry.last_session
            updated += 1
    for ticker, member in existing.items():
        if ticker not in configured and member.active:
            member.active = False
            deactivated += 1
    return {"added": added, "updated": updated, "deactivated": deactivated}


def active_tickers(
    session: Session, exchange: str | None = None, on: dt.date | None = None
) -> list[str]:
    """Active tickers, optionally for one exchange (None = every market).

    With `on`, only those still listed that day: a delisted ticker stays active so its
    history trains, but asking the vendor for a bar after its last session gets nothing.
    """
    stmt = select(UniverseMember.ticker).where(UniverseMember.active)
    if exchange:
        stmt = stmt.where(UniverseMember.exchange == exchange)
    if on is not None:
        stmt = stmt.where(
            UniverseMember.last_session.is_(None) | (UniverseMember.last_session >= on)
        )
    return list(session.scalars(stmt.order_by(UniverseMember.ticker)))


def listed_count(last_sessions: Iterable[dt.date | None], day: dt.date) -> int:
    """How many of a market's active members could have a bar on `day`, given each one's last
    session: the denominator of that day's coverage."""
    return sum(is_listed(last, day) for last in last_sessions)


def options_tickers(session: Session) -> list[str]:
    """Active tickers in the markets where free option chains actually exist.

    The universe spans markets the options layer cannot serve — only XNYS has
    `has_options` — so option callers must narrow through here rather than reaching for
    `active_tickers()`. Passing the whole universe is not merely wasteful (a vendor
    round-trip per JSE name, each returning nothing); it puts the "which markets have
    options?" rule in every caller, where one of them will get it wrong.
    """
    return [
        ticker
        for code, ex in sorted(EXCHANGES.items())
        if ex.has_options
        for ticker in active_tickers(session, code)
    ]


def active_exchanges(session: Session) -> list[str]:
    """Exchange codes that currently have active members."""
    return list(
        session.scalars(
            select(UniverseMember.exchange)
            .where(UniverseMember.active)
            .distinct()
            .order_by(UniverseMember.exchange)
        )
    )
