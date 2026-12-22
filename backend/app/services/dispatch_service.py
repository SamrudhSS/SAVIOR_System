import asyncio
import logging
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import INBOUND_CALL_MAX_WAIT_SECONDS
from app.core.websocket import manager
from app.models.emergency import Emergency
from app.models.dispatch_record import DispatchRecord, DispatchStatus
from app.models.station import Station
from app.models.workflow import WorkflowAudit, WorkflowJob
from app.services.geospatial_service import get_district_for_emergency
from app.services.geocoding_service import reverse_geocode_location
from app.services.duplicate_service import is_duplicate
from app.services.station_service import rank_stations, required_station_types
from app.services.workflow_service import audit, enqueue_job, schedule_post_call_dispatch
from app.services.message_service import (
    DispatchSubmissionUncertain,
    BolnaMessageService,
    MessageService,
    DispatchCallError,
)

logger = logging.getLogger("savior.dispatch")

# Default message service for MVP
_default_message_service: MessageService = BolnaMessageService()

SWEEP_INTERVAL_SECONDS = 5


def _waiting_for_gps(db: Session, emergency_id: int) -> bool:
    started = db.query(WorkflowJob.created_at).filter_by(
        job_key=f"post-call-dispatch:{emergency_id}"
    ).scalar()
    return bool(started and started.replace(tzinfo=timezone.utc) + timedelta(seconds=30) > datetime.now(timezone.utc))


def service_review_pending(db: Session, emergency_id: int) -> bool:
    latest = db.query(WorkflowAudit).filter(
        WorkflowAudit.emergency_id == emergency_id,
        WorkflowAudit.event_type.in_(["service_requirements_changed", "service_review_resumed"]),
    ).order_by(WorkflowAudit.id.desc()).first()
    return bool(latest and latest.event_type == "service_requirements_changed")


def review_service_coverage(db: Session, emergency: Emergency, previous_emergency_type: str | None = None) -> bool:
    """Late service requirements require operator review, never inferred coverage.

    The caller owns the fact-update transaction. Lifecycle authority is preserved;
    a resolved or archived incident is never reopened by this projection.
    """
    if emergency.status.value == "resolved" or emergency.archived_at is not None:
        return False
    db.flush()
    required = required_station_types(emergency.emergency_type)
    covered = {kind for (kind,) in db.query(Station.type).join(
        DispatchRecord, DispatchRecord.station_id == Station.id,
    ).filter(DispatchRecord.emergency_id == emergency.id, DispatchRecord.status == DispatchStatus.acknowledged).all()}
    changed = previous_emergency_type is not None and required != required_station_types(previous_emergency_type)
    attempted = db.query(DispatchRecord.id).filter(DispatchRecord.emergency_id == emergency.id).first() is not None
    requires_review = changed and attempted and bool(required - covered)
    open_review = service_review_pending(db, emergency.id)
    if requires_review or open_review:
        emergency.pipeline_status = "needs_review"
        if not open_review:
            audit(db, emergency.id, "service_requirements_changed", "needs_review")
        return True
    return False


def build_incident_dict(
    emergency: Emergency,
    record: Optional[DispatchRecord] = None,
    station: Optional[Station] = None,
) -> dict:
    """Build the incident payload passed to the Bolna outbound agent as user_data.
    Used for first dispatch and manual redispatch calls so every call carries full details."""
    location = emergency.location or emergency.landmark or ""
    if emergency.location_source == "browser_gps":
        if emergency.geocoded_place_name:
            location = f"{emergency.geocoded_place_name} (near browser GPS)"
        elif emergency.latitude is not None and emergency.longitude is not None:
            coordinates = f"{emergency.latitude:.5f}, {emergency.longitude:.5f}"
            location = f"{location}; browser GPS {coordinates}" if location else f"Browser GPS {coordinates}"
    incident = {
        "emergency_id": emergency.id,
        "dispatch_record_id": record.id if record else None,
        "emergency_type": emergency.emergency_type,
        "location": location,
        "description": emergency.description or "",
        "severity": emergency.severity or "",
        "victims": str(emergency.victims) if emergency.victims else "",
        "caller_name": emergency.caller_name or "",
        "summary": emergency.summary or "",
    }
    if station:
        incident["station_id"] = station.id
        incident["station_name"] = station.name
        incident["station_type"] = station.type
        incident["station_phone"] = station.phone or ""
    return incident


async def _send_dispatch_sms_fallback(db: Session, station_phone: str, emergency: Emergency, record: DispatchRecord) -> bool:
    """SMS the station the dispatch details when Bolna call placement fails."""
    enqueue_job(db, f"station_sms:{record.id}", "station_sms", emergency.id,
                {"station_phone": station_phone, "dispatch_record_id": record.id})
    db.commit()
    return True



