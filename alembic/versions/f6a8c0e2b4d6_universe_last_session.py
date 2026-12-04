"""universe.last_session: the last session a delisted ticker traded

OCI.AS left Euronext Amsterdam after 2026-11-26. Taking it out of the universe would mark it
inactive, and the feature loader reads active tickers only, so Amsterdam's models would lose its
whole history: survivorship bias. Leaving it as it was made the catch-up sensor retry every
session since then for a bar that will never come, about three runs a day. A ticker with a last
session stays active, and nothing expects a bar from it after that date. Nullable: NULL is a
listed ticker, which is every row until one is configured.

Revision ID: f6a8c0e2b4d6
Revises: e4a6c8e0b2d4
Create Date: 2026-12-04 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f6a8c0e2b4d6"
down_revision: str | None = "e4a6c8e0b2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("universe", sa.Column("last_session", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("universe", "last_session")
