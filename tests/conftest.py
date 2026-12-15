"""Keep the non-integration suites honestly free of a database.

Unit and Dagster tests run on synthetic data and stubs. Without enforcement a test that
quietly opens a connection finds the developer's live `market` database on localhost and
passes, then fails in CI where that database does not exist.

Pointing these suites at a dead address makes a stray query fail immediately and locally,
with a connection error naming the test, rather than silently reading production. Tests
marked `integration` are exempt, since a real database is what they are for.
"""

import os
from collections.abc import Iterator

import pytest
from hypothesis import settings

from quantpulse.config import get_settings
from quantpulse.db import get_engine

# Property-based tests (Hypothesis). In CI, which sets CI=true, every run draws the same examples,
# so a red build means the code changed rather than the dice. Locally each run explores new
# inputs, and any failure it finds is kept in .hypothesis/ and replayed first next time. Neither
# profile has a per-example deadline: a busy laptop or runner would make timing failures flaky.
# HYPOTHESIS_PROFILE=ci reproduces CI's draws locally.
settings.register_profile("ci", derandomize=True, deadline=None, print_blob=True)
settings.register_profile("dev", deadline=None, print_blob=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci" if os.environ.get("CI") else "dev"))

# MLflow 3 sends usage telemetry from a background thread, outside CI. These suites never reach
# the network, and the thread's socket, refused and left open, surfaces as a ResourceWarning that
# pyproject makes an error in whichever test happens to be running.
os.environ["MLFLOW_DISABLE_TELEMETRY"] = "true"

# Port 1 refuses instantly rather than hanging on a connect timeout.
NOWHERE = "postgresql+psycopg://nobody:nobody@127.0.0.1:1/nodb"


@pytest.fixture(autouse=True)
def _no_database_outside_integration(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    if request.node.get_closest_marker("integration"):
        yield  # a bare return here yields nothing and errors every integration test
        return
    monkeypatch.setenv("DATABASE_URL", NOWHERE)
    # Both are lru_cached and read lazily, so clearing on the way in makes the override
    # take effect and clearing on the way out stops it leaking into the integration suite.
    get_settings.cache_clear()
    get_engine.cache_clear()
    yield
    get_settings.cache_clear()
    get_engine.cache_clear()