async def run_validation_pipeline(db: Session, emergency: Emergency) -> dict:
    """Run validation steps after location is captured (or on creation if coords exist).

    Steps:
    1. District check (Shapely + GeoJSON)
    2. Duplicate check (SQL query)
    """
    result = {"district_check": None, "duplicate_check": None, "status": "validating"}

    emergency.pipeline_status = "validating"

    # District check (if coordinates exist)
    if emergency.latitude is not None and emergency.longitude is not None:
        district_info = get_district_for_emergency(emergency.latitude, emergency.longitude)
        emergency.district_check = district_info["district"]
        result["district_check"] = district_info

        if district_info["requires_manual_review"]:
            emergency.pipeline_status = "pending_manual_review"
            logger.info("Emergency %d outside coverage area — marked for manual review", emergency.id)
            db.commit()
            db.refresh(emergency)
            result["status"] = "pending_manual_review"
            return result

    # Duplicate check (if location string provided)
    if emergency.location:
        dup, existing = is_duplicate(db, emergency.location, emergency.emergency_type, emergency.created_at, exclude_id=emergency.id)
        result["duplicate_check"] = {"is_duplicate": dup, "existing_id": existing.id if existing else None}
        if dup and existing:
            logger.info("Emergency %d may overlap emergency %d; operator review required", emergency.id, existing.id)
            # Location/type equality is a candidate signal, never proof that
            # two victims are one incident or authority to merge their facts.
            result["status"] = "pending_manual_review"
            emergency.pipeline_status = "pending_manual_review"
            audit(db, emergency.id, "duplicate_candidate", f"review_required:{existing.id}")
            db.commit()
            db.refresh(emergency)
            return result

    db.commit()
    db.refresh(emergency)
    result["status"] = "validated"
    emergency.pipeline_status = "validated"
    db.commit()
    db.refresh(emergency)
    return result


async def auto_run_full_pipeline(db: Session, emergency: Emergency) -> dict:
    """Fully automated pipeline: validate → rank → dispatch to top station.
    No dispatcher involvement needed. Returns final dispatch result.
    Any unexpected failure is caught and surfaced as dispatch_failed —
    never a silent stuck state."""
    try:
        return await _auto_run_full_pipeline_inner(db, emergency)
    except Exception as e:
        emergency_id = emergency.id
        logger.error("Auto-pipeline crashed for emergency %d (%s)", emergency_id, type(e).__name__)
        db.rollback()
        try:
            current = db.get(Emergency, emergency_id)
            if current and current.status.value not in {"dispatched", "en_route", "resolved"}:
                pending = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == emergency_id,
                                                         DispatchRecord.status == DispatchStatus.pending_call).first()
                current.pipeline_status = "needs_review" if pending else "dispatch_failed"
                audit(db, emergency_id, "pipeline_error", "needs_review" if pending else "dispatch_failed")
            db.commit()
        except Exception:
            db.rollback()
            # A worker must retain retry/review intent when even the failure
            # outcome cannot be committed. Never mark that job completed.
            raise
        try:
            await manager.broadcast({"type": "dispatch_failed", "emergency_id": emergency.id})
        except Exception:
            pass
        return {"status": "dispatch_failed", "message": "Pipeline failed; operator review required"}


