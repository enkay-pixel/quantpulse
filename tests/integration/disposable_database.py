"""A database of its own for each integration run, dropped when the run ends.

Every run used to share the name `market_test`, so two runs at once on one Postgres dropped it
under each other and both failed. A run now creates `market_test_<12 hex digits>` and stays
connected to it until it ends. That connection marks the database as in use: Postgres refuses a
plain DROP DATABASE while anyone is connected, and closes the connection itself when a run is
killed. So a test database with nobody connected was left behind, and the next run drops it.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from uuid import uuid4

from sqlalchemy import Connection, NullPool, create_engine, text
from sqlalchemy.exc import OperationalError

# Only names of this exact shape are ever dropped. The bare `market_test` is not one: a checkout
# from before this module may be using it, and does not stay connected to it.
RUN_DATABASE = re.compile(r"market_test_[0-9a-f]{12}")

# Held from the look for left-behind databases until the run is connected to its own, so that no
# run can see another's new database before the connection that marks it. Any fixed number does.
SETUP_LOCK = 7_301_945


@contextmanager
def disposable_database(server: str) -> Iterator[str]:
    """Create a database on `server` (a URL up to the database name) and yield its URL."""
    # `postgres` exists on every server, so all runs meet on the same lock and none has to
    # connect to the live database. NullPool closes for real, which is what releases the lock.
    maintenance = create_engine(
        f"{server}/postgres", isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    name = f"market_test_{uuid4().hex[:12]}"
    url = f"{server}/{name}"
    with maintenance.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SETUP_LOCK})
        _drop_left_behind(conn)
        conn.execute(text(f"CREATE DATABASE {name}"))
        in_use = create_engine(url, poolclass=NullPool).connect()
    try:
        yield url
    finally:
        in_use.close()
        with maintenance.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))


def _drop_left_behind(conn: Connection) -> None:
    unused = conn.execute(
        text(
            "SELECT datname FROM pg_database d WHERE NOT EXISTS "
            "(SELECT FROM pg_stat_activity a WHERE a.datname = d.datname)"
        )
    ).scalars()
    for name in filter(RUN_DATABASE.fullmatch, unused.all()):
        # Never WITH (FORCE) here: if somebody connected since the look, Postgres refuses and
        # the database stays.
        with suppress(OperationalError):
            conn.execute(text(f"DROP DATABASE IF EXISTS {name}"))
