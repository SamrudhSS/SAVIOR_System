from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text

from app.core.database import Base


class WorkflowJob(Base):
    __tablename__ = "workflow_jobs"

    id = Column(Integer, primary_key=True)
    job_key = Column(String(255), nullable=False, unique=True)
    kind = Column(String(80), nullable=False)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False)
    payload_json = Column(Text, nullable=False, default="{}")
    status = Column(String(30), nullable=False, default="queued", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    available_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    lease_until = Column(DateTime, nullable=True)
    last_error = Column(String(255), nullable=True)
    result_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime, nullable=True)


class WorkflowAudit(Base):
    __tablename__ = "workflow_audit"

    id = Column(Integer, primary_key=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False, index=True)
    dispatch_record_id = Column(Integer, nullable=True)
    event_type = Column(String(80), nullable=False)
    actor = Column(String(80), nullable=False, default="backend")
    outcome = Column(String(80), nullable=False)
    created_at = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
