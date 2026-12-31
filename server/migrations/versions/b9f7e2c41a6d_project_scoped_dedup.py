"""Project-scoped active dedup and historical lookup.

Revision ID: b9f7e2c41a6d
Revises: a7c3e91b2d40
Create Date: 2026-12-31

No ownership reconstruction or row mutation. The replacement unique index is
created before the older one is dropped, so an index conflict fails closed.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b9f7e2c41a6d"
down_revision: str | None = "a7c3e91b2d40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "uq_alerts_active_dedup"
NEW = "uq_alerts_active_project_dedup"
HISTORY = "ix_alerts_project_dedup_history"
ACTIVE = "state NOT IN ('resolved', 'expired')"


def upgrade() -> None:
    op.create_index(
        NEW,
        "alerts",
        ["project_id", "dedup_key"],
        unique=True,
        postgresql_where=sa.text(ACTIVE),
        sqlite_where=sa.text(ACTIVE),
    )
    op.create_index(HISTORY, "alerts", ["project_id", "dedup_key", "last_seen_at"])
    op.drop_index(OLD, table_name="alerts")


def downgrade() -> None:
    # The former global uniqueness cannot coexist with two active projects
    # sharing a key. Refuse rather than dropping, closing or merging any alert.
    # Offline SQL also creates the old unique index before dropping the new one;
    # the database constraint itself is the final race-safe guard.
    if not op.get_context().as_sql:
        conflict = op.get_bind().execute(
            sa.text(
                "SELECT 1 FROM alerts WHERE state NOT IN ('resolved', 'expired') "
                "GROUP BY dedup_key HAVING COUNT(*) > 1 LIMIT 1"
            )
        ).scalar()
        if conflict is not None:
            raise RuntimeError("Cannot restore global active dedup uniqueness; preserve all rows")
    op.create_index(
        OLD,
        "alerts",
        ["dedup_key"],
        unique=True,
        postgresql_where=sa.text(ACTIVE),
        sqlite_where=sa.text(ACTIVE),
    )
    op.drop_index(NEW, table_name="alerts")
    op.drop_index(HISTORY, table_name="alerts")
