"""Real MySQL invariants, exclusively against an explicitly disposable database."""
import asyncio
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from tests.test_migrations import migration_config


@pytest.fixture(scope="module")
def mysql_sessions():
    url = os.environ.get("SAVIOR_TEST_MYSQL_URL")
    if not url:
        if os.environ.get("SAVIOR_REQUIRE_MYSQL_TESTS") == "1":
            pytest.fail("SAVIOR_TEST_MYSQL_URL is required by this verification gate")
        pytest.skip("Explicit disposable MySQL database not configured")
    parsed = make_url(url)
    if parsed.get_backend_name() != "mysql" or not (parsed.database or "").startswith("savior_test"):
        pytest.fail("Refusing to use a non-disposable MySQL database")
    previous = os.environ.get("DATABASE_URL")
    try:
        os.environ["DATABASE_URL"] = url
        command.upgrade(migration_config(), "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
    engine = create_engine(url, pool_pre_ping=True)
    yield sessionmaker(bind=engine)
    engine.dispose()


def seed(factory):
    from app.models.emergency import Emergency
    from app.models.station import Station
    with factory() as db:
        emergency = Emergency(caller_name="Fixture", emergency_type="Medical", location="Test location")
        station = Station(name="Fixture", type="medical", address="Test", latitude=15.35,
                          longitude=75.12, phone="+919999999999")
        db.add_all([emergency, station])
        db.commit()
        return emergency.id, station.id


def test_mysql_rejects_orphans_and_duplicate_active_claim(mysql_sessions):
    from app.models.dispatch_record import DispatchRecord
    eid, sid = seed(mysql_sessions)
    with mysql_sessions() as db:
        db.add(DispatchRecord(emergency_id=2147483647, station_id=sid))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(DispatchRecord(emergency_id=eid, station_id=sid, active_claim=str(eid)))
        db.commit()
        db.add(DispatchRecord(emergency_id=eid, station_id=sid, active_claim=str(eid)))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_mysql_two_dispatch_commands_place_one_call(mysql_sessions):
    from app.services.dispatch_service import execute_dispatch
    from app.services.message_service import MessageService
    eid, sid = seed(mysql_sessions)
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    placed = []

    class FakeProvider(MessageService):
        async def send_dispatch(self, phone, incident):
            with lock:
                placed.append(incident["dispatch_record_id"])
            return "fixture-" + str(incident["dispatch_record_id"])

        async def get_ack_status(self, call_id):
            return None

    def submit():
        barrier.wait(timeout=10)
        with mysql_sessions() as db:
            return asyncio.run(execute_dispatch(db, eid, sid, FakeProvider(), idempotency_key="same-command"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: submit(), range(2)))
    assert len(placed) == 1
    assert results[0]["dispatch_id"] == results[1]["dispatch_id"]


def test_mysql_identity_claim_has_one_owner(mysql_sessions):
    from app.models.intake import CallIdentity
    eid, _ = seed(mysql_sessions)
    other, _ = seed(mysql_sessions)
    alias = "fixture-" + uuid.uuid4().hex
    with mysql_sessions() as db:
        db.add(CallIdentity(identity=alias, emergency_id=eid))
        db.commit()
        db.add(CallIdentity(identity=alias, emergency_id=other))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_mysql_provider_identity_is_case_sensitive(mysql_sessions):
    from app.models.intake import CallIdentity
    from app.services.intake_service import resolve_identity
    first, _ = seed(mysql_sessions)
    second, _ = seed(mysql_sessions)
    suffix = uuid.uuid4().hex
    with mysql_sessions() as db:
        db.add_all([CallIdentity(identity="UPPER-" + suffix, emergency_id=first),
                    CallIdentity(identity="upper-" + suffix, emergency_id=second)])
        db.commit()
        assert resolve_identity(db, ["UPPER-" + suffix]).id == first
        assert resolve_identity(db, ["upper-" + suffix]).id == second


def test_mysql_topology_claim_rejects_second_process(mysql_sessions):
    from app.core.topology import acquire_single_process, release_single_process
    engine = mysql_sessions.kw["bind"]
    first = acquire_single_process(engine)
    try:
        with pytest.raises(RuntimeError, match="already owns"):
            acquire_single_process(engine)
    finally:
        release_single_process(first)


def test_mysql_simultaneous_terminal_deliveries_commit_once(mysql_sessions, monkeypatch):
    from app.models.emergency import Emergency
    from app.models.transcript import TranscriptChunk
    from app.models.workflow import WorkflowJob, WorkflowAudit
    from app.api.v1.endpoints import transcript
    eid, _ = seed(mysql_sessions)
    identity = "terminal-" + uuid.uuid4().hex
    with mysql_sessions() as db:
        emergency = db.get(Emergency, eid)
        emergency.bolna_call_id = identity
        emergency.inbound_execution_id = identity
        emergency.inbound_call_active = True
        db.commit()

    async def no_broadcast(_):
        pass

    monkeypatch.setattr(transcript.manager, "broadcast", no_broadcast)
    barrier = threading.Barrier(2)

    class Delivery:
        async def json(self):
            return {
                "id": identity,
                "status": "completed",
                "recipient_phone_number": "+919999999998",
                "transcript": "user: medical help\nassistant: Recorded",
            }

    def deliver():
        barrier.wait(timeout=10)
        with mysql_sessions() as db:
            return asyncio.run(transcript.receive_complete(Delivery(), db))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: deliver(), range(2)))
    assert sorted(result["status"] for result in results) == ["acknowledged", "success"]
    with mysql_sessions() as db:
        assert db.query(TranscriptChunk).filter_by(emergency_id=eid).count() == 2
        dispatch = db.query(WorkflowJob).filter_by(
            emergency_id=eid, job_key=f"post-call-dispatch:{eid}", kind="pipeline"
        ).one()
        sms = db.query(WorkflowJob).filter_by(emergency_id=eid, kind="location_sms").one()
        assert sms.job_key == f"location_sms:{eid}"
        assert abs(dispatch.available_at - sms.available_at - timedelta(seconds=30)) <= timedelta(seconds=1)
        assert db.query(WorkflowAudit).filter_by(emergency_id=eid, event_type="transcript_complete").count() == 1
        assert db.get(Emergency, eid).inbound_call_active is False


