from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class EmergencyStatus(str, Enum):
    pending = "pending"
    dispatched = "dispatched"
    en_route = "en_route"
    resolved = "resolved"


class EmergencyCreate(BaseModel):
    caller_name: str = Field("Unknown", max_length=255, examples=["Alice"])
    caller_phone: Optional[str] = Field(None, max_length=20, examples=["+919876543210"])
    victim_name: Optional[str] = Field(None, max_length=255, examples=["Bob"])
    emergency_type: str = Field("Unknown", max_length=100, examples=["Fire"])
    severity: Optional[str] = Field(None, max_length=50, examples=["High"])
    location: str = Field("", max_length=500, examples=["123 Main Street, Mumbai"])
    landmark: Optional[str] = Field(None, max_length=500, examples=["Near City Hospital"])
    victims: Optional[int] = Field(None, ge=0, le=2147483647, examples=[3])
    description: Optional[str] = Field(None, max_length=10000, examples=["Smoke coming from third floor"])
    immediate_danger: Optional[str] = Field(None, max_length=255, examples=["Yes"])
    summary: Optional[str] = Field(None, max_length=10000, examples=["Fire at 123 Main Street. 3 victims."])
    latitude: Optional[float] = Field(None, ge=-90, le=90, allow_inf_nan=False)
    longitude: Optional[float] = Field(None, ge=-180, le=180, allow_inf_nan=False)
    bolna_call_id: Optional[str] = Field(None, min_length=1, max_length=255)
    inbound_execution_id: Optional[str] = Field(None, min_length=1, max_length=255)

    @model_validator(mode="before")
    @classmethod
    def normalize_empty_strings(cls, values: dict) -> dict:
        if not isinstance(values, dict):
            return values
        forbidden = {"status", "created_at", "location_captured", "district_check", "pipeline_status",
                     "geocoded_place_name", "geocoded_osm_type", "geocoded_osm_key", "geocoded_city",
                     "geocoded_state", "dispatch_record_id", "location_source", "inbound_call_active",
                     "call_wait_deadline", "revision", "transcript_completed_at"}
        if forbidden.intersection(values):
            raise ValueError("Incident lifecycle and provenance fields are backend-owned")
        values = dict(values)
        # Transport identities are supplied by the authenticated provider adapter,
        # never synthesized by the model. Legacy field names remain compatible.
        for alias in ("execution_id", "call_sid"):
            if values.get(alias) and not values.get("inbound_execution_id"):
                values["inbound_execution_id"] = values[alias]
        for identity in ("bolna_call_id", "inbound_execution_id"):
            value = values.get(identity)
            if value is not None and (not isinstance(value, str) or not value.strip() or "%" in value or "{" in value):
                raise ValueError("A concrete provider identity is required")
        if (values.get("latitude") is None) != (values.get("longitude") is None):
            raise ValueError("Coordinates must be supplied as a complete pair")
        for field in ("caller_phone", "victim_name", "landmark", "severity", "description", "immediate_danger", "summary"):
            if values.get(field) == "":
                values[field] = None
        return values


class EmergencyUpdate(BaseModel):
    status: EmergencyStatus
    summary: Optional[str] = None
    full_transcript: Optional[str] = None


class EmergencyResponse(BaseModel):
    status: str
    message: str


class EmergencyOut(BaseModel):
    id: int
    revision: int = 0
    location_source: Optional[str] = None
    location_observed_at: Optional[datetime] = None
    transcript_completed_at: Optional[datetime] = None
    caller_name: str
    caller_phone: Optional[str] = None
    victim_name: Optional[str] = None
    emergency_type: str
    severity: Optional[str] = None
    location: str
    landmark: Optional[str] = None
    victims: Optional[int] = None
    description: Optional[str] = None
    immediate_danger: Optional[str] = None
    summary: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    status: EmergencyStatus
    full_transcript: Optional[str] = None
    bolna_call_id: Optional[str] = None
    inbound_execution_id: Optional[str] = None
    location_captured: Optional[bool] = None
    district_check: Optional[str] = None
    pipeline_status: Optional[str] = None
    dispatch_record_id: Optional[int] = None
    geocoded_place_name: Optional[str] = None
    geocoded_osm_type: Optional[str] = None
    geocoded_osm_key: Optional[str] = None
    geocoded_city: Optional[str] = None
    geocoded_state: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class EmergencySummary(BaseModel):
    id: int
    caller_name: str
    caller_phone: Optional[str] = None
    emergency_type: str
    severity: Optional[str] = None
    location: str
    description: Optional[str] = None
    victims: Optional[int] = None
    immediate_danger: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    status: EmergencyStatus
    bolna_call_id: Optional[str] = None
    location_captured: Optional[bool] = None
    district_check: Optional[str] = None
    pipeline_status: Optional[str] = None
    geocoded_place_name: Optional[str] = None
    geocoded_city: Optional[str] = None
    geocoded_state: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class EmergencyStats(BaseModel):
    total_emergencies: int
    active_count: int
    resolved_count: int
    by_severity: dict[str, int]
    by_status: dict[str, int]
    by_type: dict[str, int]
    by_hour: list[dict[str, int | str]]
