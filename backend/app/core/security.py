"""Attributable operator capabilities with development-token compatibility."""
import hmac
import json
from dataclasses import dataclass
from contextvars import ContextVar

from app.core import config

current_actor: ContextVar[str] = ContextVar("savior_actor", default="backend")


@dataclass(frozen=True)
class Operator:
    actor: str
    role: str


def authenticate_operator(token: str, legacy_token: str = "") -> Operator | None:
    try:
        identities = json.loads(config.OPERATOR_IDENTITIES)
    except (TypeError, ValueError):
        return None
    if not isinstance(identities, dict):
        return None
    for actor, identity in identities.items():
        if (isinstance(identity, dict) and identity.get("role") in {"viewer", "dispatcher", "admin"}
                and isinstance(identity.get("token"), str) and identity["token"]
                and hmac.compare_digest(token, identity["token"])):
            return Operator(str(actor)[:80], identity["role"])
    if config.RUNTIME_MODE != "production" and legacy_token and hmac.compare_digest(token, legacy_token):
        return Operator("development-operator", "admin")
    return None


def permits(operator: Operator, method: str, path: str) -> bool:
    if method in {"GET", "HEAD"}:
        return True
    if operator.role == "admin":
        return True
    if operator.role == "viewer":
        return False
    return (method in {"POST", "PATCH"}
            and path.startswith("/api/emergencies/")
            and (path.endswith("/dispatch") or path.endswith("/status")))
