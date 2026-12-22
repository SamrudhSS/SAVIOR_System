import logging
import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from app.core.config import BOLNA_WEBHOOK_SECRET
from app.core.database import get_db
from app.core.websocket import manager
from app.schemas.dispatch import DispatchRequest, DispatchResponse, DispatchRecordOut, DispatchAttemptOut
from app.schemas.station import StationRankingOut
from app.services.dispatch_service import (
    run_ranking_pipeline,
    execute_dispatch,
    service_review_pending,
)
from app.services.emergency_service import get_emergency
from app.models.emergency import Emergency
from app.models.dispatch_record import DispatchRecord, DispatchStatus
from app.models.station import Station
from app.models.quarantined_webhook import QuarantinedWebhook
from app.services.provider_event_service import preserve_event
from app.services.workflow_service import audit
from app.services.station_service import required_station_types

logger = logging.getLogger("savior.dispatch.api")

router = APIRouter(tags=["Dispatch"])


class ReconcileDispatchBody(BaseModel):
    execution_id: str = Field(min_length=8, max_length=255, pattern=r"^[A-Za-z0-9_-]+$")


@router.post("/dispatch/{dispatch_id}/reconcile")
async def reconcile_dispatch(dispatch_id: int, body: ReconcileDispatchBody, db: Session = Depends(get_db)):
    """Attach independently verified provider evidence without redialing."""
    import httpx
    from app.core.config import BOLNA_API_TOKEN, BOLNA_DISPATCH_AGENT_ID
    if not BOLNA_API_TOKEN:
        raise HTTPException(status_code=503, detail="Provider reconciliation is unavailable")
    record = db.get(DispatchRecord, dispatch_id)
    if not record:
        raise HTTPException(status_code=404, detail="Dispatch attempt not found")
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"https://api.bolna.ai/executions/{body.execution_id}",
                headers={"Authorization": f"Bearer {BOLNA_API_TOKEN}"}, timeout=10,
            )
        response.raise_for_status()
        evidence = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Provider identity could not be verified") from exc
    if not isinstance(evidence, dict) or not isinstance(evidence.get("context_details"), dict):
        raise HTTPException(status_code=502, detail="Provider evidence has no usable correlation")
    context = evidence["context_details"].get("recipient_data") or {}
    if not isinstance(context, dict):
        raise HTTPException(status_code=502, detail="Provider evidence has no usable correlation")
    if str(context.get("dispatch_record_id")) != str(dispatch_id) or evidence.get("agent_id") != BOLNA_DISPATCH_AGENT_ID:
        raise HTTPException(status_code=409, detail="Provider execution does not belong to this attempt")
    emergency = db.query(Emergency).filter(Emergency.id == record.emergency_id).populate_existing().with_for_update().one()
    record = db.query(DispatchRecord).filter(DispatchRecord.id == dispatch_id).populate_existing().with_for_update().one()
    if record.status != DispatchStatus.pending_call:
        raise HTTPException(status_code=409, detail="Attempt is already terminal")
    if emergency.status.value == "resolved":
        raise HTTPException(status_code=409, detail="Incident is resolved")
    if record.bolna_execution_id and record.bolna_execution_id != body.execution_id:
        raise HTTPException(status_code=409, detail="Attempt already has a different execution identity")
    record.bolna_execution_id = body.execution_id
    record.call_id = record.call_id or body.execution_id
    record.submission_state = "accepted"
    record.call_status = str(evidence.get("call_status") or evidence.get("status") or "unknown")[:50]
    from app.services.message_service import TERMINAL_STATUSES, NO_ACK_GRACE_SECONDS
    if record.call_status in TERMINAL_STATUSES:
        record.ack_deadline = datetime.now(timezone.utc) + timedelta(seconds=NO_ACK_GRACE_SECONDS)
    # Reconciliation proves a call, not a verbal acknowledgment.
    if emergency.status.value == "pending":
        emergency.pipeline_status = "pending_ack"
    audit(db, emergency.id, "dispatch_reconciled", "provider_identity_verified", record.id)
    db.commit()
    return {"status": "reconciled", "dispatch_id": dispatch_id, "call_status": record.call_status}


