# Architecture

SAVIOR is a modular monolith. FastAPI owns all state transitions. MySQL stores incident facts and provider evidence. A single backend process owns workflow sweeps and the WebSocket manager.

```mermaid
flowchart LR
  Caller --> Intake[Bolna intake]
  Intake -->|Authenticated facts and lifecycle events| API[FastAPI]
  API --> DB[(MySQL)]
  API --> Photon[Photon geocoding]
  API --> Twilio[Twilio SMS]
  Twilio --> Caller
  Caller -->|Signed browser GPS link| API
  API --> Routing[Road graph and coverage]
  API --> Dispatch[Bolna dispatch agent]
  Dispatch --> Station[Responder station]
  Dispatch -->|Authenticated acknowledgment| API
  API -->|REST snapshots and WebSocket events| Dashboard[React dashboard]
```

| Component | Responsibility |
| --- | --- |
| FastAPI endpoints | Authenticate operators and providers, validate data, and expose authoritative records |
| Workflow services | Schedule location texts, manage dispatch deadlines, rank responders, and reconcile attempts |
| SQLAlchemy and Alembic | Persist incident, call, GPS, transcript, audit and workflow records |
| Photon and OSMnx | Resolve location labels and rank eligible station routes using the road graph |
| React dashboard | Display incidents, location provenance, transcripts, statistics, and per-station outcomes |
| Bolna and Twilio | Conduct calls and deliver location texts. Provider responses are evidence consumed by the backend |

The map and feed share REST snapshots. WebSocket events invalidate stale data. Visible dashboards also refresh periodically to recover from missed events.
