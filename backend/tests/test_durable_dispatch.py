import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.emergency import Emergency
from app.models.station import Station
from app.models.dispatch_record import DispatchRecord, DispatchStatus
from app.models.quarantined_webhook import QuarantinedWebhook
from app.models.workflow import WorkflowJob, WorkflowAudit
from app.services.dispatch_service import execute_dispatch, _recover_dispatches_once
from app.services.message_service import BolnaMessageService, DispatchCallError, DispatchSubmissionUncertain, MessageService
from app.services.workflow_service import enqueue_job, run_workflow_jobs_once


@pytest.fixture
def sessions():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    yield factory
    engine.dispose()


def make_incident(db, phone="+919000000001", emergency_type="Medical"):
    emergency = Emergency(caller_name="Test", emergency_type=emergency_type, location="Test", inbound_call_active=False)
    station = Station(name="Test Station", type="medical", address="Test", latitude=15.35, longitude=75.13, phone=phone)
    db.add_all([emergency, station])
    db.commit()
    return emergency, station


class FakeCalls(MessageService):
    def __init__(self, uncertain=False):
        self.calls = []
        self.uncertain = uncertain

    async def send_dispatch(self, phone, incident):
        self.calls.append(incident)
        if self.uncertain:
            raise DispatchSubmissionUncertain("response lost")
        return "provider-execution"

    async def get_ack_status(self, call_id):
        return None


def test_empty_phone_never_claims_pending_dispatch(sessions):
    with sessions() as db:
        emergency, station = make_incident(db, phone="")
        fake = FakeCalls()
        result = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))
        assert result["status"] == "ineligible_station"
        assert db.query(DispatchRecord).count() == 0
        assert not fake.calls


def test_claim_and_capability_persist_before_single_provider_submission(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        fake = FakeCalls()
        first = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))
        second = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))
        assert first["status"] == "pending_call"
        assert second["status"] == "already_pending"
        assert len(fake.calls) == 1
        record = db.query(DispatchRecord).one()
        assert record.submission_state == "accepted"
        assert record.capability_hash == hashlib.sha256(fake.calls[0]["ack_token"].encode()).hexdigest()
        assert fake.calls[0]["ack_token"] not in record.payload_json
        assert db.query(WorkflowAudit).count() == 2


def test_uncertain_submission_survives_restart_without_redial(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        fake = FakeCalls(uncertain=True)
        assert asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))["status"] == "submission_uncertain"
        ids = emergency.id, station.id
    asyncio.run(_recover_dispatches_once(sessions, FakeCalls()))
    with sessions() as db:
        fresh = FakeCalls()
        result = asyncio.run(execute_dispatch(db, *ids, fresh))
        assert result["status"] == "submission_uncertain"
        assert not fresh.calls
        assert db.query(DispatchRecord).one().status == DispatchStatus.pending_call


def test_replayed_command_after_terminal_result_does_not_call_again(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        fake = FakeCalls()
        first = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake, idempotency_key="stable-command"))
        record = db.query(DispatchRecord).one()
        record.status = DispatchStatus.no_answer
        record.active_claim = None
        db.commit()
        repeated = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake, idempotency_key="stable-command"))
        assert repeated["dispatch_id"] == first["dispatch_id"]
        assert repeated["status"] == "no_answer"
        assert len(fake.calls) == 1
        deliberate = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake, idempotency_key="new-command"))
        assert deliberate["dispatch_id"] != first["dispatch_id"]
        assert len(fake.calls) == 2


def test_busy_reconciles_to_manual_redispatch_after_grace(sessions, monkeypatch):
    with sessions() as db:
        emergency, station = make_incident(db)
        asyncio.run(execute_dispatch(db, emergency.id, station.id, FakeCalls()))
        record = db.query(DispatchRecord).one()
        record.call_status = "busy"
        record.ack_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    async def get(self, *args, **kwargs):
        return httpx.Response(200, json={"status": "busy"})
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    asyncio.run(_recover_dispatches_once(sessions, BolnaMessageService(api_token="test", agent_id="test")))
    with sessions() as db:
        assert db.query(DispatchRecord).one().status == DispatchStatus.no_answer
        assert db.query(Emergency).one().pipeline_status == "awaiting_redispatch"


