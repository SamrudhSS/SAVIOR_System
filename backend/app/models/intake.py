"""Canonical inbound ownership and immutable location observations."""
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.dialects.mysql import VARCHAR

from app.core.database import Base


class CallIdentity(Base):
    __tablename__ = "call_identities"

    # One provider alias can belong to exactly one incident. The primary key
    # serializes first delivery races without guessing by phone or recency.
    identity = Column(String(255).with_variant(VARCHAR(255, collation="utf8mb4_bin"), "mysql"), primary_key=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class LocationObservation(Base):
    __tablename__ = "location_observations"

    id = Column(Integer, primary_key=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="RESTRICT"), nullable=False, index=True)
    source = Column(String(30), nullable=False)
    latitude = Column(Float, nullable=False)
    longitude = Column(Float, nullable=False)
    accuracy_meters = Column(Float, nullable=True)
    observed_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
