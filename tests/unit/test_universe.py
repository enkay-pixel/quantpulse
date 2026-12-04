import datetime as dt
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.orm import Session

from quantpulse.data import universe as universe_mod
from quantpulse.data.calendar import EXCHANGES
from quantpulse.data.universe import is_listed, listed_count, load_universe, options_tickers


def write_universe(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "universe.yaml"
    path.write_text(content)
    return path


def test_load_universe_parses_types_and_uppercases(tmp_path: Path) -> None:
    path = write_universe(tmp_path, "etfs:\n  - spy\nstocks:\n  - AAPL\n  - msft\n")
    entries = load_universe(path)
    assert {(e.ticker, e.asset_type) for e in entries} == {
        ("SPY", "etf"),
        ("AAPL", "stock"),
        ("MSFT", "stock"),
    }


def test_load_universe_rejects_duplicates(tmp_path: Path) -> None:
    path = write_universe(tmp_path, "etfs:\n  - SPY\nstocks:\n  - SPY\n")
    with pytest.raises(ValueError, match="Duplicate"):
        load_universe(path)


def test_load_universe_rejects_empty(tmp_path: Path) -> None:
    path = write_universe(tmp_path, "etfs: []\nstocks: []\n")
    with pytest.raises(ValueError, match="no tickers"):
        load_universe(path)


NESTED = "exchanges:\n  XAMS:\n    stocks:\n      - ASML.AS\n      - OCI.AS\n"


def test_a_delisted_ticker_stays_in_the_universe_with_its_last_session(tmp_path: Path) -> None:
    """Kept, not dropped: removing it would take its history out of training."""
    path = write_universe(tmp_path, NESTED + "delisted:\n  oci.as: 2026-11-26\n")
    entries = {e.ticker: e for e in load_universe(path)}
    assert set(entries) == {"ASML.AS", "OCI.AS"}
    assert entries["OCI.AS"].last_session == dt.date(2026, 11, 26)
    assert entries["OCI.AS"].exchange == "XAMS"
    assert entries["ASML.AS"].last_session is None


def test_a_delisting_for_a_ticker_outside_the_universe_is_refused(tmp_path: Path) -> None:
    """A typo would otherwise be ignored, and the real ticker kept being retried."""
    path = write_universe(tmp_path, NESTED + "delisted:\n  OCI.A: 2026-11-26\n")
    with pytest.raises(ValueError, match=r"OCI\.A is not in the universe"):
        load_universe(path)


@pytest.mark.parametrize("value", ["soon", "2026-11-26 16:00:00", "[2026-11-26]", "2026-11"])
def test_a_delisting_needs_a_date(tmp_path: Path, value: str) -> None:
    path = write_universe(tmp_path, NESTED + f"delisted:\n  OCI.AS: {value}\n")
    with pytest.raises(ValueError, match=r"OCI\.AS"):
        load_universe(path)


def test_a_delisted_block_must_be_a_mapping(tmp_path: Path) -> None:
    path = write_universe(tmp_path, NESTED + "delisted:\n  - OCI.AS\n")
    with pytest.raises(ValueError, match="must map each ticker"):
        load_universe(path)


def test_a_ticker_is_listed_through_its_last_session_and_not_after() -> None:
    last = dt.date(2026, 11, 26)
    assert is_listed(None, dt.date(2030, 1, 1))
    assert is_listed(last, last)
    assert not is_listed(last, dt.date(2026, 11, 27))
    assert listed_count([None, last, None], last) == 3
    assert listed_count([None, last, None], dt.date(2026, 11, 27)) == 2


def test_repo_universe_file_is_valid() -> None:
    repo_file = Path(__file__).parents[2] / "configs" / "universe.yaml"
    entries = load_universe(repo_file)
    assert len(entries) >= 40


def test_every_registered_market_is_fully_onboarded() -> None:
    """The checklist a new market must clear before it ingests, from the M12 London pilot.

    A market in the registry needs stocks to rank, its own benchmark fund in its universe (the
    book is judged against it), enough names for ~10 a side at its quantile width, and a
    canonical Wikipedia title per stock for the attention page. Missing any of these fails
    quietly downstream — an empty book, a benchmark chart with no line — so it fails here.
    The one item that needs the vendor, each listing quoted in its market's currency, is checked
    by the backfill instead (`test_quote_currency.py`).
    """
    from quantpulse.data.calendar import EXCHANGES
    from quantpulse.research.attention import load_titles, without_article

    root = Path(__file__).parents[2]
    entries = load_universe(root / "configs" / "universe.yaml")
    titles = load_titles(root / "configs" / "attention.yaml")
    # Listed as having no English article is a decision; absent is an omission.
    titles_or_none = set(titles) | without_article(root / "configs" / "attention.yaml")
    for code, ex in EXCHANGES.items():
        stocks = [e.ticker for e in entries if e.exchange == code and e.asset_type == "stock"]
        etfs = {e.ticker for e in entries if e.exchange == code and e.asset_type == "etf"}
        assert ex.benchmark in etfs, f"{code}: its benchmark {ex.benchmark} is not in its universe"
        assert round(len(stocks) * ex.quantile_width) >= 8, f"{code}: too few names per side"
        missing = [t for t in stocks if t not in titles_or_none]
        assert not missing, f"{code}: no Wikipedia title for {missing}"


# --- options_tickers ----------------------------------------------------------------
#
# The single place that answers "which markets have chains to snapshot?". The CLI, the
# option_chains asset, and its quality check all narrow through it; they used to each
# carry their own copy of the rule, and the CLI's copy was missing entirely.


@pytest.fixture
def recorded_exchanges(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Capture which exchange codes get queried, without needing a database."""
    asked: list[str | None] = []

    def fake_active_tickers(session: Session, exchange: str | None = None) -> list[str]:
        asked.append(exchange)
        return [f"{exchange}-A", f"{exchange}-B"]

    monkeypatch.setattr(universe_mod, "active_tickers", fake_active_tickers)
    return asked


#: A stand-in session — the stubbed active_tickers never touches it.
NO_SESSION = cast(Session, object())


def test_options_tickers_skips_markets_without_chains(
    recorded_exchanges: list[str | None],
) -> None:
    """The bug this guards: the CLI passed the whole universe, JSE names included."""
    tickers = options_tickers(NO_SESSION)

    assert "XJSE" not in recorded_exchanges  # no free JSE chain data exists
    assert recorded_exchanges == ["XNYS"]
    assert tickers == ["XNYS-A", "XNYS-B"]


def test_options_tickers_covers_every_options_bearing_market(
    recorded_exchanges: list[str | None],
) -> None:
    """Derived from the registry, so a market that gains `has_options` is picked up."""
    options_tickers(NO_SESSION)

    assert set(recorded_exchanges) == {c for c, e in EXCHANGES.items() if e.has_options}
