import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import extract, func, update, or_
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.emergency import Emergency
from app.schemas.emergency import EmergencyCreate, EmergencyUpdate, EmergencyStatus
from app.services.geocoding_service import geocode_location
from app.models.intake import LocationObservation
from app.services.intake_service import bind_identities, resolve_identity, assert_execution_identity, IdentityConflict
from app.services.provider_event_service import preserve_event

logger = logging.getLogger("savior.emergency")

OPERATOR_STATUS_TRANSITIONS = {
    EmergencyStatus.dispatched: {EmergencyStatus.en_route, EmergencyStatus.resolved},
    EmergencyStatus.en_route: {EmergencyStatus.resolved},
    EmergencyStatus.resolved: set(),
    EmergencyStatus.pending: set(),
}


class InvalidEmergencyTransition(ValueError):
    pass


def _apply_geocoding(record: Emergency, result: dict) -> None:
    if record.location_captured or record.location_source == "browser_gps":
        return
    record.latitude = result["lat"]
    record.longitude = result["lng"]
    record.geocoded_place_name = result.get("place_name")
    record.geocoded_osm_type = result.get("osm_type")
    record.geocoded_osm_key = result.get("osm_key")
    record.geocoded_city = result.get("city")
    record.geocoded_state = result.get("state")
    record.location_source = "text_geocode"
    record.location_observed_at = datetime.now(timezone.utc)


def _persist_geocoding(db: Session, emergency_id: int, result: dict, expected_location: str | None = None) -> bool:
    """Conditional SQL prevents a delayed Photon result overwriting browser GPS."""
    now = datetime.now(timezone.utc)
    statement = update(Emergency).where(
        Emergency.id == emergency_id,
        or_(Emergency.location_captured.is_(False), Emergency.location_captured.is_(None)),
        or_(Emergency.location_source.is_(None), Emergency.location_source != "browser_gps"),
    )
    if expected_location is not None:
        statement = statement.where(Emergency.location == expected_location)
    changed = db.execute(statement.values(latitude=result["lat"], longitude=result["lng"], location_source="text_geocode",
             location_observed_at=now, geocoded_place_name=result.get("place_name"),
             geocoded_osm_type=result.get("osm_type"), geocoded_osm_key=result.get("osm_key"),
             geocoded_city=result.get("city"), geocoded_state=result.get("state")))
    if changed.rowcount:
        db.add(LocationObservation(emergency_id=emergency_id, source="text_geocode",
                                  latitude=result["lat"], longitude=result["lng"], observed_at=now))
    return bool(changed.rowcount)


async def create_emergency(db: Session, data: EmergencyCreate, background_geocode: bool = False) -> Emergency:
    identities = [value for value in [data.inbound_execution_id, data.bolna_call_id] if value]
    if not identities:
        raise HTTPException(status_code=422, detail="Provider call identity is required for incident intake")
    try:
        existing = resolve_identity(db, identities)
    except IdentityConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if existing:
        try:
            for identity in identities:
                assert_execution_identity(db, existing, identity)
            bind_identities(db, existing, identities)
        except IdentityConflict as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return await _merge_emergency_update(db, existing, data)

    record = Emergency(**data.model_dump(exclude_none=True))
    if record.latitude is not None and record.longitude is not None:
        record.location_source = "provider_reported"
        record.location_observed_at = datetime.now(timezone.utc)
    if data.bolna_call_id and not record.inbound_execution_id:
        record.inbound_execution_id = data.bolna_call_id
    # Mid-call creations (post_api_emergency carries bolna_call_id) gate the
    # auto-dispatch until the transcript-complete webhook ends the call.
    if identities:
        record.inbound_call_active = True
        from app.core.config import INBOUND_CALL_MAX_WAIT_SECONDS
        record.call_wait_deadline = datetime.now(timezone.utc) + timedelta(seconds=INBOUND_CALL_MAX_WAIT_SECONDS)
    db.add(record)
    try:
        db.flush()
        bind_identities(db, record, identities)
        preserve_event(db, record.id, "incident_report", data.model_dump(mode="json", exclude_unset=True))
        if record.latitude is not None and record.longitude is not None:
            db.add(LocationObservation(emergency_id=record.id, source="provider_reported",
                                      latitude=record.latitude, longitude=record.longitude))
        from app.services.workflow_service import enqueue_job
        enqueue_job(db, f"intake:{record.id}", "geocode_pipeline", record.id,
                    {"location": data.location, "landmark": data.landmark})
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = resolve_identity(db, identities)
        if not existing:
            raise
        return await _merge_emergency_update(db, existing, data)
    db.refresh(record)

    # Both compatibility modes acknowledge durable intent only. Running network
    # work inline as well as from the queue would duplicate SMS after restart.
    return record


