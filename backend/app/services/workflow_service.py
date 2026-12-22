"""Database-owned work intent; network side effects are never blindly replayed."""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, update
from sqlalchemy.orm import Session

from app.models.workflow import WorkflowAudit, WorkflowJob

logger = logging.getLogger(__name__)


def enqueue_job(db: Session, job_key: str, kind: str, emergency_id: int, payload: dict | None = None,
                *, available_at: datetime | None = None) -> WorkflowJob:
    existing = db.query(WorkflowJob).filter(WorkflowJob.job_key == job_key).first()
    if existing:
        return existing
    values = dict(job_key=job_key, kind=kind, emergency_id=emergency_id,
                  payload_json=json.dumps(payload or {}, separators=(",", ":")))
    if available_at is not None:
        values["available_at"] = available_at
    dialect = db.get_bind().dialect.name
    if dialect == "mysql":
        from sqlalchemy.dialects.mysql import insert
        statement = insert(WorkflowJob).values(**values)
        db.execute(statement.on_duplicate_key_update(job_key=statement.inserted.job_key))
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
        db.execute(insert(WorkflowJob).values(**values).on_conflict_do_nothing(index_elements=["job_key"]))
    else:
        job = WorkflowJob(**values)
        db.add(job)
        db.flush()
    return db.query(WorkflowJob).filter(WorkflowJob.job_key == job_key).with_for_update().one()


def schedule_post_call_dispatch(db: Session, emergency) -> WorkflowJob:
    """Queue the GPS text now and persist the dispatch deadline atomically."""
    if emergency.caller_phone and not emergency.location_captured:
        enqueue_job(db, f"location_sms:{emergency.id}", "location_sms", emergency.id)
    return enqueue_job(
        db, f"post-call-dispatch:{emergency.id}", "pipeline", emergency.id,
        available_at=datetime.now(timezone.utc) + timedelta(seconds=30),
    )


def enqueue_work(db: Session, kind: str, emergency_id: int, dedupe_key: str, payload: dict | None = None) -> WorkflowJob:
    return enqueue_job(db, dedupe_key, kind, emergency_id, payload)


def audit(db: Session, emergency_id: int, event_type: str, outcome: str, dispatch_record_id: int | None = None, actor: str | None = None) -> None:
    from app.core.security import current_actor
    actor = current_actor.get() if actor is None else actor
    db.add(WorkflowAudit(emergency_id=emergency_id, event_type=event_type,
                         outcome=outcome, dispatch_record_id=dispatch_record_id, actor=actor))
    enqueue_job(db, f"notification:{uuid.uuid4().hex}", "broadcast", emergency_id, {"event_type": event_type})


async def run_workflow_jobs_once(session_factory=None, limit: int = 25) -> int:
    from app.core.database import SessionLocal
    factory = session_factory or SessionLocal
    with factory() as db:
        now = datetime.now(timezone.utc)
        candidates = db.query(WorkflowJob.id, WorkflowJob.emergency_id, WorkflowJob.kind).filter(
            WorkflowJob.available_at <= now,
            or_(WorkflowJob.status == "queued", and_(WorkflowJob.status == "running", WorkflowJob.lease_until < now)),
        ).order_by(WorkflowJob.id).limit(limit).all()
    # A slow provider for one incident cannot block every other victim. Work
    # for one incident remains ordered and network concurrency stays bounded.
    groups: dict[int, list[int]] = {}
    independent = []
    for job_id, emergency_id, kind in candidates:
        if kind in {"initial_dispatch", "location_sms"}:
            independent.append(job_id)
        else:
            groups.setdefault(emergency_id, []).append(job_id)
    semaphore = asyncio.Semaphore(4)
    async def process_incident(job_ids: list[int]) -> int:
        async with semaphore:
            return sum([await _run_job_once(factory, job_id) for job_id in job_ids])
    async def process_dispatch(job_id: int) -> int:
        async with semaphore:
            return await _run_job_once(factory, job_id)
    return sum(await asyncio.gather(
        *(process_incident(ids) for ids in groups.values()),
        *(process_dispatch(job_id) for job_id in independent),
    ))


async def _run_job_once(factory, job_id: int) -> int:
    from app.core.security import current_actor
    token = current_actor.set("backend")
    try:
        return await _run_job_as_backend(factory, job_id)
    finally:
        current_actor.reset(token)


