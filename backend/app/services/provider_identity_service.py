"""Read provider evidence before linking a telephony SID to an execution UUID."""
import uuid

import httpx

from app.core.config import BOLNA_API_TOKEN, BOLNA_AGENT_ID
from app.core.phone import normalize_phone


async def _verified_execution(body: dict) -> tuple[list[str], dict]:
    candidate = body.get("execution_id") or body.get("inbound_execution_id") or body.get("id")
    if not BOLNA_API_TOKEN or not BOLNA_AGENT_ID or not isinstance(candidate, str):
        return [], {}
    try:
        uuid.UUID(candidate)
    except ValueError:
        return [], {}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"https://api.bolna.ai/executions/{candidate}",
                                        headers={"Authorization": f"Bearer {BOLNA_API_TOKEN}"}, timeout=5)
        if not response.is_success:
            return [], {}
        evidence = response.json()
    except (httpx.RequestError, ValueError):
        return [], {}
    if not isinstance(evidence, dict) or evidence.get("id") != candidate or evidence.get("agent_id") != BOLNA_AGENT_ID:
        return [], {}
    telephony = evidence.get("telephony_data")
    sid = telephony.get("provider_call_id") if isinstance(telephony, dict) else None
    if not isinstance(sid, str) or not 1 <= len(sid) <= 255 or any(char in sid for char in ("/", "%", "{", " ")):
        return [], {}
    return list(dict.fromkeys([candidate, sid])), evidence


async def verified_inbound_aliases(body: dict) -> list[str]:
    aliases, _ = await _verified_execution(body)
    return aliases


async def verified_outbound_intake_start(body: dict) -> tuple[list[str], str | None]:
    aliases, evidence = await _verified_execution(body)
    telephony = evidence.get("telephony_data") or {}
    if not aliases or telephony.get("call_type") != "outbound":
        return [], None
    if evidence.get("status") not in {"initiated", "ringing", "in-progress"}:
        return [], None
    return aliases, normalize_phone(evidence.get("user_number") or telephony.get("to_number"))
