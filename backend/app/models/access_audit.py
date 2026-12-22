from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, String

from app.core.database import Base


class AccessAudit(Base):
    __tablename__ = "access_audit"

    id = Column(Integer, primary_key=True)
    actor = Column(String(80), nullable=False)
    action = Column(String(20), nullable=False)
    resource = Column(String(255), nullable=False)
    outcome = Column(Integer, nullable=False)
    occurred_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
