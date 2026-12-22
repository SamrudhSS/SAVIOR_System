import logging
import re

from sqlalchemy.orm import Session

from app.models.emergency import Emergency
from app.models.transcript import TranscriptChunk
from app.schemas.transcript import TranscriptChunkCreate

logger = logging.getLogger("savior.transcript")

_chunk_buffer: dict[str, dict] = {}

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

_DANGER_KEYWORDS = [
    "fire", "petrol", "leakage", "gas", "smoke", "flood", "bleeding",
    "trapped", "collapsed", "unconscious", "electrical", "water logging",
]

_CRITICAL_KEYWORDS = [
    "critical", "unconscious", "not breathing", "severe bleeding",
    "broken bone", "serious", "heart attack",
]

_HIGH_KEYWORDS = ["bleeding", "broken", "fracture", "severe pain", "head injury", "heavy bleeding"]

_LOW_KEYWORDS = ["mild", "minor", "small", "not serious", "okay", "fine"]


def extract_emergency_intel(transcript: str) -> dict:
    """Rule-based fallback: extract structured intel from a raw transcript.

    Used when Bolna's extracted_data is absent or empty. Only scans CALLER
    lines (user:/caller:) for factual intel — assistant questions like
    "is there fire nearby?" must never become data. Returns found fields."""
    result: dict = {}
    text = str(transcript or "")

    # Caller lines only — the caller's actual statements
    caller_lines = []
    for ln in text.splitlines():
        stripped = ln.strip()
        if stripped.lower().startswith(("user:", "caller:", "victim:")):
            caller_lines.append(stripped.split(":", 1)[1].strip())
    user_text = "\n".join(caller_lines)
    user_low = user_text.lower()

    # Only explicit name introductions: "I am trapped/dying" is not a name.
    m = re.search(r"my name is ([A-Za-z][A-Za-z .'-]{1,40})", user_text, re.IGNORECASE)
    if m:
        name = m.group(1).strip().strip(" .,;!?")
        if name.lower() not in {"sir", "madam", "fine", "good", "okay"} and len(name) > 1:
            result["caller_name"] = name

    # Victims count — "I am the only person injured" → 1; "two people injured" → 2
    if re.search(r"(only person|only one|only me|i am the only)", user_low):
        result["victims"] = 1
    else:
        m = re.search(
            r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
            r"(?:people|persons|person|injured|victims|trapped|kids|children)",
            user_low,
        )
        if m:
            num_str = m.group(1).lower()
            result["victims"] = int(num_str) if num_str.isdigit() else _NUMBER_WORDS[num_str]

    # Landmark — "landmark is B.B. College" (tolerating fillers like "landmark is, uh, X"),
    # then "near X" / "next to X" / "opposite X" / "in front of X"
    m = re.search(
        r"landmark\s*is\s*[:,.\-]?\s*(?:uh\s*[:,.\-]?\s*)?"
        r"([A-Za-z0-9][A-Za-z0-9 .'&#-]{1,60})",
        user_text,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"(?:near|next to|beside|opposite|in front of)\s+"
            r"([A-Za-z0-9][A-Za-z0-9 .'&#-]{1,60})",
            user_text,
            re.IGNORECASE,
        )
    if m:
        landmark = m.group(1).strip().strip(" .,;!?")
        if len(landmark) >= 3:
            result["landmark"] = landmark

    # Immediate danger — keyword scan of CALLER lines only
    def mentioned(keyword: str) -> bool:
        for line in user_low.splitlines():
            if keyword in line and (keyword == "not breathing" or not re.search(
                r"\b(?:no|not|without)\s+(?:any\s+)?" + re.escape(keyword), line,
            )):
                return True
        return False

    dangers = [d for d in _DANGER_KEYWORDS if mentioned(d)]
    if dangers:
        result["immediate_danger"] = ", ".join(sorted(set(dangers)))

    detected_types = []
    for kind, keywords in {
        "Fire": ("fire", "burning", "smoke"),
        "Medical": ("injured", "injury", "bleeding", "heart attack", "broken", "can't breathe", "cannot breathe", "not breathing", "chest pain"),
        "Police": ("murder", "shooting", "gunshot", "police", "person who lit"),
        "Road Accident": ("road accident", "car accident", "vehicle crash"),
        "Natural Disaster": ("flood", "earthquake"),
    }.items():
        if any(mentioned(keyword) for keyword in keywords):
            detected_types.append(kind)
    if detected_types:
        result["emergency_type"] = ", ".join(detected_types)

    # Severity — caller lines only (assistant prompts contain suggestive words)
    if any(mentioned(k) for k in _CRITICAL_KEYWORDS):
        result["severity"] = "Critical"
    elif any(mentioned(k) for k in _HIGH_KEYWORDS):
        result["severity"] = "High"
    elif any(k in user_low for k in _LOW_KEYWORDS):
        result["severity"] = "Low"
    elif re.search(r"pain|injur|hurt", user_low):
        result["severity"] = "Medium"

    # Spoken summary — last assistant turn containing "to summarize"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.lower().startswith(("assistant:", "agent:", "ai:")):
            body = ln.split(":", 1)[1].strip() if ":" in ln else ln
            m = re.search(r"to summarize\s*:?\s*(.+)", body, re.IGNORECASE)
            if m:
                result["summary"] = m.group(1).strip()
            break

    if result:
        logger.info("Transcript intel extraction found: %s", sorted(result.keys()))
    return result