def test_work_intent_rolls_back_with_incident_transaction(sessions):
    with sessions() as db:
        emergency, _ = make_incident(db)
        enqueue_job(db, "test-intent", "pipeline", emergency.id)
        db.rollback()
    with sessions() as db:
        assert db.query(WorkflowJob).count() == 0


def test_started_sms_is_never_replayed_after_restart(sessions, monkeypatch):
    from app.services import sms_service
    sent = []
    async def send(*args):
        sent.append(args)
        return True
    monkeypatch.setattr(sms_service, "send_sms", send)
    with sessions() as db:
        emergency, _ = make_incident(db)
        job = enqueue_job(db, "sms", "location_sms", emergency.id)
        job.status = "needs_review"
        job.lease_until = datetime.now(timezone.utc) - timedelta(hours=1)
        db.commit()
    assert asyncio.run(run_workflow_jobs_once(sessions)) == 0
    assert not sent


def test_definite_provider_rejection_is_distinct_from_ambiguous_failure(monkeypatch):
    async def post(self, *args, **kwargs):
        return httpx.Response(401)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(DispatchCallError) as exc:
        asyncio.run(BolnaMessageService(api_token="test", agent_id="test")._place_call({}, {}))
    assert not isinstance(exc.value, DispatchSubmissionUncertain)


def test_worker_retries_safe_work_but_not_sms_acceptance_loss(sessions, monkeypatch):
    from app.services import workflow_service
    with sessions() as db:
        emergency, _ = make_incident(db)
        enqueue_job(db, "safe-work", "pipeline", emergency.id)
        db.commit()
    attempts = []
    async def fail(db, job):
        attempts.append(job.id)
        raise RuntimeError("dependency unavailable")
    monkeypatch.setattr(workflow_service, "_execute_job", fail)
    assert asyncio.run(run_workflow_jobs_once(sessions)) == 0
    with sessions() as db:
        job = db.query(WorkflowJob).one()
        assert job.status == "queued"
        assert job.last_error == "RuntimeError"
        assert job.attempts == 1


def test_first_authenticated_ack_dispatches_incident_and_preserves_service_coverage(sessions, monkeypatch):
    from app.api.v1.endpoints import dispatch as endpoint
    from starlette.requests import Request
    monkeypatch.setattr(endpoint, "BOLNA_WEBHOOK_SECRET", "test-secret")
    def request(body):
        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}
        return Request({"type": "http", "headers": [(b"authorization", b"Bearer test-secret")]}, receive)
    with sessions() as db:
        emergency, station = make_incident(db, emergency_type="Fire, Medical")
        fake = FakeCalls()
        asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))
        record = db.query(DispatchRecord).one()
        body = {"dispatch_record_id": record.id, "ack_status": "acknowledged", "call_id": "wrong"}
        assert asyncio.run(endpoint.dispatch_ack_webhook(request(body), db))["status"] == "unmatched"
        assert record.status == DispatchStatus.pending_call
        body["call_id"] = "provider-execution"
        assert asyncio.run(endpoint.dispatch_ack_webhook(request(body), db))["status"] == "acknowledged"
        db.refresh(emergency)
        assert emergency.status.value == "dispatched"
        assert emergency.pipeline_status == "dispatched"
        status = asyncio.run(endpoint.get_dispatch_status(emergency.id, db))
        assert status.acknowledged_services == [station.type]
        assert status.unmet_services


def test_reconciliation_verifies_provider_attempt_without_inventing_ack(sessions, monkeypatch):
    from app.api.v1.endpoints import dispatch as endpoint
    from app.core import config
    from fastapi import HTTPException
    monkeypatch.setattr(config, "BOLNA_API_TOKEN", "test")
    monkeypatch.setattr(config, "BOLNA_DISPATCH_AGENT_ID", "dispatch-agent")
    with sessions() as db:
        emergency, station = make_incident(db)
        asyncio.run(execute_dispatch(db, emergency.id, station.id, FakeCalls(uncertain=True)))
        attempt = db.query(DispatchRecord).one()
        evidence = {"agent_id": "dispatch-agent", "status": "completed", "context_details": {"recipient_data": {"dispatch_record_id": attempt.id + 1}}}
        async def get(self, *args, **kwargs):
            return httpx.Response(200, json=evidence, request=httpx.Request("GET", "https://api.bolna.ai/test"))
        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(endpoint.reconcile_dispatch(attempt.id, endpoint.ReconcileDispatchBody(execution_id="execution-verified"), db))
        assert exc.value.status_code == 409
        evidence["context_details"]["recipient_data"]["dispatch_record_id"] = attempt.id
        result = asyncio.run(endpoint.reconcile_dispatch(attempt.id, endpoint.ReconcileDispatchBody(execution_id="execution-verified"), db))
        assert result["status"] == "reconciled"
        assert attempt.status == DispatchStatus.pending_call
        assert attempt.bolna_execution_id == "execution-verified"
        assert emergency.status.value == "pending"


