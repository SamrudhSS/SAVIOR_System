import logging
import time
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.requests import ClientDisconnect
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field

from app.core.database import get_db
from app.core.websocket import manager
from app.schemas.emergency import EmergencyOut
from app.schemas.transcript import TranscriptChunkCreate, TranscriptChunkOut
from app.services.transcript_service import (
    store_chunk,
    get_chunks,
    discard_buffer,
    extract_emergency_intel,
    apply_transcript_intel,
)
from app.services.emergency_service import get_emergency
from app.models.quarantined_webhook import QuarantinedWebhook
from app.models.emergency import Emergency
from app.models.transcript import TranscriptChunk
from app.models.workflow import WorkflowJob
from app.services.intake_service import resolve_identity, bind_identities, assert_execution_identity, IdentityConflict
from app.services.workflow_service import audit, enqueue_job, schedule_post_call_dispatch
from app.services.provider_event_service import preserve_event

logger = logging.getLogger("savior.transcript")
router = APIRouter(tags=["Transcript"])

_active_sessions: dict[str, dict] = {}
_session_counter = 0
MAX_LIVE_SESSIONS = 1000
LIVE_SESSION_TTL_SECONDS = 900


def _prune_live_sessions() -> None:
    cutoff = time.time() - LIVE_SESSION_TTL_SECONDS
    for key, value in list(_active_sessions.items()):
        if value.get("updated_at", 0) < cutoff:
            _active_sessions.pop(key, None)
    overflow = max(0, len(_active_sessions) - MAX_LIVE_SESSIONS + 1)
    oldest = sorted(_active_sessions, key=lambda key: _active_sessions[key].get("updated_at", 0))
    for key in oldest[:overflow]:
        _active_sessions.pop(key, None)


def _validate_transcript(value: object, *, nonempty: bool = False) -> str:
    if value is None and not nonempty:
        return ""
    if (not isinstance(value, str) or (nonempty and not value.strip())
            or len(value.encode("utf-8")) > 60000 or value.count("\n") > 2000):
        raise HTTPException(status_code=422, detail="Transcript must be bounded text")
    return value


def _webhook_identity_candidates(body: dict) -> list[str]:
    """Return all provider identity fields that may identify one inbound call."""
    candidates = []
    for key in ("execution_id", "inbound_execution_id", "call_sid", "call_id", "id", "conversation_id"):
        value = body.get(key)
        if value is not None and value != "":
            if not isinstance(value, str) or len(value) > 255 or "%" in value or "{" in value:
                raise HTTPException(status_code=422, detail="A concrete provider identity is required")
            identity = value.strip()
            if not identity:
                continue
            if identity not in candidates:
                candidates.append(identity)
    return candidates


def _validate_execution_claims(db: Session, record: Emergency, body: dict) -> None:
    for key in ("execution_id", "inbound_execution_id", "call_sid"):
        assert_execution_identity(db, record, body.get(key))


def _extract_phone_value(body: dict, *keys: str) -> str | None:
    for key in keys:
        value = body.get(key)
        if not isinstance(value, str):
            continue
        value = re.sub(r"[\s()\-]", "", value)
        if re.fullmatch(r"\+[1-9]\d{7,14}", value):
            return value
    return None


def _preferred_caller_phone(body: dict) -> str | None:
    telephony = body.get("telephony_data")
    telephony = telephony if isinstance(telephony, dict) else {}
    direction = body.get("call_type") or body.get("direction") or telephony.get("call_type")
    if isinstance(direction, str) and direction.lower() == "inbound":
        # For inbound calls the dialed number belongs to SAVIOR, never the
        # victim. Provider direction determines the contact side explicitly.
        return (_extract_phone_value(body, "user_number", "from_phone_number", "from", "caller_phone")
                or _extract_phone_value(telephony, "from_number"))
    dialed = _extract_phone_value(
        body,
        "recipient_phone_number",
        "recipient_number",
        "dialed_number",
        "to",
        "destination_number",
        "destination",
    )
    if dialed:
        return dialed
    return (_extract_phone_value(body, "user_number", "caller_phone")
            or _extract_phone_value(telephony, "to_number"))


def clean_stale_sessions(body: dict) -> None:
    identities = set(_webhook_identity_candidates(body))
    for session_id, session in list(_active_sessions.items()):
        if session.get("call_id") in identities:
            _active_sessions.pop(session_id, None)


