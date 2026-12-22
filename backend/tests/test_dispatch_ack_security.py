"""Focused tests for ACK webhook authentication and attempt identity."""

import sys
import asyncio
import threading
import json
from pathlib import Path
import pytest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app.core.database import Base, get_db
from app.main import app
from app.models.emergency import Emergency
from app.models.emergency import EmergencyStatus
from app.models.dispatch_record import DispatchRecord
from app.models.quarantined_webhook import QuarantinedWebhook
from app.models.station import Station
from app.models.transcript import TranscriptChunk
from app.services.sms_service import create_location_token, verify_location_token
from app.services.sms_service import build_location_sms
from app.services.transcript_service import buffer_chunk, flush_buffer
import app.services.routing_service as routing_service
from app import main as main_module
import app.api.v1.endpoints.dispatch as dispatch_endpoint
import app.services.dispatch_service as dispatch_service


@pytest.fixture(autouse=True)
def isolated_app_dependencies(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    def override_get_db():
        with sessions() as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    monkeypatch.setattr(sys.modules[__name__], "TestingSessionLocal", sessions, raising=False)
    import app.services.sms_service as sms_service
    import app.api.v1.endpoints.transcript as transcript_endpoint
    import app.services.transcript_service as transcript_service
    monkeypatch.setattr(sms_service, "LOCATION_TOKEN_SECRET", "test-location-secret")
    monkeypatch.setattr(transcript_endpoint, "_active_sessions", {})
    monkeypatch.setattr(transcript_endpoint, "_session_counter", 0)
    monkeypatch.setattr(transcript_service, "_chunk_buffer", {})
    api = TestClient(app, headers={"Authorization": "Bearer test-secret"})
    monkeypatch.setattr(sys.modules[__name__], "client", api, raising=False)
    try:
        yield
    finally:
        api.close()
        engine.dispose()


def test_ack_webhook_fails_closed_when_secret_is_missing(monkeypatch):
    monkeypatch.setattr(dispatch_endpoint, "BOLNA_WEBHOOK_SECRET", "")

    response = client.post("/api/dispatch/ack", json={"ack_status": "acknowledged"})

    assert response.status_code == 503


def test_database_rejects_orphan_dispatches_and_invalid_emergency_values():
    integrity_engine = create_engine("sqlite://")

    @event.listens_for(integrity_engine, "connect")
    def enable_sqlite_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(bind=integrity_engine)
    IntegritySession = sessionmaker(bind=integrity_engine)
    db = IntegritySession()
    try:
        db.add(DispatchRecord(emergency_id=404, station_id=505, status="pending_call"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

        db.add(Emergency(
            caller_name="Invalid", emergency_type="Medical", location="Test",
            status=EmergencyStatus.pending, latitude=123.0,
        ))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    finally:
        db.close()
        integrity_engine.dispose()


def test_ack_webhook_rejects_invalid_secret(monkeypatch):
    monkeypatch.setattr(dispatch_endpoint, "BOLNA_WEBHOOK_SECRET", "test-secret")

    response = client.post(
        "/api/dispatch/ack",
        headers={"Authorization": "Bearer wrong-secret"},
        json={"ack_status": "acknowledged"},
    )

    assert response.status_code == 401


def test_ack_webhook_does_not_bind_by_emergency_id_alone(monkeypatch):
    monkeypatch.setattr(dispatch_endpoint, "BOLNA_WEBHOOK_SECRET", "test-secret")

    response = client.post(
        "/api/dispatch/ack",
        headers={"Authorization": "Bearer test-secret"},
        json={"emergency_id": "987654", "ack_status": "acknowledged"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "unmatched"
    db = TestingSessionLocal()
    try:
        row = db.query(QuarantinedWebhook).one()
        assert row.event_type == "station_ack"
        assert row.emergency_id == "987654"
        assert row.ack_status == "acknowledged"
    finally:
        db.close()


def test_location_capability_is_scoped_expiring_and_single_use(monkeypatch):
    assert verify_location_token(101, create_location_token(101))
    assert not verify_location_token(102, create_location_token(101))
    assert not verify_location_token(101, create_location_token(101, issued_at=1), now=1000)
    _, sms = build_location_sms("+919876543210", 101, "https://dispatch.example")
    assert "#token=" in sms
    assert "?token=" not in sms

    db = TestingSessionLocal()
    emergency = Emergency(
        caller_name="Test Caller",
        emergency_type="Medical",
        location="Test location",
        status=EmergencyStatus.pending,
        pipeline_status="awaiting_location",
        location_captured=False,
    )
    db.add(emergency)
    db.commit()
    db.refresh(emergency)
    emergency_id = emergency.id
    db.close()

    async def fake_pipeline(db, record):
        return {"status": "awaiting_call_complete"}

    monkeypatch.setattr(dispatch_service, "auto_run_full_pipeline", fake_pipeline)
    token = create_location_token(emergency_id)
    payload = {"latitude": 15.3647, "longitude": 75.1239}
    page = client.get(f"/api/location/{emergency_id}#token={token}")
    assert page.status_code == 200, page.text
    assert "X-Location-Token" in page.text
    rejected = client.post(f"/api/location/{emergency_id}", json=payload)
    assert rejected.status_code == 401
    first = client.post(
        f"/api/location/{emergency_id}",
        headers={"X-Location-Token": token},
        json=payload,
    )
    replay = client.post(
        f"/api/location/{emergency_id}",
        headers={"X-Location-Token": token},
        json={"latitude": 16.0, "longitude": 76.0},
    )

    assert first.status_code == 200, first.text
    assert replay.status_code == 409, replay.text
    db = TestingSessionLocal()
    try:
        stored = db.query(Emergency).filter(Emergency.id == emergency_id).one()
        assert stored.latitude == 15.3647
        assert stored.longitude == 75.1239
    finally:
        db.close()


def test_dispatch_claim_prevents_second_pending_attempt(monkeypatch):
    from app.services.message_service import MessageService
    class FakeCalls(MessageService):
        calls = 0
        async def send_dispatch(self, phone, incident):
            self.calls += 1
            return "test-execution"
        async def get_ack_status(self, call_id):
            return None
    fake = FakeCalls()
    monkeypatch.setattr(dispatch_service, "_default_message_service", fake)
    db = TestingSessionLocal()
    emergency = Emergency(
        caller_name="Dispatch Test",
        emergency_type="Medical",
        location="Test location",
        status=EmergencyStatus.pending,
        pipeline_status="ranked",
        inbound_call_active=False,
    )
    station = Station(
        name="Test Station",
        type="medical",
        latitude=15.0,
        longitude=75.0,
        address="Test address",
        phone="+919000000001",
    )
    db.add_all([emergency, station])
    db.commit()
    db.refresh(emergency)
    db.refresh(station)
    emergency_id = emergency.id
    station_id = station.id
    db.close()

    first = client.post(
        f"/api/emergencies/{emergency_id}/dispatch",
        json={"emergency_id": emergency_id, "station_id": station_id},
    )
    second = client.post(
        f"/api/emergencies/{emergency_id}/dispatch",
        json={"emergency_id": emergency_id, "station_id": station_id},
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "already_pending"
    db = TestingSessionLocal()
    try:
        attempts = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == emergency_id).all()
        assert len(attempts) == 1
        assert fake.calls == 1
    finally:
        db.close()


def test_ack_updates_emergency_and_attempt_together():
    db = TestingSessionLocal()
    emergency = Emergency(
        caller_name="ACK Test",
        emergency_type="Medical",
        location="Test location",
        status=EmergencyStatus.pending,
        pipeline_status="pending_ack",
        inbound_call_active=False,
    )
    station = Station(
        name="ACK Test Station",
        type="medical",
        latitude=15.0,
        longitude=75.0,
        address="Test address",
    )
    db.add_all([emergency, station])
    db.flush()
    attempt = DispatchRecord(
        emergency_id=emergency.id,
        station_id=station.id,
        status="pending_call",
        call_id="atomic-ack-execution",
    )
    db.add(attempt)
    db.commit()
    dispatch_id = attempt.id
    emergency_id = emergency.id
    db.close()

    response = client.post(
        "/api/dispatch/ack",
        headers={"Authorization": "Bearer test-secret"},
        json={"dispatch_record_id": dispatch_id, "ack_status": "acknowledged", "call_id": "atomic-ack-execution"},
    )

    assert response.status_code == 200, response.text
    db = TestingSessionLocal()
    try:
        stored_emergency = db.query(Emergency).filter(Emergency.id == emergency_id).one()
        stored_attempt = db.query(DispatchRecord).filter(DispatchRecord.id == dispatch_id).one()
        assert stored_emergency.status == EmergencyStatus.dispatched
        assert stored_emergency.pipeline_status == "dispatched"
        assert stored_attempt.status.value == "acknowledged"
    finally:
        db.close()

    en_route = client.patch(f"/api/emergencies/{emergency_id}/status", json={"status": "en_route"})
    resolved = client.patch(f"/api/emergencies/{emergency_id}/status", json={"status": "resolved"})
    invalid_reopen = client.patch(f"/api/emergencies/{emergency_id}/status", json={"status": "pending"})
    assert en_route.status_code == 200, en_route.text
    assert resolved.status_code == 200, resolved.text
    assert invalid_reopen.status_code == 409, invalid_reopen.text


def test_cors_allows_configured_dashboard_and_rejects_other_origins():
    anonymous_client = TestClient(app)
    allowed = anonymous_client.options(
        "/api/emergencies",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    rejected = anonymous_client.options(
        "/api/emergencies",
        headers={
            "Origin": "https://untrusted.example",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert rejected.status_code == 400
    assert "access-control-allow-origin" not in rejected.headers


def test_operator_api_requires_configured_bearer_token(monkeypatch):
    anonymous_client = TestClient(app)
    assert anonymous_client.get("/api/emergencies").status_code == 401
    assert client.get("/api/emergencies").status_code == 200

    monkeypatch.setattr(main_module, "OPERATOR_API_TOKEN", "")
    assert anonymous_client.get("/api/emergencies").status_code == 503


def test_provider_callback_requires_configured_bearer_secret(monkeypatch):
    anonymous_client = TestClient(app)
    body = {
        "caller_name": "Provider Test",
        "emergency_type": "Medical",
        "location": "Test location",
        "description": "Test incident",
    }
    assert anonymous_client.post("/api/emergency", json=body).status_code == 401

    monkeypatch.setattr(main_module, "BOLNA_WEBHOOK_SECRET", "")
    assert client.post("/api/emergency", json=body).status_code == 503


def test_ack_rejects_non_object_provider_payload():
    response = client.post(
        "/api/dispatch/ack",
        headers={"Authorization": "Bearer test-secret"},
        json=["not", "an", "object"],
    )
    assert response.status_code == 422


def test_transcript_completion_without_exact_identity_is_quarantined():
    response = client.post(
        "/api/transcript/complete",
        json={
            "id": "terminal-event-unknown",
            "status": "completed",
            "user_number": "+919876543210",
            "transcript": "Caller: Please send help",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "quarantined"
    db = TestingSessionLocal()
    try:
        row = db.query(QuarantinedWebhook).filter(
            QuarantinedWebhook.event_type == "transcript_complete",
        ).one()
        assert row.call_id == "terminal-event-unknown"
        assert row.identity_fingerprint is not None
    finally:
        db.close()


def test_transcript_completion_with_conflicting_identities_is_quarantined():
    db = TestingSessionLocal()
    first = Emergency(
        caller_name="First", emergency_type="Fire", location="First location",
        status=EmergencyStatus.pending, bolna_call_id="first-provider-id",
    )
    second = Emergency(
        caller_name="Second", emergency_type="Medical", location="Second location",
        status=EmergencyStatus.pending, inbound_execution_id="second-execution-id",
    )
    db.add_all([first, second])
    db.commit()
    incident_ids = (first.id, second.id)
    db.close()

    response = client.post("/api/transcript/complete", json={
        "id": "first-provider-id",
        "execution_id": "second-execution-id",
        "status": "completed",
        "transcript": "Caller: Conflicting callback identity",
    })

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "quarantined"
    db = TestingSessionLocal()
    try:
        assert db.query(Emergency).filter(
            Emergency.id.in_(incident_ids),
            Emergency.full_transcript.isnot(None),
        ).count() == 0
        assert db.query(QuarantinedWebhook).filter(
            QuarantinedWebhook.event_type == "transcript_complete",
            QuarantinedWebhook.call_id == "first-provider-id",
        ).count() == 1
    finally:
        db.close()


def test_websocket_requires_operator_token():
    anonymous_client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as disconnect:
        with anonymous_client.websocket_connect(
            "/ws",
            subprotocols=["savior", "bearer.wrong-token"],
        ):
            pass
    assert disconnect.value.code == 4401

    with client.websocket_connect(
        "/ws",
        subprotocols=["savior", "bearer.test-secret"],
    ) as websocket:
        websocket.send_json({"type": "ping"})
        assert websocket.receive_json() == {"type": "pong"}


def test_transcript_snapshots_coalesce_to_one_persisted_record():
    db = TestingSessionLocal()
    emergency = Emergency(
        caller_name="Transcript Test",
        emergency_type="Medical",
        location="Test location",
        status=EmergencyStatus.pending,
        location_captured=False,
    )
    db.add(emergency)
    db.commit()
    db.refresh(emergency)
    emergency_id = emergency.id

    buffer_chunk("snapshot-test-call", "Caller: I need help")
    buffer_chunk("snapshot-test-call", "Caller: I need help\nCaller: at the station")
    flushed = flush_buffer("snapshot-test-call", emergency_id, db)

    assert len(flushed) == 1
    assert flushed[0]["chunk_text"].endswith("Caller: at the station")
    assert db.query(TranscriptChunk).filter(TranscriptChunk.emergency_id == emergency_id).count() == 1
    db.close()


def test_route_computation_runs_off_event_loop(monkeypatch):
    event_loop_thread = threading.get_ident()
    monkeypatch.setattr(
        routing_service,
        "_compute_route_sync",
        lambda *args: {"thread_id": threading.get_ident()},
    )

    result = asyncio.run(routing_service.compute_route(15.0, 75.0, 15.1, 75.1))

    assert result is not None
    assert result["thread_id"] != event_loop_thread


def test_inbound_emergency_tool_allows_minimal_report():
    contract = (
        Path(__file__).resolve().parents[2]
        / "bolna-agent"
        / "custom-functions"
        / "post-emergency.json"
    )
    payload = json.loads(contract.read_text(encoding="utf-8"))

    assert set(payload["parameters"]["required"]) == {"emergency_type"}
    assert "location" in payload["parameters"]["properties"]
    assert "description" not in payload["parameters"]["required"]
