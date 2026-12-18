"""Validate, sanitize and fan out events without blocking on slow clients."""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel

from .config import resolve_shared
from .models import LogEntry, LogLevel

_TELEMETRY_ALLOWED = {
    "vramUsedGb", "vramTotalGb", "ramUsedGb", "ramTotalGb", "driveUsedGb", "driveTotalGb",
    "cuRemaining", "cuBurnRatePerHour", "idleRemainingSeconds",
}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_LOG_URL = re.compile(r"""(?:https?|wss?)://[^\s"'<>]+""", re.IGNORECASE)
_LOG_EMAIL = re.compile(r"(?<![\w.+-])[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+\.[^\W_]{2,63}", re.UNICODE)
_LOG_SECRET = re.compile(
    r"""(?ix)
    (["']?(?:code[_-]?verifier|access[_-]?token|refresh[_-]?token|id[_-]?token|
    client[_-]?secret|api[_-]?key|(?:proxy[_-]?)?authorization|cookie|
    x[_-]goog[_-]colab[_-]token|(?:x[_-])?(?:colab[_-]runtime[_-])?proxy[_-]?token|
    xsrf[_-]?token|csrf[_-]?token|token)["']?\s*[:=]\s*)
    (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)
    """
)


def sanitize_log(message: str) -> str:
    # Defense in depth. Upstream HTTP errors must still expose only recognized
    # codes, never copy free-form upstream message strings to the API or logs.
    value = _LOG_URL.sub("[URL]", str(message))
    value = _LOG_EMAIL.sub("[EMAIL]", value)
    value = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [REDACTED]", value)
    value = _LOG_SECRET.sub(r"\1[REDACTED]", value)
    return value[:8192]


class EventHub:
    def __init__(self, contracts_root: Path | str | None = None, *, queue_size: int = 256, max_logs: int = 2000) -> None:
        schema = json.loads((resolve_shared(contracts_root) / "schemas" / "ws-events.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        self._validator = Draft202012Validator(schema, format_checker=FormatChecker())
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._queue_size = queue_size
        self._logs: deque[dict[str, Any]] = deque(maxlen=max_logs)

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any] | None]]:
        listener: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(listener)
        try:
            yield listener
        finally:
            self._subscribers.discard(listener)

    async def publish(self, event_type: str, payload: Mapping[str, Any] | BaseModel) -> None:
        data = payload.model_dump(mode="json", exclude_none=True) if isinstance(payload, BaseModel) else dict(payload)
        if event_type == "telemetry.tick":
            # Internal runtime status also contains connection/identity fields; do not leak them into the event.
            # Optional bounded enums permit transition notifications while retaining
            # compatibility with older, metrics-only telemetry producers.
            state, tier = data.get("state"), data.get("gpuTier")
            data = {name: value for name, value in data.items() if name in _TELEMETRY_ALLOWED}
            if isinstance(state, str) and state in ("connecting", "connected", "disconnected", "error"):
                data["state"] = state
            if isinstance(tier, str) and tier in ("T4", "L4", "A100_40G", "A100_80G", "H100", "G4", "AUTO"):
                data["gpuTier"] = tier
        event = {"type": event_type, "timestamp": now_iso(), "payload": data}
        self._validator.validate(event)
        json.dumps(event, allow_nan=False)
        for listener in tuple(self._subscribers):
            if listener.full():
                # Do not silently discard important events; force client reconnect and REST resync.
                self._subscribers.discard(listener)
                while not listener.empty():
                    listener.get_nowait()
                listener.put_nowait(None)
            else:
                listener.put_nowait(deepcopy(event))

    async def log(self, level: LogLevel, source: str, message: str) -> None:
        entry = LogEntry(id=uuid4().hex, timestamp=now_iso(), level=level, source=source, message=sanitize_log(message))
        self._logs.append(entry.model_dump(mode="json"))
        await self.publish("log.entry", entry)

    def logs(self, limit: int = 200) -> list[dict[str, Any]]:
        return deepcopy(list(self._logs)[-limit:]) if limit > 0 else []

    def clear_log_cache(self) -> None:
        self._logs.clear()