def _quarantine(db: Session, body: dict, reason: str, event_type: str = "transcript_complete") -> dict:
    # Payloads have the same access boundary as stored incident transcripts.
    # They are never logged or broadcast and remain available for audited replay.
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if len(payload.encode("utf-8")) > 1048576:
        raise HTTPException(status_code=422, detail="Provider evidence exceeds storage bound")
    digest = hashlib.sha256(payload.encode()).hexdigest()
    existing = db.query(QuarantinedWebhook).filter(QuarantinedWebhook.payload_hash == digest).first()
    if not existing:
        db.add(QuarantinedWebhook(event_type=event_type, reason=reason,
            call_id=str(body.get("id") or body.get("execution_id") or "")[:255],
            identity_fingerprint=hashlib.sha256("|".join(sorted(_webhook_identity_candidates(body))).encode()).hexdigest(),
            payload_json=payload, payload_hash=digest, review_status="pending"))
        db.commit()
    return {"status": "quarantined", "reason": reason}


@router.post("/transcript/chunk")
@router.post("/transcript_chunk")
async def receive_chunk(request: Request, db: Session = Depends(get_db)):
    try:
        body = await request.json()
    except ClientDisconnect:
        logger.warning("Client disconnected during chunk receive")
        return {"status": "acknowledged"}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Malformed provider JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Transcript chunk payload must be a JSON object")
    logger.info(
        "Bolna transcript chunk received: event_id_present=%s, call_id_present=%s, text_length=%d",
        bool(body.get("event_id") or body.get("id")),
        bool(body.get("call_id") or body.get("execution_id")),
        len(str(body.get("transcript", body.get("text", "")))),
    )

    transcript_text = body.get("transcript_text") or body.get("chunk_text") or ""
    speaker = body.get("speaker", body.get("role", ""))
    emergency_id = body.get("emergency_id")
    identities = _webhook_identity_candidates(body)
    bolna_call_id = identities[0] if identities else None

    _validate_transcript(transcript_text, nonempty=True)
    if not isinstance(speaker, str) or len(speaker) > 30:
        raise HTTPException(status_code=422, detail="Speaker must be bounded text")
    if "is_final" in body and not isinstance(body["is_final"], bool):
        raise HTTPException(status_code=422, detail="is_final must be boolean")
    if not identities:
        raise HTTPException(status_code=422, detail="Provider call identity is required")
    try:
        owner = resolve_identity(db, identities)
        if owner:
            _validate_execution_claims(db, owner, body)
    except IdentityConflict as exc:
        db.rollback()
        return _quarantine(db, body, str(exc), "transcript_chunk")
    if owner and owner.transcript_completed_at:
        return {"status": "ignored", "reason": "Final transcript already committed"}
    if owner and owner.full_transcript and owner.full_transcript.startswith(transcript_text) and len(transcript_text) < len(owner.full_transcript):
        return {"status": "ignored", "reason": "Older transcript snapshot"}

    if emergency_id is not None:
        try:
            emergency_id = int(emergency_id)
        except (ValueError, TypeError):
            logger.warning("Invalid emergency_id in chunk")
            return {"status": "acknowledged"}

        record = get_emergency(db, emergency_id)
        if not record:
            logger.warning("Emergency %s not found for chunk", emergency_id)
            return {"status": "acknowledged"}

        if not owner or owner.id != record.id:
            raise HTTPException(status_code=409, detail="Transcript identity does not own incident")

        preserve_event(db, record.id, "transcript_chunk", body, previous_transcript=record.full_transcript or "")
        record.full_transcript = transcript_text
        chunk = store_chunk(db, TranscriptChunkCreate(
            emergency_id=emergency_id,
            chunk_text=transcript_text,
            is_final=body.get("is_final", False),
        ))
        await manager.broadcast({
            "type": "transcript_chunk",
            "emergency_id": emergency_id,
            "chunk_text": transcript_text,
            "speaker": speaker,
            "is_final": body.get("is_final", False),
        })
        return chunk

    global _session_counter, _active_sessions
    _prune_live_sessions()
    if owner is None:
        from app.schemas.emergency import EmergencyCreate
        from app.services.emergency_service import create_emergency
        owner = await create_emergency(db, EmergencyCreate(
            inbound_execution_id=bolna_call_id, bolna_call_id=bolna_call_id,
            emergency_type=body.get("emergency_type_detected") or "Unknown",
            caller_phone=_preferred_caller_phone(body),
        ), background_geocode=True)
    bolna_call_id = owner.inbound_execution_id or owner.bolna_call_id or bolna_call_id
    existing = [key for key, value in _active_sessions.items() if value.get("call_id") == bolna_call_id]
    # A latest snapshot is durable before an acknowledged chunk response.
    preserve_event(db, owner.id, "transcript_snapshot", body, previous_transcript=owner.full_transcript or "")
    owner.full_transcript = transcript_text
    apply_transcript_intel(owner, extract_emergency_intel(transcript_text))
    owner.revision = (owner.revision or 0) + 1
    db.commit()

    if existing:
        session_id = existing[0]
        _active_sessions[session_id].update({
            "transcript_text": transcript_text,
            "speaker": speaker,
            "emergency_type": body.get("emergency_type_detected", _active_sessions[session_id].get("emergency_type", "")),
            "call_id": bolna_call_id or _active_sessions[session_id].get("call_id"),
            "updated_at": time.time(),
        })
    else:
        _session_counter += 1
        session_id = f"live-{_session_counter}"
        _active_sessions[session_id] = {
            "transcript_text": transcript_text,
            "speaker": speaker,
            "emergency_type": body.get("emergency_type_detected", ""),
            "call_id": bolna_call_id or "",
            "updated_at": time.time(),
        }

    await manager.broadcast({
        "type": "live_transcript",
        "session_id": session_id,
        "transcript_text": transcript_text,
        "speaker": speaker,
        "emergency_type_detected": _active_sessions[session_id]["emergency_type"],
    })
    logger.info("Live transcript session updated (%d chars, call_id_present=%s)", len(transcript_text), bool(bolna_call_id))

    if bolna_call_id:
        return {"status": "buffered", "message": "Transcript snapshot recorded", "session_id": session_id}
    return {"status": "live", "session_id": session_id}