async def _auto_run_full_pipeline_inner(db: Session, emergency: Emergency) -> dict:
    db.refresh(emergency)
    if emergency.archived_at is not None:
        return {"status": "archived"}
    if review_service_coverage(db, emergency):
        db.commit()
        return {"status": "needs_review", "message": "Changed responder requirements need operator review"}
    if emergency.status.value in {"resolved", "en_route", "dispatched"}:
        return {"status": emergency.status.value}
    if _waiting_for_gps(db, emergency.id):
        return {"status": "awaiting_gps_confirmation"}
    latest = db.query(DispatchRecord).filter(DispatchRecord.emergency_id == emergency.id).order_by(DispatchRecord.id.desc()).first()
    if latest and latest.status == DispatchStatus.pending_call:
        return {"status": "submission_uncertain" if latest.submission_state == "uncertain" else "pending_call", "dispatch_id": latest.id}
    if latest and latest.status in {DispatchStatus.rejected, DispatchStatus.no_answer, DispatchStatus.dispatch_failed}:
        # Delayed location/transcript jobs are not authorization to escalate.
        emergency.pipeline_status = "awaiting_redispatch"
        db.commit()
        return {"status": "awaiting_redispatch"}
    if emergency.latitude is None or emergency.longitude is None:
        emergency.pipeline_status = "awaiting_location"
        db.commit()
        return {"status": "awaiting_location"}
    if not emergency.inbound_call_active and emergency.location_source == "browser_gps" and not emergency.geocoded_place_name:
        location = (emergency.latitude, emergency.longitude)
        label = await reverse_geocode_location(*location)
        db.refresh(emergency)
        if label and emergency.location_source == "browser_gps" and (emergency.latitude, emergency.longitude) == location:
            emergency.geocoded_place_name = label
            audit(db, emergency.id, "gps_address_enriched", "reverse_geocoded")
            db.commit()
    validation = await run_validation_pipeline(db, emergency)
    if validation.get("status") != "validated":
        logger.info("Auto-pipeline stopped at validation for emergency %d: %s", emergency.id, validation.get("status"))
        return validation

    rankings = await run_ranking_pipeline(db, emergency)
    if not rankings:
        logger.warning("Auto-pipeline: no stations found for emergency %d", emergency.id)
        emergency.pipeline_status = "dispatch_failed"
        db.commit()
        await manager.broadcast({"type": "dispatch_failed", "emergency_id": emergency.id})
        return {"status": "dispatch_failed", "message": "No stations available"}

    # Inbound-call gate: the victim is still on the line — validate + rank now,
    # but do NOT place the station call until the transcript-complete webhook
    # (or the lost-webhook timeout) releases the gate.
    if emergency.inbound_call_active:
        emergency.pipeline_status = "awaiting_call_complete"
        emergency.call_wait_deadline = datetime.now(timezone.utc) + timedelta(seconds=INBOUND_CALL_MAX_WAIT_SECONDS)
        db.commit()
        db.refresh(emergency)
        await manager.broadcast({
            "type": "dispatch_update",
            "emergency_id": emergency.id,
            "dispatch_status": "awaiting_call_complete",
            "rankings_available": len(rankings),
            "message": "Inbound call in progress — dispatch deferred until call ends",
        })
        logger.info("Emergency %d: inbound call live — dispatch deferred until call ends (wait=%ds)",
                    emergency.id, INBOUND_CALL_MAX_WAIT_SECONDS)
        return {"status": "awaiting_call_complete", "message": "Inbound call in progress"}

    covered = {kind for (kind,) in db.query(Station.type).join(DispatchRecord, DispatchRecord.station_id == Station.id).filter(DispatchRecord.emergency_id == emergency.id, DispatchRecord.status == DispatchStatus.acknowledged).all()}
    rankings = [candidate for candidate in rankings if candidate["station"].type not in covered]
    if not rankings:
        emergency.pipeline_status = "dispatched" if required_station_types(emergency.emergency_type) <= covered else "awaiting_service_selection"
        db.commit()
        return {"status": emergency.pipeline_status}
    # Persist one initial submission per required service. Separate worker
    # sessions submit them concurrently after this transaction commits.
    if len(required_station_types(emergency.emergency_type)) > 1:
        from app.core.phone import normalize_phone
        used_phones = set()
        selected_types = set()
        for candidate in rankings:
            station = candidate["station"]
            phone = normalize_phone(station.phone)
            if not phone or phone in used_phones or station.type in selected_types:
                continue
            selected_types.add(station.type)
            used_phones.add(phone)
            enqueue_job(db, f"initial-dispatch:{emergency.id}:{station.type}", "initial_dispatch",
                        emergency.id, {"station_id": station.id, "service_type": station.type})
        missing = required_station_types(emergency.emergency_type) - selected_types - covered
        emergency.pipeline_status = "needs_review" if missing else "dispatch_planned"
        audit(db, emergency.id, "dispatch_plan", "needs_review" if missing else "queued")
        db.commit()
        return {"status": emergency.pipeline_status, "services": sorted(selected_types),
                "unavailable_services": sorted(missing)}

    top = rankings[0]
    result = await execute_dispatch(db, emergency.id, top["station"].id)
    if not result:
        logger.error("Auto-pipeline: dispatch failed for emergency %d to station %s", emergency.id, top["station"].name)
        emergency.pipeline_status = "dispatch_failed"
        db.commit()
        await manager.broadcast({"type": "dispatch_failed", "emergency_id": emergency.id})
        return {"status": "dispatch_failed", "message": "Dispatch execution failed"}

    # Log the selected station and route metrics without exposing contact details.
    _s = top["station"]
    logger.info(
        "=== DISPATCHED (call ended): emergency=%d | dispatch_record=%s | station_id=%s | %s (%s) | ETA=%.1f min | %.2f km ===",
        emergency.id,
        result.get("dispatch_id"),
        _s.id,
        _s.name,
        _s.type,
        top["eta_minutes"],
        top["distance_km"],
    )
    logger.info("Auto-pipeline submitted attempt for emergency %d to %s (ETA %s min)",
                emergency.id, top["station"].name, top["eta_minutes"])
    return result


