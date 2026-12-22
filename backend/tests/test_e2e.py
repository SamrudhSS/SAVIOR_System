"""Independent API scenarios using real intake commands and isolated databases."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    def get_test_db():
        with sessions() as db:
            yield db
    monkeypatch.setitem(app.dependency_overrides, get_db, get_test_db)
    import app.api.v1.endpoints.transcript as transcript_endpoint
    import app.services.transcript_service as transcript_service
    monkeypatch.setattr(transcript_endpoint, "_active_sessions", {})
    monkeypatch.setattr(transcript_endpoint, "_session_counter", 0)
    monkeypatch.setattr(transcript_service, "_chunk_buffer", {})
    api = TestClient(app, headers={"Authorization": "Bearer test-secret"})
    try:
        yield api
    finally:
        api.close()
        engine.dispose()


@pytest.fixture
def reported_incident(client):
    response = client.post("/api/emergency", json=EMERGENCY_PAYLOAD)
    assert response.status_code == 200, response.text
    rows = client.get("/api/emergencies").json()
    assert len(rows) == 1
    return rows[0]


@pytest.fixture
def completed_incident(client, reported_incident):
    response = client.post("/api/transcript/complete", json=COMPLETE_PAYLOAD)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"
    return reported_incident


TEST_CALLER = "+919876543210"

EMERGENCY_PAYLOAD = {
    "caller_name": "Alice",
    "caller_phone": TEST_CALLER,
    "victim_name": "Bob",
    "emergency_type": "Fire",
    "severity": "High",
    "location": "123 Main Street, Mumbai",
    "landmark": "Near City Hospital",
    "victims": 2,
    "description": "Smoke coming from third floor kitchen",
    "inbound_execution_id": "bolna-test-call-001",
    "immediate_danger": "Fire spreading, smoke inhalation risk",
}

BOLNA_CHUNK_PAYLOAD = {
    "transcript_text": "Caller says there is a fire in the kitchen.",
    "speaker": "caller",
    "is_final": False,
    "call_id": "bolna-test-call-001",
}

COMPLETE_PAYLOAD = {
    "id": "bolna-test-call-001",
    "status": "completed",
    "user_number": TEST_CALLER,
    "transcript": "Caller: There is a fire in the kitchen.\nAgent: What is your location?\nCaller: 123 Main Street, Mumbai.",
    "extracted_data": {
        "General": {
            "Call Summary": {
                "subjective": "Fire at 123 Main Street, Mumbai with 2 victims."
            }
        }
    },
}


def test_1_create_emergency(client):
    from app.api.v1.endpoints.emergency import create_emergency as endpoint_command
    from app.services.emergency_service import create_emergency as real_command
    assert endpoint_command is real_command
    resp = client.post("/api/emergency", json=EMERGENCY_PAYLOAD)
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "success"
    assert "Emergency recorded" in data["message"]


def test_2_list_emergencies(client, reported_incident):
    resp = client.get("/api/emergencies")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1
    assert data[0]["caller_name"] == "Alice"
    assert data[0]["emergency_type"] == "Fire"
    assert data[0]["caller_phone"] == TEST_CALLER
    assert data[0]["id"] > 0


def test_3_transcript_chunk_without_emergency_id(client):
    resp = client.post("/api/transcript_chunk", json={
        "transcript_text": "Buffered chunk before emergency exists",
        "call_id": "bolna-test-call-001",
        "is_final": False,
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "buffered"


def test_4_transcript_chunk_with_emergency_id(client, reported_incident):
    emergencies = client.get("/api/emergencies").json()
    eid = emergencies[0]["id"]
    payload = {**BOLNA_CHUNK_PAYLOAD, "emergency_id": eid}
    resp = client.post("/api/transcript_chunk", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("chunk_text") == BOLNA_CHUNK_PAYLOAD["transcript_text"]
    assert data.get("emergency_id") == eid
    assert eid > 0


def test_5_get_transcript_chunks(client, reported_incident):
    created = client.post("/api/transcript_chunk", json={**BOLNA_CHUNK_PAYLOAD, "emergency_id": reported_incident["id"]})
    assert created.status_code == 200, created.text
    emergencies = client.get("/api/emergencies").json()
    eid = emergencies[0]["id"]
    resp = client.get(f"/api/transcript/{eid}/chunks")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1
    assert data[0]["emergency_id"] == eid


def test_6_transcript_complete_webhook(client, reported_incident):
    resp = client.post("/api/transcript/complete", json=COMPLETE_PAYLOAD)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["emergency_id"] is not None
    assert data["emergency_id"] > 0


def test_7_verify_transcript_saved(client, completed_incident):
    emergencies = client.get("/api/emergencies").json()
    eid = emergencies[0]["id"]
    resp = client.get(f"/api/emergencies/{eid}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["full_transcript"] is not None
    assert data["full_transcript"] == COMPLETE_PAYLOAD["transcript"]
    assert data["summary"] is not None
    assert "2 victims" in data["summary"]
    assert data["description"] == EMERGENCY_PAYLOAD["description"]


def test_8_recent_emergencies(client, reported_incident):
    resp = client.get("/api/emergencies/recent?limit=5&offset=0")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1


def test_9_emergency_stats(client, reported_incident):
    resp = client.get("/api/emergencies/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_emergencies"] >= 1
    assert "Fire" in data["by_type"]
    assert data["by_type"]["Fire"] >= 1


def test_10_filter_by_type(client, reported_incident):
    resp = client.get("/api/emergencies/type/Fire")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1
    assert data[0]["emergency_type"] == "Fire"


def test_11_filter_by_severity(client, reported_incident):
    resp = client.get("/api/emergencies/severity/High")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1
    assert data[0]["severity"] == "High"


def test_12_filter_by_caller(client, reported_incident):
    resp = client.get(f"/api/emergencies/caller/{TEST_CALLER}")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1
    assert data[0]["caller_phone"] == TEST_CALLER


def test_13_update_status(client, reported_incident):
    emergencies = client.get("/api/emergencies").json()
    eid = emergencies[0]["id"]
    resp = client.patch(f"/api/emergencies/{eid}/status", json={"status": "dispatched"})
    assert resp.status_code == 409


def test_14_cleanup(client, reported_incident):
    emergencies = client.get("/api/emergencies").json()
    for e in emergencies:
        client.delete(f"/api/emergencies/{e['id']}")
    resp = client.get("/api/emergencies")
    assert resp.status_code == 200
    assert len(resp.json()) == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