@router.get("/emergencies/{emergency_id}/stations", response_model=list[StationRankingOut])
async def get_station_rankings(emergency_id: int, db: Session = Depends(get_db)):
    """Get ranked stations for an emergency. Runs ranking pipeline if not yet ranked."""
    emergency = get_emergency(db, emergency_id)
    if not emergency:
        raise HTTPException(status_code=404, detail="Emergency not found")

    rankings = await run_ranking_pipeline(db, emergency)

    # Convert to Pydantic response models
    result = []
    for r in rankings:
        station = r["station"]
        result.append(StationRankingOut(
            station=station,
            distance_km=r["distance_km"],
            eta_minutes=r["eta_minutes"],
            encoded_polyline=r["encoded_polyline"],
        ))
    return result


@router.post("/emergencies/{emergency_id}/dispatch", response_model=DispatchResponse)
async def confirm_dispatch(
    emergency_id: int,
    request: DispatchRequest,
    db: Session = Depends(get_db),
):
    """Dispatcher confirms dispatch to a specific station."""
    emergency = get_emergency(db, emergency_id)
    if not emergency:
        raise HTTPException(status_code=404, detail="Emergency not found")

    # Hard block: no manual dispatch while the inbound caller call is still live
    if emergency.inbound_call_active:
        raise HTTPException(
            status_code=423,
            detail="Caller is still on the line — dispatch is locked until the call ends",
        )

    if request.emergency_id != emergency_id:
        raise HTTPException(status_code=422, detail="Incident identity does not match request path")
    result = await execute_dispatch(db, emergency_id, request.station_id, idempotency_key=request.idempotency_key)
    if not result:
        raise HTTPException(status_code=400, detail="Dispatch failed")

    if result["status"] == "ineligible_station":
        raise HTTPException(status_code=422, detail=result["message"])
    if result["status"] == "awaiting_gps_confirmation":
        raise HTTPException(status_code=423, detail=result["message"])

    if result["status"] == "submission_uncertain":
        raise HTTPException(status_code=409, detail=result["message"])
    if result["status"] == "idempotency_conflict":
        raise HTTPException(status_code=409, detail=result["message"])

    if result["status"] == "call_error":
        raise HTTPException(
            status_code=502,
            detail="Call placement failed; inspect recorded SMS fallback outcome",
        )

    await manager.broadcast({
        "type": "dispatch_update",
        "emergency_id": emergency_id,
        "dispatch_status": result["status"],
        "station_id": request.station_id,
    })

    return DispatchResponse(
        status=result["status"],
        dispatch_id=result["dispatch_id"],
        message=result["message"],
    )


@router.get("/emergencies/{emergency_id}/dispatch/status")
async def get_dispatch_status(emergency_id: int, db: Session = Depends(get_db)):
    """Get current dispatch status for an emergency."""
    record = (
        db.query(DispatchRecord)
        .filter(DispatchRecord.emergency_id == emergency_id)
        .order_by(DispatchRecord.created_at.desc())
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="No dispatch record found for this emergency")

    output = DispatchRecordOut.model_validate(record)
    emergency = db.get(Emergency, emergency_id)
    required = required_station_types(emergency.emergency_type) if emergency else set()
    acknowledged = {station_type for (station_type,) in db.query(Station.type).join(DispatchRecord, DispatchRecord.station_id == Station.id).filter(DispatchRecord.emergency_id == emergency_id, DispatchRecord.status == DispatchStatus.acknowledged).all()}
    output.required_services = sorted(required)
    output.acknowledged_services = sorted(acknowledged)
    output.unmet_services = sorted(required - acknowledged)
    output.attempts = [DispatchAttemptOut.model_validate(attempt) for attempt in db.query(DispatchRecord)
                       .filter(DispatchRecord.emergency_id == emergency_id)
                       .order_by(DispatchRecord.id.desc()).all()]
    return output