async def _run_job_as_backend(factory, job_id: int) -> int:
    with factory() as db:
        now = datetime.now(timezone.utc)
        claimed = db.execute(update(WorkflowJob).where(
            WorkflowJob.id == job_id,
            WorkflowJob.available_at <= now,
            or_(WorkflowJob.status == "queued", and_(WorkflowJob.status == "running", WorkflowJob.lease_until < now)),
        ).values(status="running", lease_until=now + timedelta(seconds=120), attempts=WorkflowJob.attempts + 1))
        db.commit()
        if claimed.rowcount != 1:
            return 0
        job = db.get(WorkflowJob, job_id)
        try:
            # Complete/cancel inside the lease; SMS has a separate persisted
            # started marker, so even cancellation cannot cause a duplicate.
            async with asyncio.timeout(90):
                await _execute_job(db, job)
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc)
            job.lease_until = None
            db.commit()
            return 1
        except Exception as exc:
            db.rollback()
            job = db.get(WorkflowJob, job_id)
            if job.status != "needs_review":
                job.status = "queued" if job.attempts < 5 else "needs_review"
            job.last_error = type(exc).__name__
            job.available_at = datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** job.attempts))
            job.lease_until = None
            db.commit()
            logger.error("Workflow job %d failed (%s)", job_id, type(exc).__name__)
            return 0


async def _execute_job(db: Session, job: WorkflowJob) -> None:
    from app.models.emergency import Emergency
    from app.services.dispatch_service import auto_run_full_pipeline, auto_trigger_dispatch_pipeline, dispatch_after_call_end
    record = db.get(Emergency, job.emergency_id)
    if not record:
        raise ValueError("Incident missing")
    if (record.status.value == "resolved" or record.archived_at is not None) and job.kind != "broadcast":
        return
    payload = json.loads(job.payload_json)
    if job.kind == "geocode_pipeline":
        from app.services.emergency_service import _geocode_and_pipeline
        await _geocode_and_pipeline(record.id, payload.get("location", record.location), payload.get("landmark", record.landmark))
    elif job.kind == "call_end_pipeline":
        await dispatch_after_call_end(db, record)
    elif job.kind == "pipeline":
        if record.latitude is None or record.longitude is None:
            await auto_trigger_dispatch_pipeline(db, record)
        else:
            await auto_run_full_pipeline(db, record)
    elif job.kind == "initial_dispatch":
        from app.services.dispatch_service import execute_dispatch
        from app.models.station import Station
        from app.services.station_service import required_station_types
        station = db.get(Station, payload["station_id"])
        if not station or station.type != payload["service_type"] or station.type not in required_station_types(record.emergency_type):
            job.status = "needs_review"
            db.commit()
            raise ValueError("Dispatch plan no longer matches incident")
        result = await execute_dispatch(db, record.id, station.id,
                                        idempotency_key=f"initial-{station.type}", initial_service=True)
        job.result_json = json.dumps(result or {"status": "needs_review"})
    elif job.kind == "broadcast":
        from app.core.websocket import manager
        await manager.broadcast({"type": "incident_invalidated", "emergency_id": record.id})
    elif job.kind == "station_sms":
        from app.services.sms_service import send_sms_result
        job.status = "needs_review"
        db.commit()
        message = f"SAVIOR DISPATCH #{record.id}: {record.emergency_type}. Location: {record.location}. {record.description or ''}. Contact the dispatch center to acknowledge."
        receipt = await send_sms_result(payload["station_phone"], message)
        accepted = receipt.accepted
        job.result_json = json.dumps({"provider_id": receipt.provider_id, "status": receipt.status, "accepted": accepted})
        audit(db, record.id, "station_sms", "provider_accepted" if accepted else "not_accepted", payload.get("dispatch_record_id"))
        db.commit()
        if not accepted:
            raise RuntimeError("Station SMS not accepted")
    elif job.kind == "location_sms":
        from app.services.sms_service import build_location_sms, send_sms_result
        from app.core.config import BASE_URL
        if record.location_captured or record.location_source == "browser_gps":
            audit(db, record.id, "location_sms", "skipped_gps_already_captured")
            return
        recipient = payload.get("verified_phone") or record.caller_phone
        if not recipient:
            raise ValueError("Caller contact unavailable")
        # This durable marker prevents replay after a crash following acceptance.
        job.status = "needs_review"
        db.commit()
        phone, message = build_location_sms(recipient, record.id, BASE_URL)
        receipt = await send_sms_result(phone, message)
        accepted = receipt.accepted
        job.result_json = json.dumps({"provider_id": receipt.provider_id, "status": receipt.status, "accepted": accepted})
        audit(db, record.id, "location_sms", "provider_accepted" if accepted else "not_accepted")
        db.commit()
        if not accepted:
            raise RuntimeError("SMS not accepted")
    else:
        raise ValueError("Unsupported workflow kind")