def apply_transcript_intel(record: Emergency, intel: dict) -> bool:
    """Fill empty fields on an emergency from extracted intel.
    victims is only overwritten when current value is None or 0 (false zero)."""
    changed = False
    if "caller_name" in intel and (not record.caller_name or record.caller_name == "Unknown"):
        record.caller_name = intel["caller_name"]
        changed = True
    if "victims" in intel and (record.victims is None or record.victims == 0):
        record.victims = intel["victims"]
        changed = True
    if "landmark" in intel and not record.landmark:
        record.landmark = intel["landmark"]
        changed = True
    if "immediate_danger" in intel and intel["immediate_danger"] not in (record.immediate_danger or ""):
        previous = record.immediate_danger or ""
        record.immediate_danger = (previous + "; " + intel["immediate_danger"]).strip("; ")[:255]
        changed = True
    categories = [value.strip() for value in (record.emergency_type or "").split(",")]
    if not any(value.casefold() not in {"", "unknown", "other"} for value in categories):
        if "emergency_type" in intel:
            record.emergency_type = intel["emergency_type"][:100]
            changed = True
    if "severity" in intel and not record.severity:
        record.severity = intel["severity"]
        changed = True
    if "summary" in intel and not record.summary:
        record.summary = intel["summary"]
        changed = True
    if "summary" in intel and not record.description:
        record.description = intel["summary"]
        changed = True
    return changed


def buffer_chunk(call_id: str, chunk_text: str, is_final: bool = False, speaker: str = ""):
    _chunk_buffer[call_id] = {
        "chunk_text": chunk_text,
        "is_final": is_final,
        "speaker": speaker,
    }
    logger.info("Buffered latest transcript snapshot (call_id_present=%s)", bool(call_id))


def flush_buffer(call_id: str, emergency_id: int, db: Session) -> list[dict]:
    snapshot = _chunk_buffer.pop(call_id, None)
    if not snapshot:
        return []
    store_chunk(db, TranscriptChunkCreate(
        emergency_id=emergency_id,
        chunk_text=snapshot["chunk_text"],
        is_final=snapshot["is_final"],
    ))
    logger.info("Flushed one transcript snapshot for emergency %s", emergency_id)
    return [snapshot]


def discard_buffer(call_id: str) -> None:
    _chunk_buffer.pop(call_id, None)


def store_chunk(db: Session, data: TranscriptChunkCreate) -> TranscriptChunk:
    chunk = TranscriptChunk(
        emergency_id=data.emergency_id,
        chunk_text=data.chunk_text,
        is_final=data.is_final,
    )
    db.add(chunk)
    db.commit()
    db.refresh(chunk)
    return chunk


def get_chunks(db: Session, emergency_id: int, limit: int = 500, offset: int = 0) -> list[TranscriptChunk]:
    return (
        db.query(TranscriptChunk)
        .filter(TranscriptChunk.emergency_id == emergency_id)
        .order_by(TranscriptChunk.id.asc())
        .offset(offset).limit(limit).all()
    )


def complete_transcript(
    db: Session, emergency_id: int, full_text: str, summary: str | None = None
) -> Emergency | None:
    record = db.query(Emergency).filter(Emergency.id == emergency_id).first()
    if not record:
        return None
    record.full_transcript = full_text
    if summary:
        record.summary = summary
    db.commit()
    db.refresh(record)
    return record