def test_mysql_gps_wins_against_delayed_geocode(mysql_sessions):
    from app.models.emergency import Emergency
    from app.services.emergency_service import _persist_geocoding
    from sqlalchemy import update
    eid, _ = seed(mysql_sessions)
    with mysql_sessions() as db:
        db.execute(update(Emergency).where(Emergency.id == eid).values(
            latitude=15.4, longitude=75.2, location_captured=True, location_source="browser_gps"))
        db.commit()
    with mysql_sessions() as db:
        assert not _persist_geocoding(db, eid, {"lat": 15.1, "lng": 75.1})
        db.commit()
        assert db.get(Emergency, eid).latitude == 15.4


def test_mysql_clean_legacy_upgrade_preserves_rows_and_installs_constraints(mysql_sessions, monkeypatch):
    from sqlalchemy import inspect
    source = mysql_sessions.kw["bind"].url
    database = "savior_test_legacy_" + uuid.uuid4().hex
    admin = create_engine(source.set(database=None), isolation_level="AUTOCOMMIT")
    legacy = create_engine(source.set(database=database))
    try:
        with admin.connect() as connection:
            connection.execute(text(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4"))
        with legacy.begin() as connection:
            connection.execute(text("CREATE TABLE emergencies (id INTEGER PRIMARY KEY,caller_name VARCHAR(255) NOT NULL, emergency_type VARCHAR(100) NOT NULL,location VARCHAR(500) NOT NULL,status VARCHAR(30) NOT NULL,latitude FLOAT,longitude FLOAT,victims INTEGER,bolna_call_id VARCHAR(255),inbound_execution_id VARCHAR(255),dispatch_record_id INTEGER)"))
            connection.execute(text("CREATE TABLE stations (id INTEGER PRIMARY KEY,name VARCHAR(255) NOT NULL,type VARCHAR(50) NOT NULL,latitude FLOAT NOT NULL,longitude FLOAT NOT NULL,address TEXT NOT NULL,phone VARCHAR(50))"))
            connection.execute(text("CREATE TABLE dispatch_records (id INTEGER PRIMARY KEY,emergency_id INTEGER NOT NULL,station_id INTEGER NOT NULL,status VARCHAR(30) NOT NULL)"))
            connection.execute(text("INSERT INTO emergencies(id,caller_name,emergency_type,location,status,bolna_call_id,inbound_execution_id,dispatch_record_id) VALUES (1,'Fixture','Medical','Test','pending','legacy-alias','legacy-execution',1)"))
            connection.execute(text("INSERT INTO stations VALUES (1,'Fixture','medical',15.35,75.13,'Test','+919999999999')"))
            connection.execute(text("INSERT INTO dispatch_records VALUES (1,1,1,'pending_call')"))
        monkeypatch.setenv("DATABASE_URL", source.set(database=database).render_as_string(hide_password=False))
        command.upgrade(migration_config(), "head")
        with legacy.connect() as connection:
            attempt = connection.execute(text("SELECT active_claim,submission_state FROM dispatch_records WHERE id=1")).one()
            assert tuple(attempt) == ("1", "uncertain")
            assert connection.execute(text("SELECT COUNT(*) FROM call_identities WHERE emergency_id=1")).scalar() == 2
        assert len(inspect(legacy).get_foreign_keys("dispatch_records")) == 2
    finally:
        legacy.dispose()
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS `{database}`"))
        admin.dispose()


def test_mysql_retains_bounded_unicode_provider_evidence(mysql_sessions):
    from app.models.quarantined_webhook import QuarantinedWebhook
    from app.models.provider_event import ProviderEvent
    from app.services.provider_event_service import preserve_event
    eid, _ = seed(mysql_sessions)
    text_evidence = "ಕ" * 30000
    with mysql_sessions() as db:
        db.add(QuarantinedWebhook(event_type="fixture", reason="unicode evidence", payload_json=text_evidence))
        preserve_event(db, eid, "unicode_fixture", {"evidence": text_evidence})
        db.commit()
        assert db.query(ProviderEvent).filter_by(emergency_id=eid).one().payload_json.count("ಕ") == 30000
