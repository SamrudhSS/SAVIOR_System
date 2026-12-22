import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./savior-development.db")

# Twilio
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER", "")

# Bolna
BOLNA_API_TOKEN = os.getenv("BOLNA_API_TOKEN") or os.getenv("BOLNA_API_KEY") or os.getenv("BOLNA_API_Key") or ""
BOLNA_AGENT_ID = os.getenv("BOLNA_AGENT_ID") or os.getenv("AGENT_ID") or ""
BOLNA_DISPATCH_AGENT_ID = os.getenv("BOLNA_DISPATCH_AGENT_ID", "")
BOLNA_WEBHOOK_SECRET = os.getenv("BOLNA_WEBHOOK_SECRET", "")
OPERATOR_API_TOKEN = os.getenv("OPERATOR_API_TOKEN", "")
LOCATION_TOKEN_SECRET = os.getenv("LOCATION_TOKEN_SECRET", "")
LOCATION_TOKEN_TTL_SECONDS = int(os.getenv("LOCATION_TOKEN_TTL_SECONDS", "300"))

# Max seconds to wait for the transcript-complete webhook after the inbound
# call should have ended before force-dispatching anyway (fail-open).
INBOUND_CALL_MAX_WAIT_SECONDS = int(os.getenv("INBOUND_CALL_MAX_WAIT_SECONDS", "180"))

# Base URL for SMS location links
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]

RUNTIME_MODE = os.getenv("SAVIOR_RUNTIME_MODE", "development")
BACKEND_WORKERS = int(os.getenv("WEB_CONCURRENCY", "1"))
MAX_REQUEST_BYTES = int(os.getenv("MAX_REQUEST_BYTES", "1048576"))
OPERATOR_IDENTITIES = os.getenv("OPERATOR_IDENTITIES") or "{}"


def validate_runtime() -> None:
    """Fail closed on unsupported topology and unsafe production settings."""
    import json
    from sqlalchemy.engine import make_url

    if BACKEND_WORKERS != 1:
        raise RuntimeError("SAVIOR requires exactly one backend worker")
    if RUNTIME_MODE not in {"development", "test", "production"}:
        raise RuntimeError("Invalid SAVIOR_RUNTIME_MODE")
    if RUNTIME_MODE != "production":
        return
    try:
        identities = json.loads(OPERATOR_IDENTITIES)
    except ValueError as exc:
        raise RuntimeError("Invalid operator identity configuration") from exc
    required = [BOLNA_WEBHOOK_SECRET, LOCATION_TOKEN_SECRET, BOLNA_API_TOKEN,
                BOLNA_AGENT_ID, BOLNA_DISPATCH_AGENT_ID]
    if any(len(value) < 16 for value in required) or not isinstance(identities, dict) or not identities:
        raise RuntimeError("Production credentials and operator identities must be configured")
    tokens = []
    for actor, identity in identities.items():
        if (not actor or not isinstance(identity, dict) or identity.get("role") not in {"viewer", "dispatcher", "admin"}
                or not isinstance(identity.get("token"), str) or len(identity["token"]) < 32):
            raise RuntimeError("Production operator identities require distinct strong tokens and explicit roles")
        tokens.append(identity["token"])
    if len(set(tokens + [BOLNA_WEBHOOK_SECRET, LOCATION_TOKEN_SECRET])) != len(tokens) + 2:
        raise RuntimeError("Production capabilities must use independent secrets")
    url = make_url(DATABASE_URL)
    if url.get_backend_name() != "mysql" or url.username in {None, "root"} or url.password in {None, "", "password"}:
        raise RuntimeError("Production requires a dedicated MySQL application account")
    if not BASE_URL.startswith("https://") or "*" in CORS_ALLOWED_ORIGINS:
        raise RuntimeError("Production requires HTTPS and explicit dashboard origins")
