from datetime import datetime, timezone
import enum

from sqlalchemy import Boolean, CheckConstraint, Column, Integer, String, Text, DateTime, Float, Enum as SAEnum
from sqlalchemy.dialects.mysql import VARCHAR

from app.core.database import Base


class EmergencyStatus(str, enum.Enum):
    pending = "pending"
    dispatched = "dispatched"
    en_route = "en_route"
    resolved = "resolved"


class Emergency(Base):
    __tablename__ = "emergencies"
    __table_args__ = (
        CheckConstraint("latitude IS NULL OR latitude BETWEEN -90 AND 90", name="ck_emergency_latitude"),
        CheckConstraint("longitude IS NULL OR longitude BETWEEN -180 AND 180", name="ck_emergency_longitude"),
        CheckConstraint("victims IS NULL OR victims >= 0", name="ck_emergency_victims_nonnegative"),
    )

    id = Column(Integer, primary_key=True)
    caller_name = Column(String(255), nullable=False)
    caller_phone = Column(String(20), nullable=True, default=None)
    victim_name = Column(String(255), nullable=True)
    emergency_type = Column(String(100), nullable=False)
    severity = Column(String(50), nullable=True)
    location = Column(String(500), nullable=False)
    landmark = Column(String(500), nullable=True)
    victims = Column(Integer, nullable=True)
    description = Column(Text, nullable=True)
    immediate_danger = Column(String(255), nullable=True)
    summary = Column(Text, nullable=True)
    status = Column(SAEnum(EmergencyStatus), default=EmergencyStatus.pending, nullable=False)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    full_transcript = Column(Text, nullable=True)
    bolna_call_id = Column(String(255).with_variant(VARCHAR(255, collation="utf8mb4_bin"), "mysql"), nullable=True, default=None, index=True)
    inbound_execution_id = Column(String(255).with_variant(VARCHAR(255, collation="utf8mb4_bin"), "mysql"), nullable=True, default=None, index=True)
    revision = Column(Integer, nullable=False, default=0)
    location_source = Column(String(30), nullable=True)
    location_observed_at = Column(DateTime, nullable=True)
    transcript_completed_at = Column(DateTime, nullable=True)
    archived_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Phase 6 dispatch engine fields
    location_captured = Column(Boolean, default=False)
    district_check = Column(String(50), nullable=True)
    pipeline_status = Column(String(50), nullable=True, default=None)
    dispatch_record_id = Column(Integer, nullable=True)

    # Inbound-call gating: auto-dispatch waits while the victim is still on the line
    inbound_call_active = Column(Boolean, default=False, nullable=False)
    call_wait_deadline = Column(DateTime, nullable=True, default=None)

    # Geocoding enrichment fields
    geocoded_place_name = Column(String(500), nullable=True)
    geocoded_osm_type = Column(String(10), nullable=True)
    geocoded_osm_key = Column(String(50), nullable=True)
    geocoded_city = Column(String(100), nullable=True)
    geocoded_state = Column(String(100), nullable=True)
