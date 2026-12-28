"""Which stored score counts when several model versions scored the same stock on the same day.

The newest version does: the one with the highest number. `predictions.model_version` is text,
because MLflow issues its versions as text, and as text "9" sorts above "10". So every reader that
chooses between versions chooses here, and this module is the only place in the package that orders
them. Two places can't import it and keep the same rule in their own SQL: the dbt model
`stg_predictions` and `scripts/check-daily-pipeline.sh`.

The order looks at the number only, never at who is or was champion. A version that is not a whole
number stops the reader with an error instead of being given a place
([spec](../../../docs/specs/model-version-order.md)).
"""

import datetime as dt
from collections.abc import Iterable

from sqlalchemy import ColumnElement, Integer, Select, cast, func, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on

from quantpulse.db.models import Prediction, UniverseMember

_NUMBER = cast(Prediction.model_version, Integer)


def newest_version(versions: Iterable[str]) -> str:
    """The highest of some versions already read from the table."""
    return max(versions, key=int)


def in_market(exchange: str) -> ColumnElement[bool]:
    """Keeps one market's scores. `predictions` has no exchange column of its own."""
    members = select(UniverseMember.ticker).where(UniverseMember.exchange == exchange)
    return Prediction.ticker.in_(members)


def newest_scores(*where: ColumnElement[bool]) -> Select[str, dt.date, str, float]:
    """One score per stock and day, from the newest version that scored it: ticker, date,
    model_version and score, by ticker and date."""
    return (
        select(Prediction.ticker, Prediction.date, Prediction.model_version, Prediction.score)
        .ext(distinct_on(Prediction.ticker, Prediction.date))
        .where(*where)
        .order_by(Prediction.ticker, Prediction.date, _NUMBER.desc())
    )


def newest_day(exchange: str) -> Select[dt.date, str]:
    """A market's newest scored day and the newest version that scored any stock on it. No row
    when the market has no scores."""
    latest = select(func.max(Prediction.date)).where(in_market(exchange)).scalar_subquery()
    return (
        select(Prediction.date, Prediction.model_version)
        .where(Prediction.date == latest, in_market(exchange))
        .order_by(_NUMBER.desc())
        .limit(1)
    )


def newest_ranking(exchange: str) -> Select[dt.date, str, str, float]:
    """The stocks that `newest_day`'s version scored that day, strongest first: date,
    model_version, ticker and score. A stock only an older version scored is not among them."""
    day_and_version = tuple_(Prediction.date, Prediction.model_version)
    return (
        select(Prediction.date, Prediction.model_version, Prediction.ticker, Prediction.score)
        .where(day_and_version.in_(newest_day(exchange)), in_market(exchange))
        .order_by(Prediction.score.desc())
    )
