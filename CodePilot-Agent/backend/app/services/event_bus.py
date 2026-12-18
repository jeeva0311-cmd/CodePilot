"""
Simple in-process event bus for SSE streaming.
The agent loop publishes events from background threads; the SSE endpoint reads them
on the asyncio event loop via thread-safe `call_soon_threadsafe`.
"""
import asyncio
import json
from collections import deque
from typing import AsyncGenerator, Dict, List, Optional, Tuple


class EventBus:
    def __init__(self):
        # task_id -> list of (event_loop, asyncio.Queue)
        self._subscribers: Dict[str, List[Tuple[Optional[asyncio.AbstractEventLoop], asyncio.Queue]]] = {}
        # task_id -> recent event buffer (last 200)
        self._history: Dict[str, deque] = {}

    def subscribe(self, task_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        self._subscribers.setdefault(task_id, []).append((loop, q))
        for event in list(self._history.get(task_id, [])):
            q.put_nowait(event)
        return q

    def unsubscribe(self, task_id: str, q: asyncio.Queue):
        subs = self._subscribers.get(task_id, [])
        self._subscribers[task_id] = [(lp, qq) for (lp, qq) in subs if qq is not q]

    def publish(self, task_id: str, event_type: str, data: dict):
        payload = json.dumps({"type": event_type, "task_id": task_id, **data})
        if task_id not in self._history:
            self._history[task_id] = deque(maxlen=200)
        self._history[task_id].append(payload)

        for loop, q in list(self._subscribers.get(task_id, [])):
            try:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(q.put_nowait, payload)
                else:
                    q.put_nowait(payload)
            except Exception:
                pass

    async def stream(self, task_id: str) -> AsyncGenerator[str, None]:
        q = self.subscribe(task_id)
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=25.0)
                    yield f"data: {item}\n\n"
                    data = json.loads(item)
                    if data.get("type") in ("task_completed", "task_failed", "task_cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield 'data: {"type": "heartbeat"}\n\n'
        finally:
            self.unsubscribe(task_id, q)


event_bus = EventBus()