def test_sms_receipt_is_durable_and_not_called_twice(sessions, monkeypatch):
    from app.services import sms_service
    calls = []
    async def send(*args):
        calls.append(args)
        return sms_service.SmsResult(True, "SM-test", "queued")
    monkeypatch.setattr(sms_service, "send_sms_result", send)
    monkeypatch.setattr(sms_service, "LOCATION_TOKEN_SECRET", "test")
    with sessions() as db:
        emergency, _ = make_incident(db)
        emergency.caller_phone = "+919000000001"
        enqueue_job(db, "sms-receipt", "location_sms", emergency.id)
        db.commit()
    asyncio.run(run_workflow_jobs_once(sessions))
    asyncio.run(run_workflow_jobs_once(sessions))
    with sessions() as db:
        job = db.query(WorkflowJob).filter_by(job_key="sms-receipt").one()
        assert json.loads(job.result_json) == {"accepted": True, "provider_id": "SM-test", "status": "queued"}
        assert job.status == "completed"
    assert len(calls) == 1


def test_slow_job_does_not_block_another_incident(sessions, monkeypatch):
    from app.services import workflow_service
    with sessions() as db:
        first, _ = make_incident(db)
        second, _ = make_incident(db)
        ids = first.id, second.id
        enqueue_job(db, "slow-job", "pipeline", first.id)
        enqueue_job(db, "fast-job", "pipeline", second.id)
        db.commit()
    async def scenario():
        fast_completed = asyncio.Event()
        async def execute(db, job):
            if job.emergency_id == ids[0]:
                await asyncio.wait_for(fast_completed.wait(), timeout=1)
            else:
                fast_completed.set()
        monkeypatch.setattr(workflow_service, "_execute_job", execute)
        return await run_workflow_jobs_once(sessions)
    assert asyncio.run(scenario()) == 2


def test_delayed_pipeline_job_cannot_auto_escalate_a_rejected_attempt(sessions, monkeypatch):
    from app.services import dispatch_service
    with sessions() as db:
        emergency, station = make_incident(db)
        asyncio.run(execute_dispatch(db, emergency.id, station.id, FakeCalls()))
        record = db.query(DispatchRecord).one()
        record.status = DispatchStatus.rejected
        record.active_claim = None
        db.commit()
        async def forbidden(*args):
            raise AssertionError("Rejection cannot authorize automatic reranking")
        monkeypatch.setattr(dispatch_service, "run_validation_pipeline", forbidden)
        result = asyncio.run(dispatch_service.auto_run_full_pipeline(db, emergency))
        assert result["status"] == "awaiting_redispatch"
        assert db.query(DispatchRecord).count() == 1


def test_ack_before_lost_post_response_cannot_be_downgraded(sessions, monkeypatch):
    from app.api.v1.endpoints import dispatch as endpoint
    from starlette.requests import Request
    monkeypatch.setattr(endpoint, "BOLNA_WEBHOOK_SECRET", "test-secret")
    class EarlyAck(FakeCalls):
        async def send_dispatch(self, phone, incident):
            async def receive():
                return {"type": "http.request", "body": json.dumps({"dispatch_record_id": incident["dispatch_record_id"], "ack_token": incident["ack_token"], "ack_status": "acknowledged"}).encode()}
            request = Request({"type": "http", "headers": [(b"authorization", b"Bearer test-secret")]}, receive)
            with sessions() as callback_db:
                result = await endpoint.dispatch_ack_webhook(request, callback_db)
                assert result["status"] == "acknowledged"
            raise DispatchSubmissionUncertain("POST response lost after valid callback")
    with sessions() as db:
        emergency, station = make_incident(db)
        result = asyncio.run(execute_dispatch(db, emergency.id, station.id, EarlyAck()))
        assert result["status"] == "acknowledged"
        db.refresh(emergency)
        assert emergency.pipeline_status == "dispatched"
        assert db.query(DispatchRecord).one().status == DispatchStatus.acknowledged


