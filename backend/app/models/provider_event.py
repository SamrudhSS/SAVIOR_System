from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.mysql import MEDIUMTEXT

from app.core.database import Base


class ProviderEvent(Base):
    __tablename__ = "provider_events"

    id = Column(Integer, primary_key=True)
    event_key = Column(String(64), nullable=False, unique=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False, index=True)
    event_type = Column(String(80), nullable=False)
    payload_hash = Column(String(64), nullable=False)
    payload_json = Column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False)
    received_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
