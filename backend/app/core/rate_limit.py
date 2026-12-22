"""Bounded single-process admission control; never trust forwarded client headers."""
import hashlib
import time
from collections import OrderedDict, deque


class RequestLimiter:
    def __init__(self, limit: int = 1200, window_seconds: int = 60):
        self.limit = limit
        self.window = window_seconds
        self.clients: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, client: str, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        key = hashlib.sha256(client.encode()).hexdigest()
        entries = self.clients.setdefault(key, deque())
        self.clients.move_to_end(key)
        while entries and entries[0] <= current - self.window:
            entries.popleft()
        if len(self.clients) > 4096:
            self.clients.popitem(last=False)
        if len(entries) >= self.limit:
            return False
        entries.append(current)
        return True