async def _merge_emergency_update(db: Session, record: Emergency, data: EmergencyCreate) -> Emergency:
    """Merge non-empty fields from data into existing emergency record.
    Empty strings are already normalized to None by EmergencyCreate validator.
    victims: only overwrite if new value > 0 or existing is None.
    """
    if record.status.value == "resolved" or record.archived_at is not None:
        raise HTTPException(status_code=409, detail="Terminal incidents require an explicit operator review")
    previous_emergency_type = record.emergency_type
    previous_location = (record.location, record.landmark)
    update_data = data.model_dump(exclude_unset=True, exclude={"bolna_call_id", "inbound_execution_id"})
    if record.location_captured or record.location_source == "browser_gps":
        update_data = {key: value for key, value in update_data.items() if key not in {"latitude", "longitude", "location"}}

    for key, value in update_data.items():
        if value is None or value == "":
            continue
        if key == "victims":
            # Only overwrite victims if new value > 0 (fixes false 0 from early report)
            # or if existing is None (never set)
            if value > 0 or record.victims is None:
                setattr(record, key, value)
            continue
        setattr(record, key, value)

    if update_data.get("latitude") is not None and update_data.get("longitude") is not None:
        record.location_source = "provider_reported"
        record.location_observed_at = datetime.now(timezone.utc)
        db.add(LocationObservation(emergency_id=record.id, source="provider_reported",
                                  latitude=record.latitude, longitude=record.longitude))

    record.revision = (record.revision or 0) + 1
    preserve_event(db, record.id, "incident_report", data.model_dump(mode="json", exclude_unset=True))
    from app.services.dispatch_service import review_service_coverage
    review_service_coverage(db, record, previous_emergency_type)
    from app.services.workflow_service import enqueue_job
    location_changed = (record.location, record.landmark) != previous_location
    if location_changed and not record.location_captured and update_data.get("latitude") is None:
        # A corrected text address invalidates its prior text coordinates. Do
        # not route on the old address or hold the identity lock across HTTP.
        record.latitude = None
        record.longitude = None
        record.location_source = None
        enqueue_job(db, f"facts-geocode:{record.id}:{record.revision}", "geocode_pipeline", record.id,
                    {"location": record.location, "landmark": record.landmark})
    else:
        enqueue_job(db, f"facts:{record.id}:{record.revision}", "pipeline", record.id)

    db.commit()
    db.refresh(record)

    logger.info("Merged update for emergency %d", record.id)
    return record


async def _geocode_and_pipeline(emergency_id: int, location: str, landmark: str | None) -> None:
    """Background task: geocode and run pipeline for a newly created emergency."""
    from app.core.database import SessionLocal
    from app.services.dispatch_service import auto_trigger_dispatch_pipeline

    try:
        result = await geocode_location(location or landmark, landmark if location else None)
        db = SessionLocal()
        try:
            record = db.query(Emergency).filter(Emergency.id == emergency_id).first()
            if not record:
                logger.warning("Emergency %d not found for background geocoding", emergency_id)
                return
            if result:
                _persist_geocoding(db, record.id, result, expected_location=location)
                db.commit()
                db.refresh(record)

            await auto_trigger_dispatch_pipeline(db, record)
        finally:
            db.close()
    except Exception as e:
        logger.error("Background geocode/pipeline failed for emergency %d (%s)", emergency_id, type(e).__name__)
        # The durable worker must observe failure and retain retry/review intent.
        raise


def get_emergencies(db: Session, limit: int = 100, offset: int = 0) -> list[Emergency]:
    return db.query(Emergency).filter(Emergency.archived_at.is_(None)).order_by(Emergency.created_at.desc(), Emergency.id.desc()).offset(offset).limit(limit).all()


def get_emergency(db: Session, emergency_id: int) -> Emergency | None:
    return db.query(Emergency).filter(Emergency.id == emergency_id).first()


def get_recent_emergencies(db: Session, limit: int = 10, offset: int = 0, in_coverage: bool = False) -> list[Emergency]:
    q = db.query(Emergency).filter(Emergency.archived_at.is_(None)).order_by(Emergency.created_at.desc(), Emergency.id.desc())
    if in_coverage:
        q = q.filter(Emergency.pipeline_status != "pending_manual_review")
    return q.offset(offset).limit(limit).all()


def get_emergencies_by_severity(db: Session, severity: str) -> list[Emergency]:
    return (
        db.query(Emergency)
        .filter(Emergency.severity == severity)
        .order_by(Emergency.created_at.desc())
        .all()
    )


def get_emergencies_by_type(db: Session, emergency_type: str) -> list[Emergency]:
    return (
        db.query(Emergency)
        .filter(Emergency.emergency_type == emergency_type)
        .order_by(Emergency.created_at.desc())
        .all()
    )


def get_emergencies_by_location(db: Session, location: str) -> list[Emergency]:
    return (
        db.query(Emergency)
        .filter(Emergency.location.like(f"%{location}%"))
        .order_by(Emergency.created_at.desc())
        .all()
    )


def get_emergencies_by_date(db: Session, target_date: date) -> list[Emergency]:
    start_dt = datetime.combine(target_date, datetime.min.time())
    end_dt = start_dt + timedelta(days=1)
    return (
        db.query(Emergency)
        .filter(Emergency.created_at >= start_dt, Emergency.created_at < end_dt)
        .order_by(Emergency.created_at.desc())
        .all()
    )


