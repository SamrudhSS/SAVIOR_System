"""Offline-by-default test execution: no external provider transport is allowed."""
import os
import socket
import pytest

# Set before test modules import runtime configuration or .env.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["SAVIOR_RUNTIME_MODE"] = "test"
os.environ["OPERATOR_API_TOKEN"] = "test-secret"
os.environ["BOLNA_WEBHOOK_SECRET"] = "test-secret"
os.environ["LOCATION_TOKEN_SECRET"] = "test-location-secret"
os.environ["BOLNA_API_TOKEN"] = "test-no-live-provider"
os.environ["BOLNA_API_KEY"] = "test-no-live-provider"
os.environ["BOLNA_API_Key"] = "test-no-live-provider"
os.environ["TWILIO_ACCOUNT_SID"] = ""
os.environ["TWILIO_AUTH_TOKEN"] = ""
os.environ["TWILIO_PHONE_NUMBER"] = ""

@pytest.fixture(autouse=True)
def deny_external_network(monkeypatch):
    original = socket.socket.connect
    def guarded_connect(sock, address):
        # Windows asyncio creates a loopback socket pair for its event loop.
        # Provider transports never use loopback. Runtime DB defaults above
        # isolate tests; integration DB setup must be explicit separately.
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "localhost", "::1"}:
            return original(sock, address)
        raise AssertionError("Automated tests cannot access external network transports; use a scripted provider fake")
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
