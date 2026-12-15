"""
Approval gate — blocking wait for human decisions from agent threads.
"""
import threading
from typing import Dict, Tuple


class ApprovalService:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending: Dict[str, Tuple[threading.Event, list]] = {}

    def register(self, approval_id: str):
        event = threading.Event()
        holder = [None]
        with self._lock:
            self._pending[approval_id] = (event, holder)

    def wait(self, approval_id: str, timeout: float = 600.0) -> str:
        with self._lock:
            entry = self._pending.get(approval_id)
        if not entry:
            return "timeout"
        event, holder = entry
        fired = event.wait(timeout=timeout)
        with self._lock:
            self._pending.pop(approval_id, None)
        if not fired:
            return "timeout"
        return holder[0] or "rejected"

    def signal(self, approval_id: str, decision: str):
        with self._lock:
            entry = self._pending.get(approval_id)
        if entry:
            event, holder = entry
            holder[0] = decision
            event.set()


approval_service = ApprovalService()