def get_mass_casualty_emergencies(db: Session, min_victims: int = 10) -> list[Emergency]:
    return (
        db.query(Emergency)
        .filter(Emergency.victims >= min_victims)
        .order_by(Emergency.created_at.desc())
        .all()
    )


def get_emergency_stats(db: Session, days: int | None = None, today: bool = False) -> dict:
    q = db.query(Emergency).filter(Emergency.archived_at.is_(None))
    if today:
        IST_OFFSET = timedelta(hours=5, minutes=30)
        now_ist = datetime.now(timezone.utc) + IST_OFFSET
        today_start_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = today_start_ist - IST_OFFSET
        q = q.filter(Emergency.created_at >= today_start_utc)
    elif days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        q = q.filter(Emergency.created_at >= cutoff)

    total = q.count()

    severity_rows = (
        q.with_entities(Emergency.severity, func.count(Emergency.id).label("count"))
        .group_by(Emergency.severity)
        .all()
    )
    by_severity = {row.severity: row.count for row in severity_rows if row.severity is not None}

    status_rows = (
        q.with_entities(Emergency.status, func.count(Emergency.id).label("count"))
        .group_by(Emergency.status)
        .all()
    )
    by_status = {row.status.value: row.count for row in status_rows}

    type_rows = (
        q.with_entities(Emergency.emergency_type, func.count(Emergency.id).label("count"))
        .group_by(Emergency.emergency_type)
        .all()
    )
    by_type = {row.emergency_type: row.count for row in type_rows}

    active_count = q.filter(Emergency.status != EmergencyStatus.resolved).count()
    resolved_count = q.filter(Emergency.status == EmergencyStatus.resolved).count()

    IST_OFFSET = timedelta(hours=5, minutes=30)
    hourly_rows = (
        q.with_entities(
            extract("hour", Emergency.created_at).label("hour"),
            func.count(Emergency.id).label("count"),
        )
        .group_by(extract("hour", Emergency.created_at))
        .order_by(extract("hour", Emergency.created_at))
        .all()
    )
    hourly_counts = {}
    for row in hourly_rows:
        utc_hour = int(row.hour)
        ist_hour = int((utc_hour + 5.5) % 24)
        hourly_counts[ist_hour] = hourly_counts.get(ist_hour, 0) + row.count
    by_hour = [{"hour": f"{h:02d}:00", "count": hourly_counts.get(h, 0)} for h in range(24)]

    return {
        "total_emergencies": total,
        "active_count": active_count,
        "resolved_count": resolved_count,
        "by_severity": by_severity,
        "by_status": by_status,
        "by_type": by_type,
        "by_hour": by_hour,
    }


def get_emergencies_by_caller(db: Session, phone: str) -> list[Emergency]:
    return (
        db.query(Emergency)
        .filter(Emergency.caller_phone == phone)
        .order_by(Emergency.created_at.desc())
        .all()
    )


def update_emergency(db: Session, emergency_id: int, data: EmergencyUpdate) -> Emergency | None:
    record = db.query(Emergency).filter(Emergency.id == emergency_id).with_for_update().first()
    if not record:
        return None
    if data.status != record.status and data.status not in OPERATOR_STATUS_TRANSITIONS[record.status]:
        raise InvalidEmergencyTransition(
            f"Cannot change emergency status from {record.status.value} to {data.status.value}"
        )
    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(record, key, value)
    record.revision += 1
    from app.services.workflow_service import audit
    from app.core.security import current_actor
    audit(db, record.id, "operator_status", record.status.value, actor=current_actor.get())
    db.commit()
    db.refresh(record)
    return record


async def backfill_coordinates(db: Session) -> dict:
    records = db.query(Emergency).filter(
        Emergency.latitude.is_(None),
        Emergency.longitude.is_(None),
        Emergency.location.isnot(None),
    ).all()
    updated = 0; failed = 0
    for record in records:
        result = await geocode_location(record.location, record.landmark)
        if result:
            updated += int(_persist_geocoding(db, record.id, result, expected_location=record.location))
        else:
            failed += 1
    db.commit()
    return {"total": len(records), "updated": updated, "failed": failed}


def delete_emergency(db: Session, emergency_id: int) -> bool:
    record = db.query(Emergency).filter(Emergency.id == emergency_id).with_for_update().first()
    if not record:
        return False
    from app.models.dispatch_record import DispatchRecord, DispatchStatus
    if db.query(DispatchRecord).filter(DispatchRecord.emergency_id == emergency_id,
                                      DispatchRecord.status == DispatchStatus.pending_call).first():
        raise InvalidEmergencyTransition("Reconcile the active station call before archiving")
    # Retire from operational feeds without erasing incident/provider evidence.
    record.archived_at = datetime.now(timezone.utc)
    record.revision += 1
    from app.services.workflow_service import audit
    from app.core.security import current_actor
    audit(db, record.id, "incident_archived", "archived", actor=current_actor.get())
    db.commit()
    return True
