import logging
import re
import time
from abc import ABC, abstractmethod

import httpx

from app.core.config import BOLNA_API_TOKEN, BOLNA_DISPATCH_AGENT_ID, BASE_URL

MAX_RING_SECONDS = 30
MAX_CALL_SECONDS = 300
POLL_INTERVAL = 5
# A timed-out POST may already have placed a real call. Never replay it
# without a verified provider idempotency contract.
CALL_ATTEMPTS = 1
NO_ACK_GRACE_SECONDS = 20
STUCK_STATUSES = {"queued", "initiated", "ringing"}
TERMINAL_STATUSES = {"completed", "completed_by_user", "finished", "failed", "ended", "call_failed", "busy", "no-answer", "no_answer", "canceled", "cancelled", "stopped"}

logger = logging.getLogger("savior.message")


class DispatchCallError(Exception):
    """Provider submission was definitely not accepted."""


class DispatchSubmissionUncertain(DispatchCallError):
    """The provider may have accepted the call; reconciliation is required."""


class MessageService(ABC):
    """Interface for sending dispatch notifications and collecting acknowledgments.

    Two implementations:
    - SimulatedMessageService: MVP/demo mode — ACK simulated by dispatcher click
    - BolnaMessageService: Production — real Bolna outbound agent integration
    """

    @abstractmethod
    async def send_dispatch(self, station_phone: str, incident: dict) -> str | None:
        """Send dispatch notification to a station.
        Returns a call_id (for tracking ACK) or None on failure.
        Raises DispatchCallError if call placement fails after retries."""
        ...

    @abstractmethod
    async def get_ack_status(self, call_id: str) -> str | None:
        """Check ACK status for a given call.
        Returns: 'acknowledged', 'rejected', 'no_answer', or None if unknown."""
        ...

    def get_execution_id(self, call_id: str) -> str | None:
        """Return the Bolna execution UUID for a placed call, if known."""
        return None


class SimulatedMessageService(MessageService):
    """MVP implementation — always succeeds for demo purposes.
    ACK is simulated by the dispatcher clicking 'Acknowledge' in the UI."""

    async def send_dispatch(self, station_phone: str, incident: dict) -> str | None:
        call_id = f"sim_call_{incident.get('emergency_id', 'unknown')}_{int(time.time())}"
        logger.info("Simulated dispatch for emergency %s", incident.get("emergency_id"))
        return call_id

    async def get_ack_status(self, call_id: str) -> str | None:
        return "acknowledged"  # Always succeeds for MVP demo