@router.post("/dispatch/ack")
async def dispatch_ack_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Webhook endpoint for Bolna station ACK (D-31, D-32, D-33).
    Accepts raw dict to handle any Bolna webhook format."""
    # Never accept state-changing provider callbacks without a configured secret.
    if not BOLNA_WEBHOOK_SECRET:
        logger.error("ACK webhook rejected because BOLNA_WEBHOOK_SECRET is not configured")
        raise HTTPException(status_code=503, detail="Webhook authentication is not configured")

    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {BOLNA_WEBHOOK_SECRET}":
        logger.warning("ACK webhook rejected: authorization token mismatch")
        raise HTTPException(status_code=401, detail="Unauthorized")

    raw_body = await request.json()
    if not isinstance(raw_body, dict):
        raise HTTPException(status_code=422, detail="ACK payload must be a JSON object")

    call_data = raw_body.get("call_data")
    user_data = raw_body.get("user_data")
    metadata = raw_body.get("metadata")
    call_data = call_data if isinstance(call_data, dict) else {}
    user_data = user_data if isinstance(user_data, dict) else {}
    metadata = metadata if isinstance(metadata, dict) else {}

    # Bolna sends webhooks in varied formats — normalize field names
    dispatch_record_id = (
        raw_body.get("dispatch_record_id")
        or raw_body.get("dispatchId")
        or call_data.get("dispatch_record_id")
        or user_data.get("dispatch_record_id")
        or metadata.get("dispatch_record_id")
    )
    raw_call_id = raw_body.get("call_id") or raw_body.get("callId") or raw_body.get("id", "")
    call_id = raw_call_id[:255] if isinstance(raw_call_id, str) else ""
    emergency_id = raw_body.get("emergency_id") or user_data.get("emergency_id")
    raw_ack_status = (
        raw_body.get("ack_status")
        or raw_body.get("ackStatus")
        or raw_body.get("status")
        or raw_body.get("call_status")
        or call_data.get("ack_status")
        or user_data.get("ack_status")
        or ""
    )
    ack_status = raw_ack_status.strip().lower()[:80] if isinstance(raw_ack_status, str) else ""

    logger.info(
        "ACK webhook received: dispatch_record_id_present=%s, call_id_present=%s, status=%s",
        bool(dispatch_record_id), bool(call_id), ack_status if ack_status in {"acknowledged", "rejected", "needs_clarification", "no_answer", "declined", "failed"} else "unrecognized",
    )

    record = None
    try:
        did = int(dispatch_record_id)
        record = db.query(DispatchRecord).filter(DispatchRecord.id == did).first()
    except (ValueError, TypeError):
        pass

    if not record:
        # An emergency ID identifies an incident, not a particular attempt.
        # Never guess which call a delayed or malformed ACK belongs to.
        try:
            event_emergency_id = int(emergency_id) if emergency_id is not None else None
        except (ValueError, TypeError):
            event_emergency_id = None
        db.add(QuarantinedWebhook(
            event_type="station_ack",
            reason="No exact dispatch attempt matched",
            dispatch_record_id=str(dispatch_record_id)[:255] if dispatch_record_id is not None else None,
            call_id=str(call_id)[:255] if call_id else None,
            emergency_id=str(emergency_id)[:255] if emergency_id is not None else None,
            ack_status=str(ack_status)[:80] if ack_status else None,
        ))
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.error("Could not persist unmatched ACK for review (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Could not persist callback for review") from exc

        import asyncio as _asyncio
        _asyncio.create_task(manager.broadcast({
            "type": "unmatched_dispatch_ack",
            "emergency_id": event_emergency_id,
            "call_id": call_id,
            "ack_status": ack_status,
            "message": "ACK webhook received but no dispatch record matched — operator attention required",
        }))
        logger.error(
            "ACK webhook rejected: no exact dispatch attempt matched "
            "(dispatch_record_id_present=%s, call_id_present=%s)",
            bool(dispatch_record_id), bool(call_id),
        )
        return {"status": "unmatched", "reason": "No exact dispatch attempt matched"}

    # Lock in the same order as dispatch creation (emergency, then attempt).
    emergency = (
        db.query(Emergency)
        .filter(Emergency.id == record.emergency_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not emergency:
        logger.error("Matched dispatch attempt %d has no emergency row", record.id)
        return {"status": "unmatched", "reason": "Emergency for dispatch attempt not found"}

    record = (
        db.query(DispatchRecord)
        .filter(DispatchRecord.id == record.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not record:
        return {"status": "unmatched", "reason": "Dispatch attempt no longer exists"}

    supplied_token = raw_body.get("ack_token") or user_data.get("ack_token") or ""
    expected_ids = {value for value in (record.call_id, record.bolna_execution_id) if value}
    identity_ok = bool(call_id and call_id in expected_ids)
    capability_ok = (
        isinstance(supplied_token, str)
        and bool(record.capability_hash)
        and hmac.compare_digest(hashlib.sha256(supplied_token.encode()).hexdigest(), record.capability_hash)
    )
    contradictory = bool(call_id and expected_ids and call_id not in expected_ids)
    if contradictory or not (identity_ok or capability_ok):
        db.add(QuarantinedWebhook(
            event_type="station_ack", reason="Attempt identity or capability did not match",
            dispatch_record_id=str(record.id), call_id=call_id or None, ack_status=ack_status,
        ))
        db.commit()
        return {"status": "unmatched", "reason": "Attempt identity or capability did not match"}
    preserve_event(db, record.emergency_id, "station_ack", {
        "dispatch_record_id": record.id, "call_id": call_id, "ack_status": ack_status,
        "notes": str(raw_body.get("notes") or "")[:10000],
    })
    if emergency.status.value == "resolved":
        audit(db, record.emergency_id, "station_ack_late", "ignored_resolved", record.id)
        db.commit()
        return {"status": "ignored", "reason": "Incident is resolved"}

    # Derive station name server-side from the record — never trust the LLM for identity
    station = db.query(Station).filter(Station.id == record.station_id).first()
    station_name = station.name if station else ""

    # Race condition guard: only update if still pending_call
    if record.status.value != "pending_call":
        if ack_status in {"acknowledged", "rejected"} and ack_status != record.status.value:
            emergency.pipeline_status = "needs_review"
            audit(db, record.emergency_id, "station_ack_conflict", "needs_review", record.id)
        db.commit()
        logger.info("Dispatch %d already has status='%s' — ignoring webhook", dispatch_record_id, record.status.value)
        return {"status": "ignored", "reason": f"Already {record.status.value}"}

    if ack_status == "acknowledged":
        record.status = DispatchStatus.acknowledged
        record.submission_state = "accepted"
        record.call_status = "acknowledged"
        record.active_claim = None
        record.acknowledged_at = datetime.now(timezone.utc)
        if emergency.status.value == "pending":
            emergency.status = "dispatched"
        if service_review_pending(db, emergency.id):
            emergency.pipeline_status = "needs_review"
        else:
            emergency.pipeline_status = "dispatched"
        audit(db, emergency.id, "station_ack", "acknowledged", record.id, "provider")
        db.commit()

        import asyncio
        asyncio.create_task(manager.broadcast({
            "type": "dispatch_update",
            "emergency_id": record.emergency_id,
            "dispatch_status": "acknowledged",
            "station_id": record.station_id,
            "station_name": station_name,
        }))

        logger.info("Dispatch %d acknowledged by station %s", dispatch_record_id, station_name)
        return {"status": "acknowledged"}

    elif ack_status in ("rejected", "no_answer", "declined", "failed"):
        # Station did not take it — record the terminal outcome and park for
        # manual operator redispatch. No auto-escalation: the operator picks
        # the next station explicitly via POST /emergencies/{id}/dispatch.
        terminal = DispatchStatus.rejected if ack_status in ("rejected", "declined") else DispatchStatus.no_answer
        record.status = terminal
        record.submission_state = "accepted"
        record.active_claim = None
        if emergency.status.value == "pending":
            emergency.pipeline_status = "awaiting_redispatch"
        audit(db, emergency.id, "station_ack", terminal.value, record.id, "provider")
        db.commit()

        import asyncio
        asyncio.create_task(manager.broadcast({
            "type": "dispatch_update",
            "emergency_id": record.emergency_id,
            "dispatch_record_id": record.id,
            "dispatch_status": "awaiting_redispatch",
            "station_id": record.station_id,
            "station_name": station_name,
            "message": f"Station {terminal.value} — manual redispatch required",
        }))

        logger.info("Dispatch %d %s — parked for manual redispatch", record.id, terminal.value)
        return {
            "status": terminal.value,
            "reason": ack_status,
        }

    elif ack_status == "needs_clarification":
        # Details were unclear — the attempt ended without a usable answer.
        # Keep for manual operator review, no auto redispatch.
        record.status = DispatchStatus.no_answer
        record.submission_state = "accepted"
        record.active_claim = None
        if emergency.status.value == "pending":
            emergency.pipeline_status = "awaiting_redispatch"
        audit(db, emergency.id, "station_ack", "needs_clarification", record.id, "provider")
        db.commit()

        import asyncio
        asyncio.create_task(manager.broadcast({
            "type": "dispatch_update",
            "emergency_id": record.emergency_id,
            "dispatch_status": "awaiting_redispatch",
            "station_id": record.station_id,
            "station_name": station_name,
            "message": "Station requested clarification — manual review",
        }))

        logger.info("Dispatch %d awaiting redispatch (needs_clarification)", dispatch_record_id)
        return {"status": "awaiting_redispatch"}

    logger.info("Unknown ACK status for dispatch %d — ignoring", record.id)
    db.commit()
    return {"status": "unknown_ack_status", "ack_status": ack_status}
