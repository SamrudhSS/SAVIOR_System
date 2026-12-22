from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.mysql import MEDIUMTEXT

from app.core.database import Base


class QuarantinedWebhook(Base):
    __tablename__ = "quarantined_webhooks"

    id = Column(Integer, primary_key=True)
    event_type = Column(String(80), nullable=False)
    reason = Column(String(255), nullable=False)
    dispatch_record_id = Column(String(255), nullable=True)
    call_id = Column(String(255), nullable=True)
    emergency_id = Column(String(255), nullable=True)
    ack_status = Column(String(80), nullable=True)
    identity_fingerprint = Column(String(64), nullable=True)
    payload_json = Column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    payload_hash = Column(String(64), nullable=True, index=True)
    review_status = Column(String(30), nullable=False, default="pending")
    review_reason = Column(String(500), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    received_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
