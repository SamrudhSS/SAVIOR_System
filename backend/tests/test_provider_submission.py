import asyncio
import httpx
import pytest
from app.services.message_service import BolnaMessageService, DispatchCallError, DispatchSubmissionUncertain


def test_missing_live_credentials_never_simulate_acceptance():
    service = BolnaMessageService(api_token='test', agent_id='test')
    service.api_token = ''
    with pytest.raises(DispatchCallError):
        asyncio.run(service.send_dispatch('+910000000000', {}))
    assert service._ack_results == {}


def test_ambiguous_timeout_is_not_retried(monkeypatch):
    calls = []
    async def post(self, *args, **kwargs):
        calls.append(args)
        raise httpx.ReadTimeout('response lost after submission')
    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    service = BolnaMessageService(api_token='test', agent_id='test')
    with pytest.raises(DispatchSubmissionUncertain):
        asyncio.run(service._place_call({}, {}))
    assert len(calls) == 1


@pytest.mark.parametrize("result", [
    {"execution_id": "known-execution", "call_id": {"wrong": "shape"}},
    {"execution_id": "known-execution", "call_id": "x" * 256},
    {"execution_id": "../../agent/all"},
])
def test_malformed_provider_identity_stays_uncertain(monkeypatch, result):
    async def place(self, payload, headers):
        return result
    monkeypatch.setattr(BolnaMessageService, "_place_call", place)
    service = BolnaMessageService(api_token="test", agent_id="test")
    with pytest.raises(DispatchSubmissionUncertain):
        asyncio.run(service.send_dispatch("+919000000001", {"emergency_id": 1, "dispatch_record_id": 1}))
    assert service._execution_ids == {}


@pytest.mark.parametrize("phone,expected", [
    ("0836-2233540", "+918362233540"),
    ("(0836) 2233540", "+918362233540"),
    ("+918362233540", "+918362233540"),
])
def test_call_and_sms_share_canonical_station_phone_normalization(monkeypatch, phone, expected):
    from app.services.sms_service import _normalize_phone
    captured = []
    async def place(self, payload, headers):
        captured.append(payload)
        return {"execution_id": "test-execution"}
    monkeypatch.setattr(BolnaMessageService, "_place_call", place)
    service = BolnaMessageService(api_token="test", agent_id="test")
    asyncio.run(service.send_dispatch(phone, {}))
    assert captured[0]["recipient_phone_number"] == expected
    assert _normalize_phone(phone) == expected
