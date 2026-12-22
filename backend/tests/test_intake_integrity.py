"""Inbound ownership and recovery regressions; no real network adapters run."""
import asyncio
import json
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from pydantic import ValidationError
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.emergency import Emergency
from app.models.intake import CallIdentity, LocationObservation
from app.models.quarantined_webhook import QuarantinedWebhook
from app.models.transcript import TranscriptChunk
from app.models.workflow import WorkflowJob
from app.schemas.emergency import EmergencyCreate
from app.services.emergency_service import create_emergency, _merge_emergency_update, _persist_geocoding
from app.services.intake_service import resolve_identity, IdentityConflict
from app.services.transcript_service import extract_emergency_intel, apply_transcript_intel
from app.api.v1.endpoints import transcript as endpoint


class Delivery:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()

    async def broadcast(_message):
        return None

    monkeypatch.setattr(endpoint.manager, "broadcast", broadcast)
    endpoint._active_sessions.clear()
    yield session
    session.close()
    engine.dispose()


@pytest.mark.parametrize("field,value", [("status", "dispatched"), ("created_at", "2026-01-01"),
    ("pipeline_status", "dispatched"), ("location_captured", True), ("inbound_call_active", False)])
def test_provider_schema_rejects_backend_authority(field, value):
    with pytest.raises(ValidationError):
        EmergencyCreate(**{field: value})


def test_provisional_capture_is_durable_and_exactly_owned(db):
    first = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="call-a"), background_geocode=True))
    same = asyncio.run(create_emergency(db, EmergencyCreate(inbound_execution_id="call-a", emergency_type="Medical"), background_geocode=True))
    assert first.id == same.id
    assert db.query(Emergency).count() == 1
    assert db.get(CallIdentity, "call-a").emergency_id == first.id
    assert db.query(WorkflowJob).filter(WorkflowJob.job_key == f"intake:{first.id}").one()
    assert first.inbound_call_active and first.call_wait_deadline


def test_shared_greetings_never_merge_calls(db):
    for identity in ("call-a", "call-b"):
        result = asyncio.run(endpoint.receive_chunk(Delivery({"execution_id": identity,
            "transcript_text": "assistant: Hello", "speaker": "ai"}), db))
        assert result["status"] == "buffered"
    assert len(endpoint._active_sessions) == 2
    assert db.query(Emergency).count() == 2
    endpoint.clean_stale_sessions({"id": "call-a", "transcript": "assistant: Hello"})
    assert [session["call_id"] for session in endpoint._active_sessions.values()] == ["call-b"]


def test_conflicting_ownership_is_not_resolved_by_first_row(db):
    for identity in ("call-a", "call-b"):
        asyncio.run(create_emergency(db, EmergencyCreate(execution_id=identity), background_geocode=True))
    with pytest.raises(IdentityConflict):
        resolve_identity(db, ["call-a", "call-b"])


def test_gps_survives_late_agent_coordinates_and_photon(db):
    row = Emergency(caller_name="Unknown", emergency_type="Medical", location="GPS place",
                    latitude=15.35, longitude=75.13, location_captured=True, location_source="browser_gps")
    db.add(row)
    db.commit()
    asyncio.run(_merge_emergency_update(db, row, EmergencyCreate(location="Agent guess", latitude=15.46, longitude=75.02)))
    assert not _persist_geocoding(db, row.id, {"lat": 15.4, "lng": 75.0})
    db.commit()
    db.refresh(row)
    assert (row.latitude, row.longitude, row.location) == (15.35, 75.13, "GPS place")
    assert db.query(LocationObservation).count() == 0


def test_completion_failure_rolls_back_then_retries_atomically(db, monkeypatch):
    row = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="call-a"), background_geocode=True))
    body = {"id": "call-a", "status": "completed", "transcript": "user: there is fire\nuser: one person injured"}
    schedule = endpoint.schedule_post_call_dispatch

    def fail(*_args, **_kwargs):
        raise RuntimeError("simulated crash before commit")

    monkeypatch.setattr(endpoint, "schedule_post_call_dispatch", fail)
    with pytest.raises(RuntimeError):
        asyncio.run(endpoint.receive_complete(Delivery(body), db))
    db.rollback()
    db.refresh(row)
    assert row.transcript_completed_at is None
    assert row.full_transcript is None
    assert db.query(TranscriptChunk).count() == 0
    monkeypatch.setattr(endpoint, "schedule_post_call_dispatch", schedule)
    result = asyncio.run(endpoint.receive_complete(Delivery(body), db))
    assert result["status"] == "success"
    assert row.transcript_completed_at and not row.inbound_call_active
    assert db.query(TranscriptChunk).count() == 2
    assert "Fire" in row.emergency_type
    result = asyncio.run(endpoint.receive_complete(Delivery(body), db))
    assert result["message"] == "Transcript already stored"
    assert db.query(TranscriptChunk).count() == 2
    assert db.query(WorkflowJob).filter_by(job_key=f"post-call-dispatch:{row.id}").count() == 1


