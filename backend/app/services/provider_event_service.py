"""Immutable accepted evidence, committed with its domain transition."""
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.provider_event import ProviderEvent


def preserve_event(db: Session, emergency_id: int, event_type: str, body: dict,
                   previous_transcript: str | None = None) -> None:
    original = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(original.encode()) > 1_048_576:
        raise HTTPException(status_code=413, detail="Provider evidence exceeds storage bound")
    digest = hashlib.sha256(original.encode()).hexdigest()
    event_key = hashlib.sha256(f"{event_type}:{digest}".encode()).hexdigest()
    existing = db.query(ProviderEvent).filter(ProviderEvent.event_key == event_key).first()
    if existing:
        if existing.emergency_id != emergency_id:
            raise HTTPException(status_code=409, detail="Provider evidence already belongs to another incident")
        return
    payload = dict(body)
    if "ack_token" in payload:
        payload["ack_token"] = "[redacted capability]"
    if previous_transcript is not None:
        # Snapshot delivery need not create quadratic retained transcript bytes.
        snapshot = payload.pop("transcript_text", payload.pop("chunk_text", ""))
        payload["base_hash"] = hashlib.sha256(previous_transcript.encode()).hexdigest()
        if isinstance(snapshot, str) and snapshot.startswith(previous_transcript):
            payload["transcript_delta"] = snapshot[len(previous_transcript):]
        else:
            payload["replacement_transcript"] = snapshot
    db.add(ProviderEvent(event_key=event_key, emergency_id=emergency_id, event_type=event_type,
                         payload_hash=digest, payload_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)))