def test_reused_command_key_cannot_select_a_different_station(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        another = Station(name="Other", type="medical", address="Test", latitude=15.35, longitude=75.13, phone="+919000000002")
        db.add(another)
        db.commit()
        fake = FakeCalls()
        asyncio.run(execute_dispatch(db, emergency.id, station.id, fake, idempotency_key="same-command"))
        result = asyncio.run(execute_dispatch(db, emergency.id, another.id, fake, idempotency_key="same-command"))
        assert result["status"] == "idempotency_conflict"
        assert len(fake.calls) == 1


def test_observed_terminal_survives_provider_outage_and_preserves_resolved_incident(sessions, monkeypatch):
    with sessions() as db:
        emergency, station = make_incident(db)
        asyncio.run(execute_dispatch(db, emergency.id, station.id, FakeCalls()))
        record = db.query(DispatchRecord).one()
        record.call_status = "completed"
        record.ack_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
        emergency.status = "resolved"
        emergency.pipeline_status = "dispatched"
        db.commit()
    async def no_poll(*args, **kwargs):
        raise AssertionError("Persisted terminal evidence must not depend on another GET")
    monkeypatch.setattr(httpx.AsyncClient, "get", no_poll)
    asyncio.run(_recover_dispatches_once(sessions, BolnaMessageService(api_token="test", agent_id="test")))
    with sessions() as db:
        assert db.query(DispatchRecord).one().status == DispatchStatus.no_answer
        assert db.query(DispatchRecord).one().active_claim is None
        assert db.query(Emergency).one().status.value == "resolved"
        assert db.query(Emergency).one().pipeline_status == "dispatched"


def test_legacy_ack_without_service_column_still_prevents_redial(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        db.add(DispatchRecord(emergency_id=emergency.id, station_id=station.id, status=DispatchStatus.acknowledged, service_type=None))
        db.commit()
        fake = FakeCalls()
        result = asyncio.run(execute_dispatch(db, emergency.id, station.id, fake))
        assert result["status"] == "already_acknowledged"
        assert not fake.calls


@pytest.mark.parametrize("status", ["dispatched", "en_route"])
def test_late_fire_after_medical_ack_requires_review_without_reopening_or_dialing(sessions, monkeypatch, status):
    from app.services import dispatch_service
    with sessions() as db:
        emergency, station = make_incident(db)
        emergency.status = status
        emergency.pipeline_status = "dispatched"
        db.add(DispatchRecord(emergency_id=emergency.id, station_id=station.id, status=DispatchStatus.acknowledged))
        db.commit()
        emergency.emergency_type = "Medical, Fire"
        assert dispatch_service.review_service_coverage(db, emergency, "Medical")
        db.commit()
        assert emergency.status.value == status
        assert emergency.pipeline_status == "needs_review"
        async def no_dial(*args, **kwargs):
            raise AssertionError("Late service requirements cannot authorize automatic calls")
        monkeypatch.setattr(dispatch_service, "execute_dispatch", no_dial)
        result = asyncio.run(dispatch_service.auto_run_full_pipeline(db, emergency))
        assert result["status"] == "needs_review"
        assert db.query(DispatchRecord).count() == 1
        assert db.query(WorkflowAudit).filter_by(event_type="service_requirements_changed").count() == 1


def test_service_review_projection_does_not_reopen_resolved_incident(sessions):
    from app.services.dispatch_service import review_service_coverage
    with sessions() as db:
        emergency, _ = make_incident(db)
        emergency.status = "resolved"
        emergency.pipeline_status = "dispatched"
        emergency.emergency_type = "Medical, Fire"
        db.commit()
        assert not review_service_coverage(db, emergency, "Medical")
        assert emergency.status.value == "resolved"
        assert emergency.pipeline_status == "dispatched"


def test_callback_for_original_service_does_not_erase_late_service_review(sessions, monkeypatch):
    from app.services.dispatch_service import review_service_coverage
    from app.api.v1.endpoints import dispatch as endpoint
    from starlette.requests import Request
    monkeypatch.setattr(endpoint, "BOLNA_WEBHOOK_SECRET", "test-secret")
    with sessions() as db:
        emergency, station = make_incident(db)
        asyncio.run(execute_dispatch(db, emergency.id, station.id, FakeCalls()))
        record = db.query(DispatchRecord).one()
        emergency.emergency_type = "Medical, Fire"
        assert review_service_coverage(db, emergency, "Medical")
        db.commit()
        async def receive():
            return {"type": "http.request", "body": json.dumps({"dispatch_record_id": record.id, "call_id": "provider-execution", "ack_status": "acknowledged"}).encode()}
        request = Request({"type": "http", "headers": [(b"authorization", b"Bearer test-secret")]}, receive)
        assert asyncio.run(endpoint.dispatch_ack_webhook(request, db))["status"] == "acknowledged"
        assert emergency.pipeline_status == "needs_review"
        assert emergency.status.value == "dispatched"
        assert db.query(WorkflowJob).filter(WorkflowJob.job_key.like("service_coverage:%")).count() == 0


def test_archived_incident_cannot_dial_from_manual_or_delayed_work(sessions, monkeypatch):
    from app.services import dispatch_service
    with sessions() as db:
        emergency, station = make_incident(db)
        emergency.archived_at = datetime.now(timezone.utc)
        enqueue_job(db, "retired-work", "pipeline", emergency.id)
        db.commit()
        fake = FakeCalls()
        assert asyncio.run(execute_dispatch(db, emergency.id, station.id, fake)) is None
        assert asyncio.run(dispatch_service.auto_run_full_pipeline(db, emergency))["status"] == "archived"
        async def no_pipeline(*args):
            raise AssertionError("Archived work cannot run a contact pipeline")
        monkeypatch.setattr(dispatch_service, "auto_trigger_dispatch_pipeline", no_pipeline)
    assert asyncio.run(run_workflow_jobs_once(sessions)) == 1
    assert not fake.calls


def test_wrong_service_and_new_key_for_covered_service_cannot_place_calls(sessions):
    with sessions() as db:
        emergency, station = make_incident(db)
        wrong = Station(name="Police", type="police", address="Test", latitude=15.35, longitude=75.13, phone="+919000000002")
        db.add(wrong)
        db.commit()
        fake = FakeCalls()
        assert asyncio.run(execute_dispatch(db, emergency.id, wrong.id, fake))["status"] == "ineligible_station"
        db.add(DispatchRecord(emergency_id=emergency.id, station_id=station.id, status=DispatchStatus.acknowledged))
        db.commit()
        assert asyncio.run(execute_dispatch(db, emergency.id, station.id, fake, idempotency_key="deliberate-new-key"))["status"] == "already_acknowledged"
        assert not fake.calls


def test_duplicate_signal_preserves_distinct_incidents_and_persists_review(sessions):
    from app.services.dispatch_service import run_validation_pipeline
    with sessions() as db:
        previous, _ = make_incident(db)
        previous.created_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        current, _ = make_incident(db)
        current.description = "A separate caller with an unconfirmed relationship"
        db.commit()
        result = asyncio.run(run_validation_pipeline(db, current))
        assert result["status"] == "pending_manual_review"
        assert db.query(Emergency).count() == 2
        assert current.description == "A separate caller with an unconfirmed relationship"
        assert db.query(WorkflowAudit).filter_by(event_type="duplicate_candidate", emergency_id=current.id).count() == 1


def test_audit_uses_request_actor_and_worker_does_not_inherit_it(sessions, monkeypatch):
    from app.core.security import current_actor
    from app.services import workflow_service
    with sessions() as db:
        emergency, _ = make_incident(db)
        token = current_actor.set("operator-alice")
        try:
            workflow_service.audit(db, emergency.id, "operator_action", "accepted")
            enqueue_job(db, "actor-test", "pipeline", emergency.id)
            db.commit()
            observed = []
            async def execute(db, job):
                observed.append(current_actor.get())
            monkeypatch.setattr(workflow_service, "_execute_job", execute)
            asyncio.run(run_workflow_jobs_once(sessions))
            assert current_actor.get() == "operator-alice"
        finally:
            current_actor.reset(token)
        assert db.query(WorkflowAudit).filter_by(event_type="operator_action").one().actor == "operator-alice"
        assert observed and set(observed) == {"backend"}
