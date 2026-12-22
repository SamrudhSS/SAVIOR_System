# SAVIOR

SAVIOR is an emergency intake and dispatch prototype for Hubballi–Dharwad. A voice agent records an incident, FastAPI and MySQL manage its workflow, and a React dashboard shows incidents, locations, station calls, and acknowledgments.

## Quick start

Use Python 3.13 or newer, [uv](https://docs.astral.sh/uv/), and Node.js 22 or newer. SQLite is sufficient for local development. Use MySQL 8 for concurrency and lifecycle verification.

From the repository root, start the backend:

```text
cd backend
uv sync --frozen
uv run alembic upgrade head
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Create a private `backend/.env` before starting the application. Set distinct, randomly generated values for `OPERATOR_API_TOKEN`, `BOLNA_WEBHOOK_SECRET`, and `LOCATION_TOKEN_SECRET`. The operator token is needed to sign into the dashboard. Omit the provider credentials for local UI work. For MySQL, set `DATABASE_URL` to the URL of a database and account you have provisioned. See [configuration and testing](system-design/04-configuration-and-testing.md).

In a separate terminal:

```text
cd frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

Open [the dashboard](http://127.0.0.1:5173) and enter your local operator token. The backend readiness route is [`/health/ready`](http://127.0.0.1:8000/health/ready).

## How the system works

1. Authenticated Bolna events create or update an incident. A verified outbound call-start event can queue the GPS-link SMS before the call ends.
2. Spoken location starts forward geocoding. The caller can share browser GPS through a signed, expiring link. GPS takes precedence over text geocoding.
3. After the intake call ends, the backend waits 30 seconds for GPS. It uses GPS and a reverse-geocoded address when available, or the spoken address and its geocoded coordinates. If there are no usable coordinates, the incident waits for location.
4. SAVIOR validates coverage, ranks stations and submits a call per required service with an eligible distinct contact.
5. The first authenticated station acknowledgment marks the incident **Dispatched**. Individual station outcomes remain visible.

This is a prototype. Provider delivery, transcription, routing, and acknowledgment behavior must be validated for each deployment. Use controlled contacts for live tests. This repository ships no live provider configuration, incident databases, or call history.

## System design

- [Architecture and component boundaries](system-design/01-architecture.md)
- [Intake, location and dispatch workflows](system-design/02-workflows.md)
- [Data model, identity, and recovery](system-design/03-data-and-reliability.md)
- [Configuration, deployment and testing](system-design/04-configuration-and-testing.md)
