"""Assembled HTTP path with real domain services and scripted provider boundary."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
from app.models.emergency import Emergency
from app.models.dispatch_record import DispatchRecord
from app.models.station import Station
from app.models.workflow import WorkflowJob
from app.services.message_service import MessageService


@pytest.mark.parametrize("submit_gps", [True, False])
def test_real_intake_gps_call_end_dispatch_ack_and_reload(monkeypatch, submit_gps):
    from app.api.v1.endpoints import emergency as endpoint
    from app.services import emergency_service, dispatch_service, station_service
    from app.services.sms_service import create_location_token
    from app.core import database
    # Some legacy characterization tests patch module bindings globally; this
    # test explicitly restores the actual application entry point it exercises.
    monkeypatch.setattr(endpoint, "create_emergency", emergency_service.create_emergency)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    previous = app.dependency_overrides.get(get_db)

    def sessions():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = sessions
    monkeypatch.setattr(database, "SessionLocal", factory)
    placed = []

    class Provider(MessageService):
        async def send_dispatch(self, phone, incident):
            placed.append(incident)
            return "scripted-execution"

        async def get_ack_status(self, call_id):
            return None

    async def route(*args):
        return {"distance_meters": 1000, "duration_seconds": 90, "encoded_polyline": "", "route_source": "haversine", "estimated": True}

    async def reverse_geocode(latitude, longitude):
        assert (latitude, longitude) == (15.36, 75.14)
        return "Verified GPS test address"

    monkeypatch.setattr(dispatch_service, "reverse_geocode_location", reverse_geocode)
    monkeypatch.setattr(dispatch_service, "_default_message_service", Provider())
    monkeypatch.setattr(station_service, "compute_route", route)
    with factory() as db:
        db.add(Station(name="Scripted medical", type="medical", address="Test", phone="+919999999999", latitude=15.35, longitude=75.13))
        db.commit()
    client = TestClient(app, headers={"Authorization": "Bearer test-secret"})
    identity = "scripted-inbound-execution"
    try:
        response = client.post("/api/emergency", json={"inbound_execution_id": identity, "emergency_type": "Medical", "description": "Injury", "location": "Spoken test address"})
        assert response.status_code == 200, response.text
        with factory() as db:
            emergency = db.query(Emergency).filter_by(inbound_execution_id=identity).one()
            eid = emergency.id
            assert emergency.inbound_call_active
            assert db.query(WorkflowJob).filter_by(emergency_id=eid, kind="geocode_pipeline").count() == 1
            emergency.latitude, emergency.longitude = 15.35, 75.13
            emergency.location_source = "text_geocode"
            db.commit()
        response = client.post("/api/transcript/complete", json={"id": identity, "status": "completed", "transcript": "user: one person injured", "recipient_phone_number": "+919999999998"})
        assert response.status_code == 200, response.text
        if submit_gps:
            response = client.post(f"/api/location/{eid}", json={"latitude": 15.36, "longitude": 75.14}, headers={"X-Location-Token": create_location_token(eid)})
            assert response.status_code == 200, response.text
        assert placed == []
        with factory() as db:
            assert db.get(Emergency, eid).inbound_call_active is False
            result = asyncio.run(dispatch_service.dispatch_after_call_end(db, db.get(Emergency, eid)))
            assert result["status"] == "awaiting_gps_confirmation"
            assert placed == []
            sms = db.query(WorkflowJob).filter_by(job_key=f"location_sms:{eid}").one()
            gate = db.query(WorkflowJob).filter_by(job_key=f"post-call-dispatch:{eid}").one()
            assert (gate.available_at - sms.available_at).total_seconds() == pytest.approx(30, abs=1)
            gate.created_at = datetime.now(timezone.utc) - timedelta(seconds=31)
            db.commit()
            result = asyncio.run(dispatch_service.dispatch_after_call_end(db, db.get(Emergency, eid)))
            assert result["status"] == "pending_call", result
        assert len(placed) == 1
        assert "Verified GPS test address" in placed[0]["location"] if submit_gps else placed[0]["location"] == "Spoken test address"
        response = client.post("/api/dispatch/ack", json={"dispatch_record_id": placed[0]["dispatch_record_id"], "ack_token": placed[0]["ack_token"], "ack_status": "acknowledged"})
        assert response.status_code == 200, response.text
        snapshot = client.get(f"/api/emergencies/{eid}").json()
        assert snapshot["status"] == "dispatched"
        status = client.get(f"/api/emergencies/{eid}/dispatch/status").json()
        assert status["status"] == "acknowledged" and status["unmet_services"] == []
        assert client.get(f"/api/emergencies/{eid}/history").status_code == 200
        with factory() as db:
            asyncio.run(dispatch_service.auto_run_full_pipeline(db, db.get(Emergency, eid)))
        assert len(placed) == 1
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        engine.dispose()
