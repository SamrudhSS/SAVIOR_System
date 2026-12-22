"""Scoped regression scenarios: no runtime service replacement at import time."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
import app.services.emergency_service as _es
import app.services.routing_service as _rt


@pytest.fixture(autouse=True)
def isolated_api(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    def get_test_db():
        with sessions() as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides, get_db, get_test_db)
    monkeypatch.setattr(sys.modules[__name__], "TestSession", sessions, raising=False)
    import app.api.v1.endpoints.transcript as transcript_endpoint
    import app.services.transcript_service as transcript_service
    monkeypatch.setattr(transcript_endpoint, "_active_sessions", {})
    monkeypatch.setattr(transcript_endpoint, "_session_counter", 0)
    monkeypatch.setattr(transcript_service, "_chunk_buffer", {})
    for name, value in [("_graph_cache", None), ("_graph_cache_projected", None), ("_fallback_warned", False)]:
        monkeypatch.setattr(_rt, name, value)
    api = TestClient(app, headers={"Authorization": "Bearer test-secret"})
    monkeypatch.setattr(sys.modules[__name__], "client", api, raising=False)
    try:
        yield
    finally:
        api.close()
        engine.dispose()


AUTH_HEADERS = {"Authorization": "Bearer test-secret"}

TRANSCRIPT_120 = (
    "assistant: Hello, you've reached SAVIOR AI Emergency Assistance. What emergency are you experiencing?\n"
    "user: experiencing an car, uh, car accident.\n"
    "assistant: Where did the car accident happen? Please provide the location.\n"
    "user: It is in Vidya Nagar, Hubli.\n"
    "assistant: Can you please tell me your name and if anyone is injured?\n"
    "user: Yes, my name is Samruddh.\n"
    "user: I am the only person injured.\n"
    "assistant: Can you describe your injuries?\n"
    "user: My leg, back pain, broken bone.\n"
    "user: Two vehicles have collided.\n"
    "user: There is petrol leakage. Sir, sir, fire is happening.\n"
    "assistant: Is there any landmark near the accident site?\n"
    "user: Yes, sir. Landmark is, uh, B.B. College.\n"
    "assistant: Thank you, Samruddh. To summarize: There is a road accident at Vidya Nagar, Hubli "
    "near B. B. College involving two vehicles. You are injured with leg and back pain and a broken bone. "
    "There is petrol leakage and a fire at the scene.\n"
)


def _create_emergency_row(**overrides):  # type: ignore[no-untyped-def]
    from app.models.emergency import Emergency

    db = TestSession()
    try:
        data = {
            "caller_name": "Unknown",
            "caller_phone": "+919000000004",
            "victim_name": None,
            "emergency_type": "Road Accident",
            "severity": None,
            "location": "Vidya Nagar, Hubli",
            "landmark": None,
            "victims": None,
            "description": None,
            "immediate_danger": None,
            "summary": None,
            "status": "pending",
            "bolna_call_id": "fix-call-001",
            **overrides,
        }
        row = Emergency(**data)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    finally:
        db.close()


def _create_dispatch_record(emergency_id: int, call_id: str = "call-abc"):  # type: ignore[no-untyped-def]
    from app.models.dispatch_record import DispatchRecord
    from app.models.station import Station

    db = TestSession()
    try:
        station = Station(name="Regression medical station", type="medical", address="Test", latitude=15.35, longitude=75.13, phone="+919000000001")
        db.add(station)
        db.flush()
        record = DispatchRecord(
            emergency_id=emergency_id,
            station_id=station.id,
            service_type="medical",
            status="pending_call",
            dispatched_at=datetime.now(timezone.utc),
            call_id=call_id,
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        return record
    finally:
        db.close()


def test_1_merge_update_same_bolna_call_id():
    # First report: early, partial — victims=0 false zero, no severity/landmark
    r1 = client.post("/api/emergency", json={
        "caller_name": "",
        "caller_phone": "+919000000004",
        "emergency_type": "Road Accident",
        "location": "Vidya Nagar, Hubli",
        "victims": 0,
        "bolna_call_id": "fix-call-001",
    })
    assert r1.status_code == 200, r1.text

    # Second report: same call_id with full intel
    r2 = client.post("/api/emergency", json={
        "caller_name": "Samruddh",
        "caller_phone": "+919000000004",
        "emergency_type": "Road Accident",
        "location": "Vidya Nagar, Hubli",
        "victims": 1,
        "severity": "Critical",
        "landmark": "B.B. College",
        "immediate_danger": "Fire, petrol leakage",
        "description": "Two vehicles collided, broken bone",
        "bolna_call_id": "fix-call-001",
    })
    assert r2.status_code == 200, r2.text

    rows = client.get("/api/emergencies").json()
    matches = [e for e in rows if e["bolna_call_id"] == "fix-call-001"]
    assert len(matches) == 1, f"Expected exactly 1 emergency, got {len(matches)}"
    e = matches[0]
    assert e["victims"] == 1, f"victims should be 1, got {e['victims']}"
    assert e["severity"] == "Critical"
    assert e["landmark"] == "B.B. College"
    assert e["caller_name"] == "Samruddh"
    assert e["immediate_danger"] == "Fire, petrol leakage"


def test_2_merge_update_no_empty_clobber():
    _create_emergency_row(caller_name="Harish", victims=2, bolna_call_id="fix-call-002")
    db = TestSession()
    try:
        from app.models.emergency import Emergency
        from app.schemas.emergency import EmergencyCreate
        from app.services.emergency_service import _merge_emergency_update

        e = db.query(Emergency).filter(Emergency.bolna_call_id == "fix-call-002").first()

        # Empty strings normalize to None via the validator → must not clobber
        updated = asyncio.run(_merge_emergency_update(
            db,
            e,
            EmergencyCreate(
                caller_name="",
                victims=0,
                severity="",
                emergency_type="Fire",
                location="Somewhere",
                bolna_call_id="fix-call-002",
            ),
        ))
        assert updated.caller_name == "Harish", "Empty caller_name must not clobber"
        assert updated.victims == 2, "victims=0 must not clobber an existing count"
        assert updated.severity is None, "Empty severity must not clobber"
        assert updated.location == "Somewhere"
    finally:
        db.close()


def test_3_ack_by_emergency_id():
    e = _create_emergency_row(bolna_call_id="fix-call-003", emergency_type="Medical")
    dispatch_record = _create_dispatch_record(e.id, call_id="call-003")

    resp = client.post("/api/dispatch/ack", json={
        "dispatch_record_id": dispatch_record.id,
        "ack_status": "acknowledged",
        "call_id": "call-003",
    }, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "acknowledged"

    db = TestSession()
    try:
        from app.models.dispatch_record import DispatchRecord
        from app.models.emergency import Emergency

        record = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).first()
        assert record.status.value == "acknowledged"
        emergency = db.query(Emergency).filter(Emergency.id == e.id).first()
        assert emergency.status.value == "dispatched"
        assert emergency.pipeline_status == "dispatched"
    finally:
        db.close()


def test_4_ack_uses_exact_dispatch_attempt_id():
    e = _create_emergency_row(bolna_call_id="fix-call-004")
    dispatch_record = _create_dispatch_record(e.id, call_id="stored-call")
    # Record's bolna_execution_id set — webhook carries only call_id (execution uuid)
    db = TestSession()
    try:
        from app.models.dispatch_record import DispatchRecord

        record = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).first()
        record.bolna_execution_id = "4daab927-e667-4e57-8db8-9fc986068853"
        db.commit()
    finally:
        db.close()

    resp = client.post("/api/dispatch/ack", json={
        "dispatch_record_id": dispatch_record.id,
        "ack_status": "acknowledged",
        "call_id": "4daab927-e667-4e57-8db8-9fc986068853",
    }, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "acknowledged"


def test_5_orphan_ack_surfaces_and_does_not_500():
    e = _create_emergency_row(bolna_call_id="fix-call-005")
    resp = client.post("/api/dispatch/ack", json={
        "emergency_id": str(e.id),
        "ack_status": "acknowledged",
    }, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "unmatched"


def test_6_ack_webhook_rejects_bad_secret():
    e = _create_emergency_row(bolna_call_id="fix-call-006")
    _create_dispatch_record(e.id)
    resp = client.post("/api/dispatch/ack", json={
        "emergency_id": str(e.id),
        "ack_status": "acknowledged",
    }, headers={"Authorization": "Bearer wrong-secret"})
    assert resp.status_code == 401


def test_7_transcript_intel_extractor():
    from app.services.transcript_service import extract_emergency_intel

    intel = extract_emergency_intel(TRANSCRIPT_120)
    assert intel.get("victims") == 1
    assert intel.get("caller_name") == "Samruddh"
    assert intel.get("landmark") == "B.B. College"
    assert "fire" in intel.get("immediate_danger", "").lower()
    assert "petrol" in intel.get("immediate_danger", "").lower()
    assert intel.get("severity") == "Critical"
    assert "road accident" in intel.get("summary", "").lower()


def test_8_transcript_complete_backfills_intel():
    e = _create_emergency_row(bolna_call_id="fix-call-008", victims=0, severity=None, landmark=None)
    resp = client.post("/api/transcript/complete", json={
        "id": "fix-call-008",
        "status": "completed",
        "user_number": "+919000000004",
        "transcript": TRANSCRIPT_120,
    })
    assert resp.status_code == 200, resp.text

    row = client.get(f"/api/emergencies/{e.id}").json()
    assert row["victims"] == 1, f"victims backfilled, got {row['victims']}"
    assert row["severity"] == "Critical"
    assert row["landmark"] == "B.B. College"
    assert row["caller_name"] == "Samruddh"
    assert row["summary"] is not None


def test_9_stuck_pipeline_sweep_recovers(monkeypatch):
    from app.core import database as _db_module
    from app.services.dispatch_service import _run_stuck_pipeline_sweep_once

    monkeypatch.setattr(_db_module, "SessionLocal", TestSession)
    e = _create_emergency_row(
        bolna_call_id="fix-call-009",
        pipeline_status="validating",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    asyncio.run(_run_stuck_pipeline_sweep_once())
    with TestSession() as db:
        from app.models.emergency import Emergency
        row = db.query(Emergency).filter(Emergency.id == e.id).first()
        assert row.pipeline_status == "awaiting_location", row.pipeline_status


def test_10_routing_fallback_shape_on_lookup_failure():
    # Simulates the missing-sklearn failure: nearest-node lookup raises,
    # compute_route must still return the Haversine dict shape (empty polyline).
    _rt._fallback_warned = True  # keep test output clean; behavior identical
    _rt._graph_cache_projected = None
    old_load = _rt._load_graph
    _rt._load_graph = lambda: object()  # never touches the 45MB graphml
    try:
        import osmnx as ox
        old_nn = ox.distance.nearest_nodes

        def _boom(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise ImportError(
                "scikit-learn must be installed as an optional dependency "
                "to search an unprojected graph."
            )

        ox.distance.nearest_nodes = _boom
        try:
            got = asyncio.run(_rt.compute_route(15.3600, 75.1200, 15.3700, 75.1300))
        finally:
            ox.distance.nearest_nodes = old_nn
    finally:
        _rt._load_graph = old_load

    assert set(got) == {"distance_meters", "duration_seconds", "encoded_polyline", "route_source", "estimated"}, got
    assert got["estimated"] is True and got["route_source"] == "haversine"
    assert got["encoded_polyline"] == "", got
    assert got["distance_meters"] > 0 and got["duration_seconds"] > 0, got


def test_11_projected_lookup_needs_no_sklearn():
    # Tiny 2-node unprojected graph + BallTree forced to None (as if sklearn
    # were missing). Passes only if lookup runs on the projected copy.
    import networkx as nx
    import osmnx as ox

    _rt._fallback_warned = True
    _rt._graph_cache_projected = None
    G = nx.MultiDiGraph()
    G.graph["crs"] = "epsg:4326"
    G.add_node(1, x=75.1200, y=15.3600)
    G.add_node(2, x=75.1300, y=15.3700)
    G.add_edge(1, 2, length=1500.0, travel_time=180.0)
    G.add_edge(2, 1, length=1500.0, travel_time=180.0)

    old_bt = ox.distance.BallTree
    ox.distance.BallTree = None
    old_load = _rt._load_graph
    _rt._load_graph = lambda: G
    try:
        got = asyncio.run(_rt.compute_route(15.3601, 75.1201, 15.3699, 75.1299))
    finally:
        _rt._load_graph = old_load
        ox.distance.BallTree = old_bt
        _rt._graph_cache_projected = None

    assert got["encoded_polyline"] != "", f"expected road route, got fallback: {got}"
    assert got["distance_meters"] == 1500, got
    assert got["duration_seconds"] == 180, got


def test_12_rejected_ack_parks_without_new_dispatch():
    # No auto-escalation: a rejected ACK marks the record and parks the
    # emergency for manual redispatch — it must NOT create a new record
    # or place another call.
    from app.models.dispatch_record import DispatchRecord
    from app.models.emergency import Emergency

    e = _create_emergency_row(bolna_call_id="fix-call-012")
    dispatch_record = _create_dispatch_record(e.id, call_id="call-012")

    db = TestSession()
    try:
        before = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).count()
    finally:
        db.close()
    assert before == 1

    resp = client.post("/api/dispatch/ack", json={
        "dispatch_record_id": dispatch_record.id,
        "ack_status": "rejected",
        "call_id": "call-012",
    }, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "rejected", resp.text

    db = TestSession()
    try:
        after = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).count()
        assert after == 1, f"escalation must not create records, got {after}"
        record = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).first()
        assert record.status.value == "rejected", record.status
        emergency = db.query(Emergency).filter(Emergency.id == e.id).first()
        assert emergency.pipeline_status == "awaiting_redispatch", emergency.pipeline_status
    finally:
        db.close()


def test_13_clarification_parks_without_new_dispatch():
    # needs_clarification ends the attempt as no_answer and parks —
    # same no-escalation guarantee as an explicit rejection.
    from app.models.dispatch_record import DispatchRecord
    from app.models.emergency import Emergency

    e = _create_emergency_row(bolna_call_id="fix-call-013")
    dispatch_record = _create_dispatch_record(e.id, call_id="call-013")

    resp = client.post("/api/dispatch/ack", json={
        "dispatch_record_id": dispatch_record.id,
        "ack_status": "needs_clarification",
        "call_id": "call-013",
    }, headers=AUTH_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "awaiting_redispatch", resp.text

    db = TestSession()
    try:
        count = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).count()
        assert count == 1, f"escalation must not create records, got {count}"
        record = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == e.id).first()
        assert record.status.value == "no_answer", record.status
        emergency = db.query(Emergency).filter(Emergency.id == e.id).first()
        assert emergency.pipeline_status == "awaiting_redispatch", emergency.pipeline_status
    finally:
        db.close()


def test_14_inbound_execution_identity_deduplicates_terminal_webhooks():
    execution_id = "inbound-execution-014"
    response = client.post("/api/emergency", json={
        "caller_name": "Unknown",
        "caller_phone": "+918035735856",
        "emergency_type": "Road Accident",
        "location": "Unknown",
        "description": "Initial report",
        "bolna_call_id": "agent-call-014",
        "inbound_execution_id": execution_id,
    })
    assert response.status_code == 200, response.text

    transcript = "assistant: Help arranged.\nuser: road accident"
    webhook = {
        "id": "terminal-webhook-id-014",
        "execution_id": execution_id,
        "status": "completed",
        "user_number": "+919000000002",
        "transcript": transcript,
    }
    first = client.post("/api/transcript/complete", json=webhook)
    assert first.status_code == 200, first.text

    second = client.post("/api/transcript/complete", json=webhook)
    assert second.status_code == 200, second.text
    assert second.json()["message"] == "Transcript already stored"

    db = TestSession()
    try:
        from app.models.emergency import Emergency

        rows = db.query(Emergency).filter(
            Emergency.inbound_execution_id == execution_id,
        ).all()
        assert len(rows) == 1
        assert rows[0].full_transcript == transcript
        assert rows[0].caller_phone == "+919000000002"
    finally:
        db.close()


def test_15_location_submission_releases_dispatch_pipeline(monkeypatch):
    from app.models.emergency import Emergency
    from app.services.sms_service import create_location_token

    emergency = _create_emergency_row(
        bolna_call_id="fix-call-015",
        inbound_call_active=False,
        pipeline_status="awaiting_location",
    )
    called = []

    async def _fake_pipeline(db, record):  # type: ignore[no-untyped-def]
        called.append((record.id, record.latitude, record.longitude))
        return {"status": "pending_call"}

    import app.services.dispatch_service as _ds

    monkeypatch.setattr(_ds, "auto_run_full_pipeline", _fake_pipeline)
    response = client.post(
        f"/api/location/{emergency.id}",
        headers={"X-Location-Token": create_location_token(emergency.id)},
        json={"latitude": 15.3647, "longitude": 75.1239},
    )
    assert response.status_code == 200, response.text
    assert called == [(emergency.id, 15.3647, 75.1239)]

    db = TestSession()
    try:
        record = db.query(Emergency).filter(Emergency.id == emergency.id).first()
        assert record.location_captured is True
        assert record.pipeline_status == "awaiting_location"
    finally:
        db.close()


def test_16_dialed_recipient_number_has_priority_over_agent_number():
    payload = {
        "id": "agent-call-016",
        "status": "completed",
        "user_number": "+918035735856",
        "recipient_phone_number": "+919876543210",
        "from_phone_number": "+918035735856",
        "transcript": "assistant: We have the details\nuser: road accident",
    }

    response = client.post("/api/transcript/complete", json=payload)
    assert response.status_code == 200, response.text

    assert response.json()["status"] == "quarantined"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
