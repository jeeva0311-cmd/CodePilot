"""
In-process event bus — bridges agent-thread events to SSE subscribers.
"""
import asyncio
import json
from typing import Dict, List, AsyncGenerator
from collections import deque


class EventBus:
    def __init__(self):
        # project_id → list of asyncio.Queue
        self._subscribers: Dict[str, List[asyncio.Queue]] = {}
        # project_id → recent event buffer
        self._history: Dict[str, deque] = {}

    def subscribe(self, project_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(project_id, []).append(q)
        for event in list(self._history.get(project_id, [])):
            q.put_nowait(event)
        return q

    def unsubscribe(self, project_id: str, q: asyncio.Queue):
        subs = self._subscribers.get(project_id, [])
        if q in subs:
            subs.remove(q)

    def publish(self, project_id: str, event_type: str, data: dict):
        payload = json.dumps({"type": event_type, "project_id": project_id, **data})
        self._history.setdefault(project_id, deque(maxlen=500)).append(payload)
        for q in list(self._subscribers.get(project_id, [])):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def clear_history(self, project_id: str):
        self._history.pop(project_id, None)

    async def stream(self, project_id: str) -> AsyncGenerator[str, None]:
        q = self.subscribe(project_id)
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=25.0)
                    yield f"data: {item}\n\n"
                    data = json.loads(item)
                    if data.get("type") in (
                        "workflow_completed", "workflow_failed",
                        "workflow_cancelled", "approval_resolved",
                    ) and data.get("terminal"):
                        break
                except asyncio.TimeoutError:
                    yield "data: {\"type\": \"heartbeat\"}\n\n"
        finally:
            self.unsubscribe(project_id, q)


event_bus = EventBus()
