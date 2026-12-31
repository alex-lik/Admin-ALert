"""Add global call-attempt admission state (opt-in draft).

Revision ID: d4e1f8a2c7b9
Revises: b9f7e2c41a6d
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e1f8a2c7b9"
down_revision: str | None = "b9f7e2c41a6d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "call_admission_state",
        sa.Column("scope", sa.String(32), nullable=False),
        sa.Column("next_allowed_epoch", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("scope = 'global-call'", name=op.f("ck_call_admission_state_global_scope")),
        sa.CheckConstraint("next_allowed_epoch >= 0", name=op.f("ck_call_admission_state_nonnegative_epoch")),
        sa.PrimaryKeyConstraint("scope", name=op.f("pk_call_admission_state")),
    )


def downgrade() -> None:
    # Only the isolated pacing state; no alert/step/history is mutated.
    # Disable call dispatch and the opt-in gate before an authorized rollback.
    op.drop_table("call_admission_state")