def test_quarantine_retains_replayable_payload_without_guessing(db):
    body = {"id": "unbound", "status": "completed", "transcript": "user: need help"}
    for _ in range(2):
        assert asyncio.run(endpoint.receive_complete(Delivery(body), db))["status"] == "quarantined"
    quarantine = db.query(QuarantinedWebhook).one()
    assert json.loads(quarantine.payload_json) == body
    assert quarantine.review_status == "pending"
    assert db.query(Emergency).count() == 0


def test_late_hazard_enriches_facts_without_changing_confirmed_services(db):
    row = Emergency(caller_name="Unknown", emergency_type="Police", location="", immediate_danger="No")
    assert apply_transcript_intel(row, extract_emergency_intel("user: person injured\nassistant: help arranged\nuser: also there is a nearby fire"))
    assert "fire" in row.immediate_danger
    assert row.emergency_type == "Police"


@pytest.mark.parametrize("service,transcript", [
    ("police", "user: police only, nobody was injured and there is no fire"),
    ("medical", "user: medical only, we do not need police or fire"),
    ("rescue", "user: rescue only, there's smoke but fire has already been called"),
])
def test_terminal_transcript_keeps_explicit_service_selection(service, transcript):
    row = Emergency(emergency_type=service, caller_name="Unknown", location="")
    apply_transcript_intel(row, extract_emergency_intel(transcript))
    assert row.emergency_type == service


def test_outbound_start_schedules_one_gps_sms_before_completion(db, monkeypatch):
    from app.services import provider_identity_service

    async def verified(_body):
        return ["execution-example", "telephony-example"], "+919999999999"

    monkeypatch.setattr(provider_identity_service, "verified_outbound_intake_start", verified)
    body = {"status": "ringing", "id": "execution-example", "user_number": "+918888888888"}
    for _ in range(2):
        assert asyncio.run(endpoint.receive_complete(Delivery(body), db))["status"] == "acknowledged"
    row = db.query(Emergency).one()
    assert row.inbound_call_active
    assert row.caller_phone == "+919999999999"
    assert resolve_identity(db, ["telephony-example"]).id == row.id
    job = db.query(WorkflowJob).filter_by(kind="location_sms").one()
    assert json.loads(job.payload_json)["verified_phone"] == "+919999999999"
    assert abs((job.available_at - job.created_at).total_seconds()) < 1
    asyncio.run(endpoint.receive_complete(Delivery({"status": "completed", "id": "execution-example"}), db))
    assert db.query(WorkflowJob).filter_by(kind="location_sms").count() == 1


def test_negation_and_distress_do_not_invent_facts():
    intel = extract_emergency_intel("user: I am dying, not breathing\nuser: no fire but one person injured")
    assert "caller_name" not in intel
    assert "fire" not in intel.get("immediate_danger", "")
    assert intel["emergency_type"] == "Medical"
    assert intel["severity"] == "Critical"


def test_quarantine_replay_requires_explicit_ownership_and_preserves_evidence(db):
    row = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="bound"), background_geocode=True))
    body = {"id": "unbound", "status": "completed", "transcript": "user: person injured"}
    asyncio.run(endpoint.receive_complete(Delivery(body), db))
    event = db.query(QuarantinedWebhook).one()
    result = asyncio.run(endpoint.replay_quarantined_event(event.id,
        endpoint.QuarantineReplay(emergency_id=row.id, reason="Provider evidence reviewed"), db))
    assert result["status"] == "success"
    assert event.review_status == "replayed"
    assert json.loads(event.payload_json) == body
    assert db.get(CallIdentity, "unbound").emergency_id == row.id
    assert asyncio.run(endpoint.replay_quarantined_event(event.id,
        endpoint.QuarantineReplay(emergency_id=row.id, reason="Provider evidence reviewed"), db))["status"] == "already_replayed"


def test_stale_live_snapshot_cannot_replace_completed_transcript(db):
    row = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="call-a"), background_geocode=True))
    asyncio.run(endpoint.receive_complete(Delivery({"id": "call-a", "status": "completed",
        "transcript": "user: fire and person injured"}), db))
    result = asyncio.run(endpoint.receive_chunk(Delivery({"execution_id": "call-a",
        "transcript_text": "assistant: Hello", "speaker": "ai"}), db))
    assert result["status"] == "ignored"
    db.refresh(row)
    assert row.full_transcript == "user: fire and person injured"


