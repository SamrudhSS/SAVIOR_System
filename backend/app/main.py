import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Access-log URLs can contain caller phone search terms. Application access
# audit stores route templates and actors instead of raw request targets.
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import BOLNA_WEBHOOK_SECRET, CORS_ALLOWED_ORIGINS, OPERATOR_API_TOKEN
from app.core.database import engine
from app.core import config
from app.core.schema import load_models, schema_ready
from app.core.security import authenticate_operator, permits, current_actor
from app.core.topology import acquire_single_process, release_single_process
from app.core.rate_limit import RequestLimiter
from app.core.websocket import manager
from app.api.v1.endpoints.emergency import router as emergency_router
from app.api.v1.endpoints.transcript import router as transcript_router
from app.api.v1.endpoints.dispatch import router as dispatch_router
from app.api.v1.endpoints.location import router as location_router

logger = logging.getLogger("savior.main")
request_limiter = RequestLimiter()

load_models()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.services.dispatch_service import start_background_sweeps
    config.validate_runtime()
    if config.RUNTIME_MODE != "test" and not await asyncio.to_thread(schema_ready, engine):
        raise RuntimeError("Database migration required: run alembic upgrade head")
    claim = await asyncio.to_thread(acquire_single_process, engine)
    sweep = start_background_sweeps()
    try:
        yield
    finally:
        sweep.cancel()
        await asyncio.gather(sweep, return_exceptions=True)
        await asyncio.to_thread(release_single_process, claim)


app = FastAPI(title="SAVIOR Backend", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Location-Token"],
)


PROVIDER_API_PATHS = {
    "/api/emergency",
    "/api/transcript/chunk",
    "/api/transcript_chunk",
    "/api/transcript/complete",
    "/api/dispatch/ack",
}


@app.middleware("http")
async def require_operator_token(request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        client = request.client.host if request.client else "unknown"
        if not request_limiter.allow(client):
            return JSONResponse(status_code=429, content={"detail": "Request rate exceeded"}, headers={"Retry-After": "60"})
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > config.MAX_REQUEST_BYTES:
                return JSONResponse(status_code=413, content={"detail": "Request body too large"})
        request._body = bytes(body)
    if request.method == "OPTIONS":
        return await call_next(request)
    if path in PROVIDER_API_PATHS:
        if not BOLNA_WEBHOOK_SECRET:
            return JSONResponse(
                status_code=503,
                content={"detail": "Provider webhook authentication is not configured"},
            )
        supplied = request.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {BOLNA_WEBHOOK_SECRET}"):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    elif path.startswith("/api/") and not path.startswith("/api/location/"):
        if not OPERATOR_API_TOKEN and config.OPERATOR_IDENTITIES == "{}":
            return JSONResponse(
                status_code=503,
                content={"detail": "Operator authentication is not configured"},
            )
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        operator = authenticate_operator(supplied, OPERATOR_API_TOKEN)
        if not operator:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        if not permits(operator, request.method, path):
            return JSONResponse(status_code=403, content={"detail": "Insufficient operator permission"})
        request.state.operator = operator
    actor = getattr(request.state, "operator", None)
    actor_token = current_actor.set(actor.actor if actor else "provider")
    try:
        response = await call_next(request)
    finally:
        current_actor.reset(actor_token)
    operator = getattr(request.state, "operator", None)
    if operator and config.RUNTIME_MODE != "test":
        # Record the route template, never path parameters such as caller phones.
        route = request.scope.get("route")
        resource = getattr(route, "path", "/api/unmatched")
        try:
            await asyncio.to_thread(_record_access, operator.actor, request.method, resource, response.status_code)
        except Exception:
            logger.error("Operator access audit persistence failed")
            return JSONResponse(status_code=503, content={"detail": "Audit persistence unavailable"})
    return response


def _record_access(actor: str, action: str, resource: str, outcome: int) -> None:
    from app.core.database import SessionLocal
    from app.models.access_audit import AccessAudit
    with SessionLocal() as db:
        db.add(AccessAudit(actor=actor, action=action, resource=resource, outcome=outcome))
        db.commit()


app.include_router(emergency_router, prefix="/api")
app.include_router(transcript_router, prefix="/api")
app.include_router(dispatch_router, prefix="/api")
app.include_router(location_router, prefix="/api")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if not OPERATOR_API_TOKEN and config.OPERATOR_IDENTITIES == "{}":
        await websocket.close(code=1013, reason="Operator authentication is not configured")
        return
    auth_protocol = next(
        (protocol for protocol in websocket.scope.get("subprotocols", []) if protocol.startswith("bearer.")),
        "",
    )
    supplied = auth_protocol.removeprefix("bearer.")
    if not authenticate_operator(supplied, OPERATOR_API_TOKEN):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    await manager.connect(websocket, subprotocol="savior")
    try:
        while True:
            data = await websocket.receive_text()
            if len(data) > 4096:
                await websocket.close(code=1009)
                return
            if data and data.strip():
                import json
                try:
                    msg = json.loads(data)
                    if msg.get("type") == "ping":
                        await manager.send_personal({"type": "pong"}, websocket)
                except json.JSONDecodeError:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)


@app.get("/api/operator/session")
async def operator_session(request: Request):
    operator = request.state.operator
    return {"authenticated": True, "actor": operator.actor, "role": operator.role}


@app.get("/health/ready")
async def readiness():
    try:
        ready = await asyncio.to_thread(schema_ready, engine)
        return JSONResponse(status_code=200 if ready else 503,
                            content={"ready": ready, "schema": "current" if ready else "migration_required"})
    except Exception:
        return JSONResponse(status_code=503, content={"ready": False, "schema": "unavailable"})