async def dispatch_after_call_end(db: Session, emergency: Emergency) -> dict | None:
    """Release the inbound-call gate and auto-dispatch once the caller's call has ended.

    Called from the transcript-complete webhook and from the lost-webhook sweep.
    Idempotent: refuses to run if a dispatch is already pending or acknowledged."""
    was_active = emergency.inbound_call_active
    emergency.inbound_call_active = False
    emergency.call_wait_deadline = None
    if was_active and emergency.status.value == "pending" and not emergency.archived_at:
        schedule_post_call_dispatch(db, emergency)
        emergency.pipeline_status = "awaiting_gps_confirmation"
    db.commit()
    db.refresh(emergency)

    existing = (
        db.query(DispatchRecord)
        .filter(
            DispatchRecord.emergency_id == emergency.id,
            DispatchRecord.status.in_([DispatchStatus.pending_call, DispatchStatus.acknowledged]),
        )
        .first()
    )
    if existing:
        logger.info("Emergency %d already has active dispatch %d — skipping call-end trigger", emergency.id, existing.id)
        return {"status": "already_dispatched"}

    if _waiting_for_gps(db, emergency.id):
        return {"status": "awaiting_gps_confirmation"}

    if emergency.latitude is None or emergency.longitude is None:
        logger.info("Emergency %d has no coordinates yet — waiting for location before dispatch", emergency.id)
        return {"status": "awaiting_location"}

    logger.info("Inbound call ended for emergency %d — auto-dispatching to top station", emergency.id)
    return await auto_run_full_pipeline(db, emergency)


async def run_ranking_pipeline(db: Session, emergency: Emergency) -> list[dict]:
    """Run station ranking after validation passes.
    Gets matching-type stations, computes routes concurrently, sorts by ETA, returns top 5."""
    if not emergency.latitude or not emergency.longitude:
        logger.warning("Emergency %d has no coordinates — cannot run ranking", emergency.id)
        return []

    rankings = await rank_stations(
        db,
        emergency.latitude,
        emergency.longitude,
        emergency.emergency_type,
        limit=5,
    )


    logger.info("Emergency %d ranked: %d stations found", emergency.id, len(rankings))
    return rankings


