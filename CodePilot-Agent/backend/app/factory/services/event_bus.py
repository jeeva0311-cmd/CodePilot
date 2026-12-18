"""
In-process event bus — bridges agent-thread events to SSE subscribers safely across threads.
"""
import asyncio
import json
from collections import deque
from typing import AsyncGenerator, Dict, List, Optional, Tuple


class EventBus:
    def __init__(self):
        self._subscribers: Dict[str, List[Tuple[Optional[asyncio.AbstractEventLoop], asyncio.Queue]]] = {}
        self._history: Dict[str, deque] = {}

    def subscribe(self, project_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._subscribers.setdefault(project_id, []).append((loop, q))
        for event in list(self._history.get(project_id, [])):
            q.put_nowait(event)
        return q

    def unsubscribe(self, project_id: str, q: asyncio.Queue):
        subs = self._subscribers.get(project_id, [])
        self._subscribers[project_id] = [(lp, qq) for (lp, qq) in subs if qq is not q]

    def publish(self, project_id: str, event_type: str, data: dict):
        payload = json.dumps({"type": event_type, "project_id": project_id, **data})
        self._history.setdefault(project_id, deque(maxlen=500)).append(payload)
        for loop, q in list(self._subscribers.get(project_id, [])):
            try:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(q.put_nowait, payload)
                else:
                    q.put_nowait(payload)
            except Exception:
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
                    yield 'data: {"type": "heartbeat"}\n\n'
        finally:
            self.unsubscribe(project_id, q)


event_bus = EventBus()
