"""Runs that share a Postgres must not drop each other's database, or anything that is not a run's.

The `test_db_url` fixture is one run. These tests start more of them beside it.
"""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from uuid import uuid4

import pytest
from disposable_database import disposable_database
from sqlalchemy import Connection, Engine, NullPool, create_engine, event, make_url, text

pytestmark = pytest.mark.integration

KILLED_RUN = """
import os, signal
from disposable_database import disposable_database
with disposable_database(os.environ["DATABASE_URL"].rsplit("/", 1)[0]) as url:
    print(url.rsplit("/", 1)[1], flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
"""


@pytest.fixture
def server(test_db_url: str) -> str:
    return test_db_url.rsplit("/", 1)[0]


@pytest.fixture
def admin(server: str) -> Iterator[Connection]:
    engine = create_engine(f"{server}/postgres", isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with engine.connect() as conn:
        yield conn


def _exists(admin: Connection, name: str | None) -> bool:
    query = text("SELECT count(*) FROM pg_database WHERE datname = :name")
    return admin.execute(query, {"name": name}).scalar_one() == 1


def test_runs_at_the_same_time_each_keep_their_own_database(
    server: str, admin: Connection, test_db_url: str
) -> None:
    """Neither the start nor the end of one run touches a database another run is using, even in
    a moment when that run's tests have no connection open."""
    with disposable_database(server) as first:
        with disposable_database(server) as second:
            names = [make_url(url).database for url in (test_db_url, first, second)]
            assert len(set(names)) == 3
            assert all(_exists(admin, name) for name in names)
        assert [_exists(admin, name) for name in names] == [True, True, False]
    assert [_exists(admin, name) for name in names] == [True, False, False]


def test_a_run_starting_while_another_sets_up_leaves_its_database_alone(
    server: str, admin: Connection
) -> None:
    """The worst moment to start: the other run's database exists, but that run is not connected
    to it yet, so it looks left behind. SQLAlchemy's `do_connect` event fires right there."""

    def second_run() -> None:
        with disposable_database(server):
            pass

    second: list[Future[None]] = []

    def start_second(_dialect: object, _record: object, _args: object, params: dict) -> None:
        if params["dbname"].startswith("market_test_") and not second:
            second.append(pool.submit(second_run))
            # Long enough to do the damage if nothing holds it back. When something does, it
            # waits for this run, so this can't wait for it to finish.
            wait(second, timeout=2)

    with ThreadPoolExecutor(1) as pool:
        event.listen(Engine, "do_connect", start_second)
        try:
            with disposable_database(server) as url:
                assert _exists(admin, make_url(url).database)
        finally:
            event.remove(Engine, "do_connect", start_second)
        second[0].result(timeout=30)


def test_a_run_that_fails_still_drops_its_database(server: str, admin: Connection) -> None:
    with pytest.raises(RuntimeError, match="the run broke"), disposable_database(server) as url:
        raise RuntimeError("the run broke")
    assert not _exists(admin, make_url(url).database)


def test_the_next_run_drops_what_a_killed_run_left_behind(
    server: str, admin: Connection, test_db_url: str
) -> None:
    killed = subprocess.run(
        [sys.executable, "-c", KILLED_RUN],
        env={**os.environ, "DATABASE_URL": test_db_url, "PYTHONPATH": str(Path(__file__).parent)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    name = killed.stdout.strip()

    # Postgres notices the dead process by itself, but not in the same instant.
    connected = text("SELECT count(*) FROM pg_stat_activity WHERE datname = :name")
    deadline = time.monotonic() + 30
    while admin.execute(connected, {"name": name}).scalar_one():
        assert time.monotonic() < deadline, f"{name} still has a connection"
        time.sleep(0.05)

    with disposable_database(server):
        assert not _exists(admin, name)


def test_an_unused_database_that_is_not_a_runs_is_left_alone(
    server: str, admin: Connection
) -> None:
    """The closest a name can come: ours with one character more, and nobody connected."""
    name = f"market_test_{uuid4().hex[:12]}x"
    admin.execute(text(f"CREATE DATABASE {name}"))
    try:
        with disposable_database(server):
            assert _exists(admin, name)
    finally:
        admin.execute(text(f"DROP DATABASE {name}"))
