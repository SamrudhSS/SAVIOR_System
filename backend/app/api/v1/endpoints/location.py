import logging
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.websocket import manager
from app.services.emergency_service import get_emergency
from app.services.sms_service import verify_location_token
from app.models.emergency import Emergency
from app.models.intake import LocationObservation
from app.services.workflow_service import enqueue_job, audit

logger = logging.getLogger("savior.location.api")

router = APIRouter(tags=["Location"])

LOCATION_HTML_PATH = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "static", "location.html")
)


class LocationData(BaseModel):
    latitude: float = Field(..., ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(..., ge=-180, le=180, allow_inf_nan=False)
    accuracy_meters: float | None = Field(None, ge=0, le=100000, allow_inf_nan=False)


@router.get("/location/{emergency_id}", response_class=HTMLResponse)
async def get_location_page(emergency_id: int, db: Session = Depends(get_db)):
    """Serve standalone location capture HTML page with emergency_id injected."""
    emergency = get_emergency(db, emergency_id)
    if not emergency:
        raise HTTPException(status_code=404, detail="Emergency not found")
    if emergency.location_captured or emergency.status.value == "resolved":
        raise HTTPException(status_code=409, detail="Location has already been submitted")

    if not os.path.exists(LOCATION_HTML_PATH):
        logger.error("Location HTML template not found at %s", LOCATION_HTML_PATH)
        raise HTTPException(status_code=500, detail="Location page template not found")

    with open(LOCATION_HTML_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    html = html.replace("{{EMERGENCY_ID}}", str(emergency_id))
    return HTMLResponse(content=html)


@router.post("/location/{emergency_id}")
async def receive_location(
    emergency_id: int,
    data: LocationData,
    x_location_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Receive captured location coordinates from browser Geolocation API.
    Auto-continues validation pipeline after location received (D-21)."""
    emergency = get_emergency(db, emergency_id)
    if not emergency:
        raise HTTPException(status_code=404, detail="Emergency not found")
    if not verify_location_token(emergency_id, x_location_token or ""):
        raise HTTPException(status_code=401, detail="Location link is invalid or expired")

    # Conditional update makes the capability single-use even for concurrent posts.
    result = db.execute(
        update(Emergency)
        .where(
            Emergency.id == emergency_id,
            Emergency.status != "resolved",
            or_(Emergency.location_captured.is_(False), Emergency.location_captured.is_(None)),
        )
        .values(latitude=data.latitude, longitude=data.longitude, location_captured=True,
                location_source="browser_gps", location_observed_at=datetime.now(timezone.utc),
                geocoded_place_name=None, geocoded_osm_type=None, geocoded_osm_key=None,
                geocoded_city=None, geocoded_state=None,
                revision=Emergency.revision + 1)
    )
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Location has already been submitted")
    db.add(LocationObservation(emergency_id=emergency_id, source="browser_gps",
                              latitude=data.latitude, longitude=data.longitude,
                              accuracy_meters=data.accuracy_meters))
    enqueue_job(db, f"gps:{emergency_id}", "pipeline", emergency_id)
    audit(db, emergency_id, "location_observed", "browser_gps")
    db.commit()
    db.refresh(emergency)

    # Broadcast location received
    await manager.broadcast({
        "type": "location_received",
        "emergency_id": emergency_id,
        "latitude": data.latitude,
        "longitude": data.longitude,
    })

    # Auto-continue full pipeline (validate → rank → dispatch)
    try:
        from app.services.dispatch_service import auto_run_full_pipeline
        result = await auto_run_full_pipeline(db, emergency)
        logger.info("Auto pipeline completed for emergency %d: %s", emergency_id, result.get("status"))
    except Exception as e:
        logger.error("Auto pipeline failed for emergency %d (%s)", emergency_id, type(e).__name__)

    return {
        "status": "success",
        "message": "Location received",
        "emergency_id": emergency_id,
    }
