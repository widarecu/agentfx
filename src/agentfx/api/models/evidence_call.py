"""Audit records for evidence reads, independent of the data being read."""

from sqlalchemy import JSON, CheckConstraint, Column, DateTime, Integer, String, func

from ..core.database import Base


class EvidenceCall(Base):
    __tablename__ = "evidence_calls"
    __table_args__ = (
        CheckConstraint(
            "result IN ('ok', 'not_found', 'refused')", name="ck_evidence_call_result"
        ),
    )

    id = Column(Integer, primary_key=True)
    agent = Column(String(32), nullable=False)
    question = Column(JSON, nullable=False)
    run_id = Column(String(120), nullable=True)
    item_count = Column(Integer, nullable=False)
    evidence_ids = Column(JSON, nullable=False)
    result = Column(String(16), nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
