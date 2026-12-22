import asyncio
import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from twilio.base.exceptions import TwilioRestException
from app.core.phone import normalize_phone

from app.core.config import (
    LOCATION_TOKEN_SECRET,
    LOCATION_TOKEN_TTL_SECONDS,
    TWILIO_ACCOUNT_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_PHONE_NUMBER,
)

logger = logging.getLogger("savior.sms")

LOCATION_SMS_TEMPLATE = (
    "SAVIOR Alert: Please share your location for emergency response.\n"
    "Click: {location_url}\n"
    "Link expires in 5 minutes."
)


def _normalize_phone(phone: str) -> str | None:
    return normalize_phone(phone)



async def send_sms(phone: str, message: str) -> bool:
    return (await send_sms_result(phone, message)).accepted


@dataclass(frozen=True)
class SmsResult:
    accepted: bool
    provider_id: str | None = None
    status: str = "not_sent"


async def send_sms_result(phone: str, message: str) -> SmsResult:
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_PHONE_NUMBER:
        logger.warning("Twilio credentials not set — SMS not sent")
        return SmsResult(False)

    to_phone = _normalize_phone(phone)
    if to_phone is None:
        return SmsResult(False)

    try:
        from twilio.rest import Client

        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

        msg = await asyncio.to_thread(
            client.messages.create,
            body=message,
            from_=TWILIO_PHONE_NUMBER,
            to=to_phone,
        )
        logger.info("SMS accepted by provider; delivery is not yet confirmed")
        return SmsResult(True, str(msg.sid), str(msg.status or "accepted"))
    except TwilioRestException as exc:
        logger.warning("Twilio SMS request failed (HTTP %s, provider code %s)", exc.status, exc.code)
        status = "provider_rejected" if 400 <= exc.status < 500 else "acceptance_unknown"
        return SmsResult(False, status=f"{status}:{exc.code}" if exc.code else status)
    except Exception as e:
        logger.error("Twilio SMS failed (%s)", type(e).__name__)
        return SmsResult(False, status="acceptance_unknown")


def create_location_token(emergency_id: int, issued_at: int | None = None) -> str:
    if not LOCATION_TOKEN_SECRET:
        raise RuntimeError("LOCATION_TOKEN_SECRET is not configured")
    timestamp = int(time.time()) if issued_at is None else issued_at
    message = f"{emergency_id}:{timestamp}".encode("utf-8")
    signature = hmac.new(LOCATION_TOKEN_SECRET.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{timestamp}.{signature}"


def verify_location_token(emergency_id: int, token: str, now: int | None = None) -> bool:
    if not LOCATION_TOKEN_SECRET:
        return False
    try:
        timestamp_text, signature = token.split(".", maxsplit=1)
        timestamp = int(timestamp_text)
    except (AttributeError, ValueError):
        return False

    current_time = int(time.time()) if now is None else now
    if timestamp > current_time or current_time - timestamp > LOCATION_TOKEN_TTL_SECONDS:
        return False

    expected = create_location_token(emergency_id, issued_at=timestamp).split(".", maxsplit=1)[1]
    return hmac.compare_digest(signature, expected)


def build_location_sms(phone: str, emergency_id: int, base_url: str) -> tuple[str, str]:
    token = create_location_token(emergency_id)
    location_url = f"{base_url}/api/location/{emergency_id}#token={token}"
    message = LOCATION_SMS_TEMPLATE.format(location_url=location_url)
    return phone, message