def test_old_text_geocode_cannot_set_coordinates_for_corrected_address(db):
    row = Emergency(caller_name="Unknown", emergency_type="Medical", location="Corrected address")
    db.add(row)
    db.commit()
    assert not _persist_geocoding(db, row.id, {"lat": 15.3, "lng": 75.1}, expected_location="Old address")
    db.commit()
    db.refresh(row)
    assert row.latitude is None


@pytest.mark.parametrize("bad", [[], {}, 3, True, "\U0001f6a8" * 16000, "x\n" * 2002])
def test_malformed_or_oversized_completion_text_does_not_mutate(db, bad):
    row = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="call-a"), background_geocode=True))
    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint.receive_complete(Delivery({"id": "call-a", "status": "completed", "transcript": bad}), db))
    assert error.value.status_code == 422
    db.refresh(row)
    assert row.transcript_completed_at is None
    assert db.query(TranscriptChunk).count() == 0


def test_known_alias_does_not_claim_unrelated_execution(db):
    row = asyncio.run(create_emergency(db, EmergencyCreate(execution_id="execution-a", bolna_call_id="legacy-a"), background_geocode=True))
    result = asyncio.run(endpoint.receive_complete(Delivery({"id": "legacy-a", "execution_id": "unrelated-b",
        "status": "completed", "transcript": "user: new unrelated injury"}), db))
    assert result["status"] == "quarantined"
    assert db.get(CallIdentity, "unrelated-b") is None
    db.refresh(row)
    assert row.full_transcript is None
    with pytest.raises(HTTPException) as error:
        asyncio.run(create_emergency(db, EmergencyCreate(execution_id="unrelated-b", bolna_call_id="legacy-a",
            description="must not merge"), background_geocode=True))
    assert error.value.status_code == 409
    assert row.description is None


def test_delivery_id_is_not_registered_as_call_identity(db):
    asyncio.run(create_emergency(db, EmergencyCreate(execution_id="execution-a"), background_geocode=True))
    result = asyncio.run(endpoint.receive_complete(Delivery({"id": "delivery-event-id", "execution_id": "execution-a",
        "status": "completed", "transcript": "user: help"}), db))
    assert result["status"] == "success"
    assert db.get(CallIdentity, "delivery-event-id") is None


def test_contact_side_uses_provider_call_direction():
    numbers = {"user_number": "+919999999991", "recipient_phone_number": "+918888888881",
               "from_phone_number": "+917777777771"}
    assert endpoint._preferred_caller_phone(numbers | {"call_type": "inbound"}) == "+919999999991"
    assert endpoint._preferred_caller_phone(numbers | {"call_type": "outbound"}) == "+918888888881"
    assert endpoint._preferred_caller_phone({"call_type": "inbound", "telephony_data": {
        "from_number": "+919999999991", "to_number": "+918888888881"}}) == "+919999999991"
    assert endpoint._preferred_caller_phone({"call_type": "inbound", "recipient_phone_number": "+918888888881"}) is None
    assert endpoint._preferred_caller_phone({"user_number": {"not": "a number"}}) is None


def test_resolved_location_is_not_changed(db, monkeypatch):
    from app.api.v1.endpoints import location
    row = Emergency(caller_name="Unknown", emergency_type="Medical", location="", status="resolved")
    db.add(row)
    db.commit()
    monkeypatch.setattr(location, "verify_location_token", lambda *_args: True)
    with pytest.raises(HTTPException) as error:
        asyncio.run(location.receive_location(row.id, location.LocationData(latitude=15.35, longitude=75.13), "token", db))
    assert error.value.status_code == 409
    db.refresh(row)
    assert row.latitude is None


@pytest.mark.parametrize("role", ["viewer", "dispatcher"])
def test_quarantine_replay_requires_admin_role(monkeypatch, role):
    from fastapi.testclient import TestClient
    from app import main
    from app.core import config
    monkeypatch.setattr(config, "OPERATOR_IDENTITIES", json.dumps({"reviewer": {"role": role, "token": "review-token"}}))
    with TestClient(main.app, headers={"Authorization": "Bearer review-token"}) as client:
        response = client.post("/api/transcript/quarantine/1/replay",
            json={"emergency_id": 1, "reason": "Provider evidence reviewed"})
    assert response.status_code == 403