async def execute_dispatch(
    db: Session,
    emergency_id: int,
    station_id: int,
    message_service: Optional[MessageService] = None,
    idempotency_key: str | None = None,
    initial_service: bool = False,
) -> dict | None:
    """Execute dispatch when dispatcher confirms.
    Creates DispatchRecord, updates emergency status, triggers outbound call.
    No auto-escalation: if the station does not ACK, the record parks for
    manual operator redispatch."""
    ms = message_service or _default_message_service

    emergency = (
        db.query(Emergency)
        .filter(Emergency.id == emergency_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not emergency:
        logger.error("Emergency %d not found for dispatch", emergency_id)
        return None

    if _waiting_for_gps(db, emergency_id):
        return {"status": "awaiting_gps_confirmation", "dispatch_id": 0,
                "message": "The caller's GPS confirmation window is still open"}

    station = db.query(Station).filter(Station.id == station_id).first()
    if not station:
        logger.error("Station %d not found for dispatch", station_id)
        return None

    if emergency.status.value == "resolved" or emergency.archived_at is not None:
        return None

    if emergency.inbound_call_active:
        logger.warning("Dispatch blocked while inbound caller remains active for emergency %d", emergency_id)
        return None

    command_key = f"dispatch:{emergency_id}:{idempotency_key}" if idempotency_key else f"legacy:{emergency_id}:{station_id}"
    previous_command = db.query(DispatchRecord).filter(DispatchRecord.command_key == command_key).first()
    if previous_command:
        if previous_command.station_id != station_id:
            return {"status": "idempotency_conflict", "dispatch_id": previous_command.id, "message": "Dispatch command identity is already bound to another station"}
        return {
            "dispatch_id": previous_command.id,
            "emergency_id": emergency_id,
            "station_id": previous_command.station_id,
            "status": "submission_uncertain" if previous_command.submission_state == "uncertain" else "already_pending" if previous_command.status == DispatchStatus.pending_call else previous_command.status.value,
            "message": "Existing dispatch command; deliberate redispatch requires a new idempotency key",
        }

    pending = db.query(DispatchRecord).filter(
        DispatchRecord.emergency_id == emergency_id,
        DispatchRecord.status == DispatchStatus.pending_call,
    )
    if initial_service:
        # Old attempts without a service type still block new submissions.
        from sqlalchemy import or_
        pending = pending.filter(or_(DispatchRecord.service_type == station.type,
                                     DispatchRecord.service_type.is_(None)))
        prior = db.query(DispatchRecord).filter(
            DispatchRecord.emergency_id == emergency_id,
            DispatchRecord.service_type == station.type,
        ).first()
        if prior:
            return _recorded_dispatch_result(prior)
    active_attempt = pending.order_by(DispatchRecord.created_at.desc()).first()
    if active_attempt:
        logger.warning(
            "Duplicate dispatch request ignored for emergency %d; attempt %d is still pending",
            emergency_id,
            active_attempt.id,
        )
        return {
            "dispatch_id": active_attempt.id,
            "emergency_id": emergency_id,
            "station_id": active_attempt.station_id,
            "status": "submission_uncertain" if active_attempt.call_status == "submission_uncertain" else "already_pending",
            "message": "Provider acceptance requires reconciliation before redispatch" if active_attempt.call_status == "submission_uncertain" else "A dispatch attempt is already awaiting a station response",
        }

    from app.services.sms_service import _normalize_phone
    if not station.phone or not _normalize_phone(station.phone):
        return {"status": "ineligible_station", "message": "Station has no valid telephone contact", "dispatch_id": 0}
    if initial_service:
        # Distinct services can share a phone number. Avoid ringing the same
        # recipient twice for this incident, including after a worker restart.
        other_stations = db.query(Station).join(DispatchRecord, DispatchRecord.station_id == Station.id).filter(
            DispatchRecord.emergency_id == emergency_id,
            DispatchRecord.status.in_([DispatchStatus.pending_call, DispatchStatus.acknowledged]),
        ).all()
        if any(_normalize_phone(other.phone) == _normalize_phone(station.phone) for other in other_stations):
            audit(db, emergency_id, "dispatch_phone_conflict", "needs_review")
            emergency.pipeline_status = "needs_review"
            db.commit()
            return {"status": "needs_review", "message": "Station contact already has an active attempt"}
    required = required_station_types(emergency.emergency_type)
    if station.type not in required:
        return {"status": "ineligible_station", "message": "Station does not cover a required service", "dispatch_id": 0}
    already_covered = db.query(DispatchRecord).join(Station, DispatchRecord.station_id == Station.id).filter(DispatchRecord.emergency_id == emergency_id, Station.type == station.type, DispatchRecord.status == DispatchStatus.acknowledged).first()
    if already_covered:
        return {"status": "already_acknowledged", "message": "Required service already acknowledged", "dispatch_id": already_covered.id}
    ack_token = secrets.token_urlsafe(32)
    if service_review_pending(db, emergency_id):
        # Only this explicit dispatch command resumes the service plan. A
        # delayed pipeline job is never authority to place the additional call.
        audit(db, emergency_id, "service_review_resumed", "operator_dispatch")

    # Persist the attempt and incident linkage in one transaction before calling
    # the provider. The emergency row lock serializes competing claims in MySQL.
    record = DispatchRecord(
        emergency_id=emergency_id,
        station_id=station_id,
        status=DispatchStatus.pending_call,
        dispatched_at=datetime.now(timezone.utc),
        submission_state="submitting",
        call_status="submitting",
        service_type=station.type,
        command_key=command_key,
        active_claim=f"{emergency_id}:{station.type}" if initial_service else str(emergency_id),
        capability_hash=hashlib.sha256(ack_token.encode()).hexdigest(),
        ack_deadline=datetime.now(timezone.utc) + timedelta(seconds=360),
    )
    db.add(record)
    db.flush()

    # Update emergency status — stays "pending" until station ACKs
    if emergency.status.value == "pending":
        emergency.pipeline_status = "pending_ack"
    emergency.dispatch_record_id = record.id
    record.payload_json = json.dumps(build_incident_dict(emergency, record, station), separators=(",", ":"))
    audit(db, emergency_id, "dispatch_claimed", "submitting", record.id)
    db.commit()
    db.refresh(record)
    db.refresh(emergency)

    # Send dispatch notification via message service
    incident = build_incident_dict(emergency, record, station)
    incident["ack_token"] = ack_token
    call_id = None
    call_error = None

    if station.phone:
        try:
            call_id = await ms.send_dispatch(station.phone, incident)
            logger.info(
                "Dispatch call placed: emergency=%d, station=%s, call_id_present=%s",
                emergency_id, station.name, bool(call_id),
            )
        except DispatchSubmissionUncertain:
            _refresh_attempt_after_provider(db, emergency, record)
            if record.status != DispatchStatus.pending_call:
                return _recorded_dispatch_result(record)
            # Keep the active attempt claimed across restart. Neither a new
            # call nor fallback notification is safe until acceptance is known.
            record.submission_state = "uncertain"
            record.call_status = "submission_uncertain"
            audit(db, emergency_id, "dispatch_submission", "uncertain", record.id)
            emergency.pipeline_status = "needs_review"
            db.commit()
            await manager.broadcast({
                "type": "dispatch_update",
                "emergency_id": emergency_id,
                "dispatch_record_id": record.id,
                "dispatch_status": "needs_review",
                "call_status": "submission_uncertain",
            })
            return {
                "dispatch_id": record.id,
                "emergency_id": emergency_id,
                "station_id": station_id,
                "status": "submission_uncertain",
                "message": "Provider may have accepted the call; reconciliation required before redispatch",
            }
        except DispatchCallError as e:
            _refresh_attempt_after_provider(db, emergency, record)
            if record.status != DispatchStatus.pending_call:
                return _recorded_dispatch_result(record)
            call_error = str(e)
            logger.error("Dispatch call failed for emergency=%d, station=%s", emergency_id, station.name)
            record.call_status = "call_error"
            record.submission_state = "rejected"
            record.status = DispatchStatus.dispatch_failed
            record.active_claim = None
            if emergency.status.value == "pending":
                emergency.pipeline_status = "awaiting_redispatch"
            audit(db, emergency_id, "dispatch_submission", "rejected", record.id)
            db.commit()
            sms_sent = await _send_dispatch_sms_fallback(db, station.phone, emergency, record)
            db.commit()
            await manager.broadcast({
                "type": "dispatch_update",
                "emergency_id": emergency_id,
                "dispatch_record_id": record.id,
                "dispatch_status": "call_error",
                "station_id": station_id,
                "station_name": station.name,
                "call_status": "call_error",
                "message": "Call placement failed; SMS fallback queued" if sms_sent
                else "Call placement failed — manual dispatch required",
            })

    # Store call_id and execution id on the dispatch record
    if call_error:
        return {"dispatch_id": record.id, "emergency_id": emergency_id,
                "station_id": station_id, "status": "call_error",
                "message": "Bolna call placement failed"}
    _refresh_attempt_after_provider(db, emergency, record)
    if record.status != DispatchStatus.pending_call:
        if call_id:
            record.call_id = record.call_id or call_id
            record.bolna_execution_id = record.bolna_execution_id or ms.get_execution_id(call_id) or call_id
            record.submission_state = "accepted"
            db.commit()
        return _recorded_dispatch_result(record)
    if not call_id and not call_error:
        record.submission_state = "uncertain"
        record.call_status = "submission_uncertain"
        emergency.pipeline_status = "needs_review"
        db.commit()
        return {"dispatch_id": record.id, "status": "submission_uncertain", "message": "Provider returned no verified call identity"}
    if call_id:
        record.submission_state = "accepted"
        record.call_status = "initiated"
        record.call_id = call_id
        record.bolna_execution_id = ms.get_execution_id(call_id) or call_id
        audit(db, emergency_id, "dispatch_submission", "accepted", record.id)
        db.commit()

    if call_error:
        return {
            "dispatch_id": record.id,
            "emergency_id": emergency_id,
            "station_id": station_id,
            "status": "call_error",
            "message": "Bolna call placement failed",
        }

    # Broadcast dispatch event
    await manager.broadcast({
        "type": "dispatch_update",
        "emergency_id": emergency_id,
        "dispatch_status": "pending_ack",
        "station_id": station_id,
        "station_name": station.name,
    })

    return {
        "dispatch_id": record.id,
        "emergency_id": emergency_id,
        "station_id": station_id,
        "status": "pending_call",
        "message": f"Dispatch initiated to {station.name}",
    }


def _refresh_attempt_after_provider(db: Session, emergency: Emergency, record: DispatchRecord) -> None:
    # A capability-bound callback may commit before POST /call returns. Reload
    # under the same lock order so delayed responses never undo its outcome.
    db.query(Emergency).filter(Emergency.id == emergency.id).populate_existing().with_for_update().one()
    db.query(DispatchRecord).filter(DispatchRecord.id == record.id).populate_existing().with_for_update().one()


def _recorded_dispatch_result(record: DispatchRecord) -> dict:
    return {"dispatch_id": record.id, "emergency_id": record.emergency_id,
            "station_id": record.station_id, "status": record.status.value,
            "message": "Persisted provider outcome already received"}


async def auto_trigger_dispatch_pipeline(db: Session, emergency: Emergency) -> None:
    """Called after emergency creation. Sends SMS with location link, starts pipeline."""
    # Send SMS with location capture link
    # (duplicate check runs later in run_validation_pipeline, after district check)
    if _waiting_for_gps(db, emergency.id):
        return

    # If coordinates already provided (e.g., from Bolna), run full auto pipeline
    if emergency.latitude is not None and emergency.longitude is not None:
        emergency.pipeline_status = "awaiting_validation"
        db.commit()
        db.refresh(emergency)
        await auto_run_full_pipeline(db, emergency)
    else:
        emergency.pipeline_status = "awaiting_location"
        db.commit()
        db.refresh(emergency)


async def resend_location_sms(db: Session, emergency: Emergency) -> bool:
    """Resend location SMS to the caller's phone. Used when caller_phone is corrected."""
    if not emergency.caller_phone:
        logger.warning("No caller_phone for emergency %d — cannot resend SMS", emergency.id)
        return False
    if emergency.latitude is not None and emergency.longitude is not None:
        logger.info("Emergency %d already has coordinates — skipping SMS resend", emergency.id)
        return False
    contact_hash = hashlib.sha256(emergency.caller_phone.encode()).hexdigest()[:16]
    enqueue_job(db, f"location_sms:{emergency.id}:{contact_hash}", "location_sms", emergency.id)
    db.commit()
    return True



async def _run_call_wait_sweep_once() -> None:
    """Release emergencies stuck on the inbound-call gate past call_wait_deadline
    (transcript-complete webhook lost). Fail-open — never delay an emergency."""
    from app.core.database import SessionLocal

    try:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            stuck = (
                db.query(Emergency)
                .filter(
                    Emergency.inbound_call_active.is_(True),
                    Emergency.call_wait_deadline.isnot(None),
                    Emergency.call_wait_deadline < now,
                )
                .all()
            )
            for emergency in stuck:
                logger.warning("Lost transcript-complete webhook for emergency %d — releasing dispatch gate", emergency.id)
                try:
                    await dispatch_after_call_end(db, emergency)
                except Exception as e:
                    logger.error("Call-wait release failed for emergency %d (%s)", emergency.id, type(e).__name__)
        finally:
            db.close()
    except Exception as e:
        logger.error("Call-wait sweep error (%s)", type(e).__name__)


STUCK_PIPELINE_RETRY_SECONDS = 120


async def _recover_dispatches_once(session_factory=None, message_service=None) -> None:
    """Resume monitoring persisted attempts, never replay a submission."""
    from app.core.database import SessionLocal
    factory = session_factory or SessionLocal
    ms = message_service or _default_message_service
    with factory() as db:
        ids = [row.id for row in db.query(DispatchRecord).filter(DispatchRecord.status == DispatchStatus.pending_call).limit(100).all()]
    semaphore = asyncio.Semaphore(8)
    async def reconcile_one(attempt_id: int) -> None:
        async with semaphore:
            await _reconcile_one_attempt(factory, ms, attempt_id)
    await asyncio.gather(*(reconcile_one(attempt_id) for attempt_id in ids))


async def _reconcile_one_attempt(factory, ms, attempt_id: int) -> None:
    import httpx
    from app.services.message_service import TERMINAL_STATUSES, NO_ACK_GRACE_SECONDS
    with factory() as db:
        initial = db.get(DispatchRecord, attempt_id)
        if not initial:
            return
        execution_id = initial.bolna_execution_id or initial.call_id
        provider_status = initial.call_status if initial.call_status in TERMINAL_STATUSES else None
        if provider_status is None and execution_id and isinstance(ms, BolnaMessageService) and ms.api_token:
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.get(f"https://api.bolna.ai/executions/{execution_id}", headers={"Authorization": f"Bearer {ms.api_token}"}, timeout=10)
                if response.is_success:
                    body = response.json()
                    provider_status = str(body.get("call_status") or body.get("status") or "unknown").lower()
                age = (datetime.now(timezone.utc).replace(tzinfo=None) - initial.created_at.replace(tzinfo=None)).total_seconds()
                if provider_status not in TERMINAL_STATUSES and (
                    (provider_status in {"queued", "initiated", "ringing"} and age > 30) or age > 300
                ):
                    # Stop acceptance is not proof of a terminal call. Poll
                    # until an actual terminal status before releasing claim.
                    stopped = await ms._stop_call(execution_id)
                    provider_status = "stop_requested" if stopped else "stop_uncertain"
            except Exception as exc:
                logger.warning("Execution reconciliation unavailable for attempt %d (%s)", attempt_id, type(exc).__name__)
        # Refresh after the network wait; lock order matches ACK and creation.
        emergency = db.query(Emergency).filter(Emergency.id == initial.emergency_id).populate_existing().with_for_update().first()
        record = db.query(DispatchRecord).filter(DispatchRecord.id == attempt_id).populate_existing().with_for_update().first()
        if not emergency or not record or record.status != DispatchStatus.pending_call:
            return
        previous_pipeline = emergency.pipeline_status
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        created = record.created_at.replace(tzinfo=None)
        if not execution_id and (now - created).total_seconds() > 45:
            record.submission_state = "uncertain"
            record.call_status = "submission_uncertain"
            emergency.pipeline_status = "needs_review"
        elif provider_status in TERMINAL_STATUSES:
            if record.call_status not in TERMINAL_STATUSES:
                record.call_status = provider_status
                record.ack_deadline = now + timedelta(seconds=NO_ACK_GRACE_SECONDS)
            elif record.ack_deadline and record.ack_deadline.replace(tzinfo=None) <= now:
                record.status = DispatchStatus.no_answer
                record.active_claim = None
                if emergency.status.value == "pending":
                    emergency.pipeline_status = "awaiting_redispatch"
                audit(db, emergency.id, "dispatch_terminal", provider_status, record.id)
        elif record.ack_deadline and record.ack_deadline.replace(tzinfo=None) <= now:
            # A deadline cannot prove the live call ended. Keep ownership
            # until provider evidence or explicit operator reconciliation.
            emergency.pipeline_status = "needs_review"
            record.call_status = "reconciliation_required"
        elif provider_status == "stop_uncertain":
            record.call_status = "stop_uncertain"
            emergency.pipeline_status = "needs_review"
        elif provider_status and provider_status != "unknown":
            record.call_status = provider_status
        if emergency.status.value == "resolved":
            emergency.pipeline_status = previous_pipeline
        db.commit()


async def _run_stuck_pipeline_sweep_once() -> None:
    """Recover emergencies left in 'validating' by a crash mid-pipeline.

    Matches the observed failure mode: validation committed ('validating'
    persisted) but ranking/dispatch never ran — no dispatch record, no
    dispatch_failed. Only touches emergencies whose inbound call has ended
    and that have been sitting in validating for a while."""
    from app.core.database import SessionLocal

    try:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(seconds=STUCK_PIPELINE_RETRY_SECONDS)
            no_active_record = ~db.query(DispatchRecord.id).filter(
                DispatchRecord.emergency_id == Emergency.id,
                DispatchRecord.status.in_([DispatchStatus.pending_call, DispatchStatus.acknowledged]),
            ).exists()
            stuck = (
                db.query(Emergency)
                .filter(
                    Emergency.pipeline_status == "validating",
                    Emergency.inbound_call_active.is_(False),
                    Emergency.created_at < cutoff,
                    no_active_record,
                )
                .all()
            )
            for emergency in stuck:
                logger.warning("Stuck emergency %d in 'validating' — retrying auto-dispatch", emergency.id)
                try:
                    recovered = await dispatch_after_call_end(db, emergency)
                    if recovered and recovered.get("status") == "awaiting_location":
                        # Coords never arrived — move to the accurate state instead
                        # of leaving it stuck in 'validating' forever.
                        emergency.pipeline_status = "awaiting_location"
                        db.commit()
                        logger.info("Stuck emergency %d moved to awaiting_location", emergency.id)
                except Exception as e:
                    logger.error("Stuck-pipeline retry failed for emergency %d (%s)", emergency.id, type(e).__name__)
        finally:
            db.close()
    except Exception as e:
        logger.error("Stuck-pipeline sweep error (%s)", type(e).__name__)


def start_background_sweeps() -> asyncio.Task:
    """Start the background sweep loop (immediate first pass, then periodic).
    Handles inbound-call gate release and stuck-pipeline recovery. There is
    no auto-escalation: unanswered dispatches park for manual redispatch."""

    async def periodic(operation):
        while True:
            try:
                await operation()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Recovery lane failed (%s)", type(exc).__name__)
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

    async def _sweep_loop():
        from app.services.workflow_service import run_workflow_jobs_once
        # Independent lanes keep a slow geocoder/call from holding every call
        # deadline hostage. Durable DB claims still own side effects.
        await asyncio.gather(
            periodic(run_workflow_jobs_once), periodic(_recover_dispatches_once),
            periodic(_run_call_wait_sweep_once), periodic(_run_stuck_pipeline_sweep_once),
        )

    task = asyncio.create_task(_sweep_loop())
    logger.info("Background sweeps started (interval=%ds)", SWEEP_INTERVAL_SECONDS)
    return task
