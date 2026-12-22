from datetime import datetime, timezone
import enum

from sqlalchemy import Column, ForeignKey, Integer, String, Text, DateTime, Enum as SAEnum, Index
from sqlalchemy.dialects.mysql import VARCHAR, MEDIUMTEXT

from app.core.database import Base


class DispatchStatus(str, enum.Enum):
    pending_call = "pending_call"
    acknowledged = "acknowledged"
    rejected = "rejected"
    no_answer = "no_answer"
    dispatch_failed = "dispatch_failed"


class DispatchRecord(Base):
    __tablename__ = "dispatch_records"
    __table_args__ = (
        Index("ix_dispatch_records_emergency_created", "emergency_id", "created_at"),
        Index("ix_dispatch_records_station_created", "station_id", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False)
    station_id = Column(Integer, ForeignKey("stations.id", ondelete="RESTRICT"), nullable=False)
    status = Column(SAEnum(DispatchStatus), default=DispatchStatus.pending_call, nullable=False)
    dispatched_at = Column(DateTime, nullable=True)
    acknowledged_at = Column(DateTime, nullable=True)
    call_id = Column(String(255).with_variant(VARCHAR(255, collation="utf8mb4_bin"), "mysql"), nullable=True, default=None)
    bolna_execution_id = Column(String(255).with_variant(VARCHAR(255, collation="utf8mb4_bin"), "mysql"), nullable=True, default=None)
    call_status = Column(String(50), nullable=True, default=None)
    submission_state = Column(String(40), nullable=False, default="claimed")
    capability_hash = Column(String(64), nullable=True)
    service_type = Column(String(40), nullable=True)
    payload_json = Column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    command_key = Column(String(160).with_variant(VARCHAR(160, collation="utf8mb4_bin"), "mysql"), nullable=True, unique=True)
    active_claim = Column(String(80), nullable=True, unique=True)
    ack_deadline = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self) -> str:
        return f"<DispatchRecord(id={self.id}, emergency_id={self.emergency_id}, status='{self.status.value}')>"
