# SAVIOR backend

The FastAPI application entry point is `app.main:app`. Install dependencies with `uv sync --frozen` and run `uv run alembic upgrade head` before starting Uvicorn. See the [root README](../README.md) and the [configuration guide](../system-design/04-configuration-and-testing.md).

The backend owns incident persistence, provider event verification, GPS capture, routing, durable dispatch and station acknowledgment. Keep exactly one worker for the current topology.