async def _handle_outbound_intake_start(db: Session, body: dict) -> dict:
    from app.services.provider_identity_service import verified_outbound_intake_start
    from app.core.config import INBOUND_CALL_MAX_WAIT_SECONDS
    identities = _webhook_identity_candidates(body)
    try:
        known = resolve_identity(db, identities)
    except IdentityConflict:
        db.rollback()
        return _quarantine(db, body, "Conflicting outbound intake start identities", "intake_start")
    if known and (known.transcript_completed_at or known.location_captured or
                  db.query(WorkflowJob.id).filter_by(job_key=f"location_sms:{known.id}").first()):
        return {"status": "acknowledged"}
    db.rollback()
    aliases, phone = await verified_outbound_intake_start(body)
    if not aliases or not phone:
        return {"status": "acknowledged"}
    try:
        record = resolve_identity(db, aliases)
        if record is None:
            record = Emergency(
                caller_name="Unknown", caller_phone=phone, emergency_type="Unknown", location="",
                inbound_execution_id=aliases[0], bolna_call_id=aliases[-1],
                inbound_call_active=True, pipeline_status="awaiting_location",
                call_wait_deadline=datetime.now(timezone.utc) + timedelta(seconds=INBOUND_CALL_MAX_WAIT_SECONDS),
            )
            db.add(record)
            db.flush()
        if (record.archived_at or record.transcript_completed_at or record.status.value != "pending"
                or db.query(WorkflowJob.id).filter_by(job_key=f"location_sms:{record.id}").first()):
            db.rollback()
            return {"status": "acknowledged"}
        bind_identities(db, record, aliases)
        record.caller_phone = phone
        if not record.location_captured:
            enqueue_job(db, f"location_sms:{record.id}", "location_sms", record.id, {"verified_phone": phone})
        audit(db, record.id, "outbound_intake_started", "provider_verified")
        db.commit()
        return {"status": "acknowledged"}
    except IdentityConflict:
        db.rollback()
        return _quarantine(db, body, "Conflicting outbound intake start identities", "intake_start")
    except IntegrityError:
        db.rollback()
        record = resolve_identity(db, aliases)
        if record and db.query(WorkflowJob.id).filter_by(job_key=f"location_sms:{record.id}").first():
            return {"status": "acknowledged"}
        raise HTTPException(status_code=503, detail="Intake start could not be reconciled")


