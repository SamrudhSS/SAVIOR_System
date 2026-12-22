import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.emergency import Emergency
from app.models.intake import CallIdentity
from app.services import provider_identity_service as provider


@pytest.mark.parametrize("agent,expected", [("intake-fixture", True), ("wrong-agent", False)])
def test_alias_lookup_requires_exact_provider_agent(monkeypatch, agent, expected):
    execution = str(uuid.uuid4())
    monkeypatch.setattr(provider, "BOLNA_API_TOKEN", "fixture")
    monkeypatch.setattr(provider, "BOLNA_AGENT_ID", "intake-fixture")

    async def get(*args, **kwargs):
        return httpx.Response(200, json={"id": execution, "agent_id": agent,
                                        "telephony_data": {"provider_call_id": "telephony-fixture"}})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    aliases = asyncio.run(provider.verified_inbound_aliases({"id": execution}))
    assert bool(aliases) is expected
    if expected:
        assert aliases == [execution, "telephony-fixture"]


def test_provider_verified_sid_links_native_callback_without_phone_join(monkeypatch):
    from app.api.v1.endpoints import transcript
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    execution = str(uuid.uuid4())
    sid = "telephony-only-identity"

    class Delivery:
        async def json(self):
            return {"id": execution, "status": "completed", "transcript": "user: medical help"}

    async def verified(body):
        return [execution, sid]

    async def no_broadcast(message):
        pass

    monkeypatch.setattr(provider, "verified_inbound_aliases", verified)
    monkeypatch.setattr(transcript.manager, "broadcast", no_broadcast)
    with sessionmaker(bind=engine)() as db:
        emergency = Emergency(caller_name="Fixture", emergency_type="Medical", location="Unknown", bolna_call_id=sid, inbound_execution_id=sid)
        db.add(emergency)
        db.commit()
        response = asyncio.run(transcript.receive_complete(Delivery(), db))
        assert response["status"] == "success"
        assert db.get(CallIdentity, execution).emergency_id == emergency.id
        assert emergency.full_transcript == "user: medical help"
    engine.dispose()
