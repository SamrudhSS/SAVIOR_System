"""
Usage:
  1. Start backend:  python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
  2. Start ngrok:    ngrok http 8000
  3. Run this:       python tests/test_live_e2e.py [--base-url http://localhost:8000]
"""

import argparse
import json
import os
import sys
import time

import requests

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:8000")

TEST_CALLER = "+919876543210"

BOLNA_CHUNK_PAYLOAD = {
    "transcript_text": "Caller says there is a fire in the kitchen.",
    "speaker": "caller",
    "is_final": False,
    "call_id": "bolna-live-call-001",
}

EMERGENCY_PAYLOAD = {
    "caller_name": "Alice",
    "caller_phone": TEST_CALLER,
    "victim_name": "Bob",
    "emergency_type": "Fire",
    "severity": "High",
    "location": "123 Main Street, Mumbai",
    "landmark": "Near City Hospital",
    "victims": 2,
    "description": "Smoke coming from third floor kitchen",
    "immediate_danger": "Fire spreading, smoke inhalation risk",
}

COMPLETE_PAYLOAD = {
    "id": "bolna-live-call-001",
    "status": "completed",
    "user_number": TEST_CALLER,
    "transcript": "Caller: There is a fire in the kitchen.\nAgent: What is your location?\nCaller: 123 Main Street, Mumbai.",
    "extracted_data": {
        "General": {
            "Call Summary": {
                "subjective": "Fire at 123 Main Street, Mumbai with 2 victims."
            }
        }
    },
}


def check(description: str, func):
    print(f"  {description}...", end=" ")
    sys.stdout.flush()
    try:
        result = func()
        if result is not True:
            print(f"FAIL: expected True, got {result!r}")
            return False
        print("PASS")
        return True
    except Exception as e:
        print(f"FAIL: {e}")
        return False


def main():
    if os.environ.get("SAVIOR_ALLOW_LIVE_API_TESTS") != "I_UNDERSTAND_THIS_CAN_TRIGGER_REAL_CALLS":
        print("Live API checks are disabled. Use offline pytest fixtures; explicit live authorization is required.")
        return 2
    parser = argparse.ArgumentParser(description="E2E test for SAVIOR Bolna integration")
    parser.add_argument("--base-url", default=BASE_URL, help=f"Base URL (default: {BASE_URL})")
    parser.add_argument("--ngrok-url", help="Ngrok URL to test external endpoint")
    args = parser.parse_args()

    base = args.base_url
    ngrok = args.ngrok_url
    operator_token = os.environ.get("SAVIOR_OPERATOR_API_TOKEN")
    provider_token = os.environ.get("SAVIOR_BOLNA_WEBHOOK_SECRET")
    if not operator_token or not provider_token:
        print("Set SAVIOR_OPERATOR_API_TOKEN and SAVIOR_BOLNA_WEBHOOK_SECRET to run the API checks.")
        return 2
    http = requests.Session()
    http.headers["Authorization"] = f"Bearer {operator_token}"
    provider_http = requests.Session()
    provider_http.headers["Authorization"] = f"Bearer {provider_token}"
    passed = 0
    total = 0

    print(f"\nTesting against: {base}")
    if ngrok:
        print(f"External URL:    {ngrok}")
    print()

    def url(path):
        return f"{base}{path}"

    eid = None

    def post_and_check(path, payload, expected):
        session = provider_http if path in {
            "/api/emergency",
            "/api/transcript/chunk",
            "/api/transcript_chunk",
            "/api/transcript/complete",
        } else http
        response = session.post(url(path), json=payload, timeout=15)
        response.raise_for_status()
        body = response.json()
        if not expected(body):
            raise AssertionError(f"Unexpected response from {path}: {body}")
        return True

    total += 1
    if check("POST /api/emergency (simulate post_api_emergency)", lambda: post_and_check(
        "/api/emergency", EMERGENCY_PAYLOAD, lambda body: body.get("status") == "success"
    )):
        passed += 1

    total += 1
    if check("GET /api/emergencies (list all)", lambda: (
        (r := http.get(url("/api/emergencies"), timeout=15))
        and r.raise_for_status() is None
        and len(r.json()) >= 1
    )):
        passed += 1

    total += 1
    if check("POST /api/transcript_chunk with call_id (simulate send_transcript_chunk)", lambda: (
        (r := provider_http.post(url("/api/transcript_chunk"), timeout=15, json={
            "transcript_text": "Buffered chunk",
            "call_id": "bolna-live-call-001",
            "is_final": False,
        }))
        and r.raise_for_status() is None
        and r.json().get("status") == "buffered"
    )):
        passed += 1

    total += 1
    if check("POST /api/transcript_chunk with emergency_id", lambda: (
        (eid := http.get(url("/api/emergencies"), timeout=15).json()[0]["id"])
        and (r := provider_http.post(url("/api/transcript_chunk"), timeout=15, json={
            **BOLNA_CHUNK_PAYLOAD, "emergency_id": eid
        }))
        and r.raise_for_status() is None
        and r.json().get("emergency_id") == eid
    )):
        passed += 1

    total += 1
    if check("POST /api/transcript/complete (simulate Bolna webhook)", lambda: (
        (first := provider_http.post(url("/api/transcript/complete"), timeout=15, json=COMPLETE_PAYLOAD))
        and first.raise_for_status() is None
        and first.json().get("status") == "success"
        and (replay := provider_http.post(url("/api/transcript/complete"), timeout=15, json=COMPLETE_PAYLOAD))
        and replay.raise_for_status() is None
        and replay.json().get("message") == "Transcript already stored"
    )):
        passed += 1

    total += 1
    if check("GET /api/transcript/{id}/chunks (verify chunks stored)", lambda: (
        (eid := http.get(url("/api/emergencies"), timeout=15).json()[0]["id"])
        and len(http.get(url(f"/api/transcript/{eid}/chunks"), timeout=15).json()) >= 1
    )):
        passed += 1

    total += 1
    if check("GET /api/emergencies/{id} (verify full_transcript saved)", lambda: (
        (eid := http.get(url("/api/emergencies"), timeout=15).json()[0]["id"])
        and (r := http.get(url(f"/api/emergencies/{eid}"), timeout=15).json())
        and r.get("full_transcript") is not None
        and "There is a fire" in r["full_transcript"]
        and r.get("summary") is not None
    )):
        passed += 1

    total += 1
    if check("GET /api/emergencies/stats", lambda: (
        (r := http.get(url("/api/emergencies/stats"), timeout=15).json())
        and r.get("total_emergencies") >= 1
        and "Fire" in r.get("by_type", {})
    )):
        passed += 1

    total += 1
    if check("GET /api/emergencies/caller/{phone}", lambda: (
        len(http.get(url(f"/api/emergencies/caller/{TEST_CALLER}"), timeout=15).json()) >= 1
    )):
        passed += 1

    total += 1
    if check("PATCH /api/emergencies/{id}/status", lambda: (
        (eid := http.get(url("/api/emergencies"), timeout=15).json()[0]["id"])
        and (r := http.patch(url(f"/api/emergencies/{eid}/status"), timeout=15, json={"status": "dispatched"}))
        and r.raise_for_status() is None
        and r.json().get("status") == "dispatched"
    )):
        passed += 1

    print(f"\n{'='*50}")
    print(f"  {passed}/{total} tests passed")
    if ngrok:
        print(f"\n  To test with actual Bolna call:")
        print(f"  POST {ngrok}/api/emergency")
        print(f"  POST {ngrok}/api/transcript_chunk")
        print(f"  POST {ngrok}/api/transcript/complete")
    print(f"{'='*50}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