@router.post("/transcript/complete")
async def receive_complete(request: Request, db: Session = Depends(get_db)):
    try:
        body = await request.json()
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="Incomplete provider delivery")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Malformed provider JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Transcript completion payload must be a JSON object")
    if not isinstance(body.get("status"), str):
        raise HTTPException(status_code=422, detail="Provider status must be text")
    if body["status"] in {"initiated", "ringing", "in-progress"}:
        return await _handle_outbound_intake_start(db, body)
    if body.get("status") not in ("completed", "call-disconnected"):
        return {"status": "acknowledged"}
    transcript = body.get("transcript")
    _validate_transcript(transcript)
    identities = _webhook_identity_candidates(body)
    try:
        record = resolve_identity(db, identities)
        if record:
            _validate_execution_claims(db, record, body)
    except IdentityConflict as exc:
        db.rollback()
        return _quarantine(db, body, str(exc))
    if record is None:
        # Native tools expose a telephony SID, while the lifecycle callback
        # exposes an execution UUID. Only a backend-authenticated provider GET
        # may prove that alias; callback/model claims alone cannot bind it.
        db.rollback()
        from app.services.provider_identity_service import verified_inbound_aliases
        verified = await verified_inbound_aliases(body)
        try:
            if verified:
                record = resolve_identity(db, verified)
                if record:
                    bind_identities(db, record, verified)
                    _validate_execution_claims(db, record, body)
        except IdentityConflict as exc:
            db.rollback()
            return _quarantine(db, body, str(exc))
        if record is None:
            return _quarantine(db, body, "No unique exact inbound execution identity matched")

    duplicate = bool(record.transcript_completed_at and (not transcript or transcript == record.full_transcript))
    # Delivery IDs are not execution aliases. A callback may carry both a known
    # execution and a new event id, but that must not claim future call identity.
    try:
        known = [identity for identity in identities
                 if identity in {record.bolna_call_id, record.inbound_execution_id}]
        bind_identities(db, record, known)
        preserve_event(db, record.id, "transcript_terminal", body)
        if not duplicate:
            transcript_text = transcript or record.full_transcript or ""
            intel = extract_emergency_intel(transcript_text)
            apply_transcript_intel(record, intel)
            extracted = body.get("extracted_data")
            if isinstance(extracted, dict):
                general = extracted.get("General")
                summary = general.get("Call Summary") if isinstance(general, dict) else None
                if isinstance(summary, dict) and isinstance(summary.get("subjective"), str) and not record.summary:
                    record.summary = summary["subjective"][:10000]
            if transcript_text:
                record.full_transcript = transcript_text
                # Final snapshots supersede prior chunks atomically. A crash rolls
                # back the whole unit, and retry never mistakes partial work for done.
                db.query(TranscriptChunk).filter(TranscriptChunk.emergency_id == record.id).delete(synchronize_session=False)
                for line in transcript_text.splitlines():
                    if line.strip():
                        db.add(TranscriptChunk(emergency_id=record.id, chunk_text=line.strip(), is_final=True))
            phone = _preferred_caller_phone(body)
            if phone:
                record.caller_phone = phone[:20]
            record.inbound_call_active = False
            record.call_wait_deadline = None
            record.transcript_completed_at = datetime.now(timezone.utc)
            record.revision = (record.revision or 0) + 1
            if not record.inbound_execution_id:
                record.inbound_execution_id = identities[0]
            if not record.archived_at and record.status.value == "pending":
                schedule_post_call_dispatch(db, record)
                if not record.dispatch_record_id:
                    record.pipeline_status = "awaiting_gps_confirmation"
            audit(db, record.id, "transcript_complete", "persisted")
        db.commit()
    except IntegrityError as exc:
        # A concurrent duplicate may win alias/job uniqueness while this delivery
        # waits. Only acknowledge after reading its fully committed completion.
        db.rollback()
        record = resolve_identity(db, identities)
        if not record or not record.transcript_completed_at or (transcript and record.full_transcript != transcript):
            raise HTTPException(status_code=503, detail="Completion requires retry or reconciliation") from exc
        duplicate = True
    db.refresh(record)
    clean_stale_sessions(body)
    canonical_call_id = record.inbound_execution_id or record.bolna_call_id or identities[0]
    clean_stale_sessions({"id": canonical_call_id})
    for identity in identities:
        discard_buffer(identity)
    await manager.broadcast({"type": "transcript_complete", "emergency_id": record.id,
                             "call_id": canonical_call_id, "revision": record.revision})
    await manager.broadcast({"type": "transcript_resolved", "emergency_id": record.id,
                             "call_id": canonical_call_id, "full_transcript": record.full_transcript or "",
                             "summary": record.summary or "", "revision": record.revision})
    await manager.broadcast({"type": "new_emergency", "data": EmergencyOut.model_validate(record).model_dump(mode="json")})
    return {"status": "acknowledged" if duplicate else "success",
            "message": "Transcript already stored" if duplicate else "Transcript saved successfully.",
            "emergency_id": record.id}


