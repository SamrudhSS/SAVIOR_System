from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class DispatchStatus(str, Enum):
    pending_call = "pending_call"
    acknowledged = "acknowledged"
    rejected = "rejected"
    no_answer = "no_answer"
    dispatch_failed = "dispatch_failed"


class DispatchRequest(BaseModel):
    emergency_id: int
    station_id: int
    idempotency_key: Optional[str] = Field(None, min_length=8, max_length=100)


class DispatchResponse(BaseModel):
    status: str
    dispatch_id: int
    message: str


class AckWebhookBody(BaseModel):
    dispatch_record_id: str | int
    call_id: str = ""
    ack_status: str = ""
    station_name: str | None = None
    notes: str | None = None
    ack_token: str | None = None


class DispatchAttemptOut(BaseModel):
    id: int
    emergency_id: int
    station_id: int
    status: DispatchStatus
    dispatched_at: Optional[datetime] = None
    acknowledged_at: Optional[datetime] = None
    created_at: datetime
    call_status: Optional[str] = None
    submission_state: str = "claimed"
    service_type: Optional[str] = None
    ack_deadline: Optional[datetime] = None

    class Config:
        from_attributes = True


class DispatchRecordOut(DispatchAttemptOut):
    required_services: list[str] = Field(default_factory=list)
    acknowledged_services: list[str] = Field(default_factory=list)
    unmet_services: list[str] = Field(default_factory=list)
    attempts: list[DispatchAttemptOut] = Field(default_factory=list)
