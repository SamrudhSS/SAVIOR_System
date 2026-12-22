import asyncio

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder


class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self._send_locks: dict[WebSocket, asyncio.Lock] = {}

    async def connect(self, websocket: WebSocket, subprotocol: str | None = None):
        if len(self.active_connections) >= 256:
            await websocket.close(code=1013, reason="Connection capacity reached")
            return
        await websocket.accept(subprotocol=subprotocol)
        self.active_connections.append(websocket)
        self._send_locks[websocket] = asyncio.Lock()

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        self._send_locks.pop(websocket, None)

    async def _send(self, message: dict, websocket: WebSocket):
        lock = self._send_locks.setdefault(websocket, asyncio.Lock())
        async with lock:
            await websocket.send_json(jsonable_encoder(message))

    async def send_personal(self, message: dict, websocket: WebSocket):
        try:
            await asyncio.wait_for(self._send(message, websocket), timeout=1)
        except Exception:
            self.disconnect(websocket)

    async def broadcast(self, message: dict):
        # Every client gets an independent deadline; a slow dashboard cannot
        # serialize delays across all other dashboards or incident processing.
        await asyncio.gather(*(self.send_personal(message, connection)
                               for connection in tuple(self.active_connections)))


manager = ConnectionManager()
