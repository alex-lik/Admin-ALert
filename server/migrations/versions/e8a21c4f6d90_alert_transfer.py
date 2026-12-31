"""Persist explicit alert assignment and immutable transfer receipts.

Revision ID: e8a21c4f6d90
Revises: d4e1f8a2c7b9
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a21c4f6d90"
down_revision: str | None = "d4e1f8a2c7b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing active/closed alerts retain their state and original routing.
    op.add_column("alerts", sa.Column("assigned_admin_id", sa.String(64), nullable=True))
    op.add_column("alerts", sa.Column("assignment_version", sa.Integer(), server_default="0", nullable=False))
    op.add_column("alerts", sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("assignment_last_delivery_status", sa.String(32), nullable=True))
    op.add_column("alert_steps", sa.Column("assignment_version", sa.Integer(), nullable=True))
    op.create_table(
        "alert_transfers",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("alert_id", sa.String(64), nullable=False),
        sa.Column("assignment_version", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("actor_name", sa.String(120), nullable=False),
        sa.Column("previous_admin_id", sa.String(64), nullable=True),
        sa.Column("target_admin_id", sa.String(64), nullable=False),
        sa.Column("target_name", sa.String(120), nullable=False),
        sa.Column("target_shift_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reopened", sa.Boolean(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["alert_id"], ["alerts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_transfers")),
        sa.UniqueConstraint("alert_id", "request_key", name="uq_alert_transfers_request"),
        sa.UniqueConstraint("alert_id", "assignment_version", name="uq_alert_transfers_version"),
        sa.CheckConstraint("assignment_version > 0", name=op.f("ck_alert_transfers_positive_version")),
    )


def downgrade() -> None:
    # Do not silently discard actual accepted assignments, even in a rollback.
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM alert_transfers LIMIT 1")).first() is not None or bind.execute(
        sa.text("SELECT 1 FROM alerts WHERE assignment_version <> 0 OR assigned_admin_id IS NOT NULL LIMIT 1")
    ).first() is not None:
        raise RuntimeError("Cannot downgrade used transfer storage: preserve/export receipts and reconcile explicitly")
    op.drop_table("alert_transfers")
    op.drop_column("alert_steps", "assignment_version")
    op.drop_column("alerts", "assignment_last_delivery_status")
    op.drop_column("alerts", "assigned_at")
    op.drop_column("alerts", "assignment_version")
    op.drop_column("alerts", "assigned_admin_id")