class BolnaMessageService(MessageService):
    """Production implementation — real Bolna outbound agent for station ACK calls.

    Architecture (dual-agent):
    - Inbound agent (existing): Collects emergency info from callers
    - Outbound agent (new): Places outbound calls to stations, reads incident details,
      collects verbal acknowledgment

    Flow:
    1. Backend marks dispatch as pending_call
    2. Backend calls Bolna POST /call with agent_id, phone, and incident details (user_data)
    3. Bolna makes outbound call, reads incident, asks for verbal ACK
    4. Station personnel responds (acknowledge / reject)
    5. Bolna sends webhook POST /api/dispatch/ack with ack_status
    6. Backend updates DispatchRecord; unanswered calls park for manual redispatch

    Submission is made once. Persisted dispatch reconciliation owns monitoring
    and recovery; neither missing credentials nor uncertain responses simulate ACK.
    """

    def __init__(
        self,
        api_token: str = "",
        agent_id: str = "",
        webhook_base: str = "",
    ):
        self.api_token = api_token or BOLNA_API_TOKEN
        self.agent_id = agent_id or BOLNA_DISPATCH_AGENT_ID
        self.webhook_base = webhook_base or BASE_URL
        self._ack_results: dict[str, str] = {}
        self._execution_ids: dict[str, str] = {}
        self._dispatch_record_ids: dict[str, int] = {}

    async def send_dispatch(self, station_phone: str, incident: dict) -> str | None:
        from app.services.sms_service import _normalize_phone
        normalized_phone = _normalize_phone(station_phone)
        if not normalized_phone:
            raise DispatchCallError("Station phone is not dialable")
        station_phone = normalized_phone

        if not self.api_token or not self.agent_id:
            raise DispatchCallError("Live dispatch credentials are not configured")

        # Real Bolna integration
        payload = {
            "agent_id": self.agent_id,
            "recipient_phone_number": station_phone,
            "user_data": {
                "emergency_id": incident.get("emergency_id"),
                "dispatch_record_id": incident.get("dispatch_record_id"),
                "ack_token": incident.get("ack_token", ""),
                "call_scope": f"Only Emergency {incident.get('emergency_id')} attempt {incident.get('dispatch_record_id')}",
                "incident_type": incident.get("emergency_type", ""),
                "location": incident.get("location", ""),
                "description": incident.get("description", ""),
                "severity": incident.get("severity", ""),
                "victims": incident.get("victims", ""),
                "caller_name": incident.get("caller_name", ""),
                "summary": incident.get("summary", ""),
                "station_name": incident.get("station_name", ""),
                "station_type": incident.get("station_type", ""),
            },
        }
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        try:
            result = await self._place_call(payload, headers)
            # Normalize identifiers: prefer the execution UUID (what Bolna sends
            # in webhooks and what /executions/{id} polling uses), so ACK webhooks
            # can match the record even when the /call response shape varies.
            execution_id = (
                result.get("execution_id")
                or result.get("id")
                or result.get("call_id")
            )
            if not isinstance(execution_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", execution_id):
                raise DispatchSubmissionUncertain("Provider acceptance is uncertain: missing call identity")
            call_id = result.get("call_id") or execution_id
            if not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", call_id):
                raise DispatchSubmissionUncertain("Provider acceptance is uncertain: malformed call identity")
            dispatch_record_id = incident.get("dispatch_record_id")
            logger.info(
                "Bolna outbound call placed: call_id_present=%s, execution_id_present=%s",
                bool(call_id), bool(execution_id),
            )

            self._execution_ids[call_id] = execution_id
            if dispatch_record_id:
                self._dispatch_record_ids[call_id] = int(dispatch_record_id)

            # Durable recovery sweeps resume monitoring from the persisted execution ID.

            return call_id
        except DispatchCallError as e:
            logger.error("Bolna outbound call failed after %d attempts (%s)", CALL_ATTEMPTS, type(e).__name__)
            raise

    async def _place_call(self, payload: dict, headers: dict) -> dict:
        """Submit once; classify definite rejection separately from uncertainty."""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post("https://api.bolna.ai/call", json=payload, headers=headers, timeout=30)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise DispatchCallError("Provider connection was not established") from exc
        except Exception as exc:
            raise DispatchSubmissionUncertain("Provider acceptance is unknown") from exc
        if response.status_code in {400, 401, 403, 404, 405, 422, 429}:
            raise DispatchCallError(f"Provider rejected submission (HTTP {response.status_code})")
        if not response.is_success:
            raise DispatchSubmissionUncertain("Provider acceptance is unknown")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected response shape")
            return data
        except ValueError as exc:
            raise DispatchSubmissionUncertain("Provider response could not establish acceptance") from exc

    async def get_ack_status(self, call_id: str) -> str | None:
        if call_id.startswith("sim_"):
            return "acknowledged"
        return self._ack_results.get(call_id)

    def get_execution_id(self, call_id: str) -> str | None:
        return self._execution_ids.get(call_id)

    async def _stop_call(self, execution_id: str) -> bool:
        """Force-stop a Bolna call that is stuck ringing/queued."""
        stop_url = f"https://api.bolna.ai/call/{execution_id}/stop"
        headers = {"Authorization": f"Bearer {self.api_token}"}
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(stop_url, headers=headers, timeout=10)
                if resp.is_success:
                    logger.info("Call %s stopped successfully", execution_id)
                    return True
                else:
                    logger.warning("Failed to stop call (%s)", resp.status_code)
        except Exception as e:
            logger.warning("Failed to stop call (%s)", type(e).__name__)
        return False