@router.get("/transcript/live-sessions")
async def get_live_sessions():
    _prune_live_sessions()
    sessions = [
        {
            "session_id": sid,
            "transcript_text": s["transcript_text"],
            "speaker": s.get("speaker", ""),
            "emergency_type": s.get("emergency_type", ""),
            "call_id": s.get("call_id", ""),
            "updated_at": s.get("updated_at", 0),
        }
        for sid, s in _active_sessions.items()
    ]
    return {"sessions": sessions}


class QuarantineReplay(BaseModel):
    emergency_id: int = Field(..., gt=0)
    reason: str = Field(..., min_length=8, max_length=500)


@router.get("/transcript/quarantine")
def list_quarantined_events(db: Session = Depends(get_db)):
    # Operator-authenticated metadata only; victim transcript payloads must not
    # leak into the live dashboard or ordinary list responses.
    rows = db.query(QuarantinedWebhook).filter(
        QuarantinedWebhook.event_type == "transcript_complete",
        QuarantinedWebhook.review_status == "pending",
    ).order_by(QuarantinedWebhook.id).limit(100).all()
    return {"events": [{"id": row.id, "call_id": row.call_id, "reason": row.reason,
                        "payload_hash": row.payload_hash, "received_at": row.received_at}
                       for row in rows]}


@router.post("/transcript/quarantine/{event_id}/replay")
async def replay_quarantined_event(event_id: int, resolution: QuarantineReplay, db: Session = Depends(get_db), request: Request = None):
    row = db.query(QuarantinedWebhook).filter(QuarantinedWebhook.id == event_id).with_for_update().first()
    if not row or not row.payload_json or row.event_type != "transcript_complete":
        raise HTTPException(status_code=404, detail="Replayable event not found")
    if row.review_status == "replayed":
        return {"status": "already_replayed"}
    if hashlib.sha256(row.payload_json.encode()).hexdigest() != row.payload_hash:
        raise HTTPException(status_code=409, detail="Stored evidence hash mismatch")
    record = get_emergency(db, resolution.emergency_id)
    if not record:
        raise HTTPException(status_code=404, detail="Emergency not found")
    body = json.loads(row.payload_json)
    identities = _webhook_identity_candidates(body)
    if not identities:
        raise HTTPException(status_code=409, detail="Event has no provider identity")
    try:
        owner = resolve_identity(db, identities)
        if owner and owner.id != record.id:
            raise IdentityConflict("Event already belongs to another incident")
        bind_identities(db, record, identities)
    except IdentityConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    row.review_status = "replayed"
    # The reason is kept with protected evidence; log/audit output contains no
    # transcript. Explicit operator resolution is never heuristic auto-matching.
    row.review_reason = resolution.reason
    row.reviewed_at = datetime.now(timezone.utc)
    operator = getattr(getattr(request, "state", None), "operator", None)
    audit(db, record.id, "quarantine_replay", f"event:{row.id}", actor=operator.actor if operator else "operator")

    class StoredDelivery:
        async def json(self):
            return body

    return await receive_complete(StoredDelivery(), db)


@router.get("/transcript/{emergency_id}/chunks", response_model=list[TranscriptChunkOut])
def list_chunks(emergency_id: int, limit: int = Query(500, ge=1, le=2000),
                offset: int = Query(0, ge=0), db: Session = Depends(get_db)):
    record = get_emergency(db, emergency_id)
    if not record:
        raise HTTPException(status_code=404, detail="Emergency not found")
    return get_chunks(db, emergency_id, limit=limit, offset=offset)
