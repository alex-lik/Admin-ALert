"""Durable global call-attempt pacing; no recipient or provider data."""
from sqlalchemy import BigInteger, CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class CallAdmissionState(Base):
    __tablename__ = "call_admission_state"
    __table_args__ = (
        CheckConstraint("scope = 'global-call'", name="global_scope"),
        CheckConstraint("next_allowed_epoch >= 0", name="nonnegative_epoch"),
    )

    scope: Mapped[str] = mapped_column(String(32), primary_key=True)
    next_allowed_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
