"""
Background runner & checkpoint controller for Autonomous E2E Testing runs.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Optional

from app.database.database import SessionLocal
from app.testing.graph import build_testing_graph
from app.testing.models import E2ETestRun
from app.testing.target import ensure_live_target

logger = logging.getLogger("codepilot.testing.runner")

_CONTROLS: dict[str, dict[str, bool]] = {}


def stop_run(run_id: str):
    _CONTROLS.setdefault(run_id, {})["stop"] = True


def cancel_run(run_id: str):
    _CONTROLS.setdefault(run_id, {})["cancel"] = True


def _should_stop(run_id: str) -> bool:
    return bool(_CONTROLS.get(run_id, {}).get("stop", False))


def _should_cancel(run_id: str) -> bool:
    return bool(_CONTROLS.get(run_id, {}).get("cancel", False))


def start_testing_run(
    run_id: str,
    *,
    resume: bool = False,
    rerun_only_suites: Optional[list[str]] = None,
):
    t = threading.Thread(
        target=_execute_run,
        args=(run_id, resume, rerun_only_suites),
        daemon=True,
    )
    t.start()
    return t


def _execute_run(run_id: str, resume: bool = False, rerun_only_suites: Optional[list[str]] = None):
    db = SessionLocal()
    _CONTROLS[run_id] = {"stop": False, "cancel": False}
    try:
        run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
        if not run:
            return
        if not run.started_at:
            run.started_at = datetime.now(timezone.utc)
        run.status = "running"
        db.commit()

        graph = build_testing_graph()
        base_cfg = {
            "configurable": {
                "thread_id": run_id,
                "db": db,
                "should_stop": _should_stop,
                "should_cancel": _should_cancel,
            },
            "recursion_limit": 50,
        }

        saved_state: dict = {}
        if resume:
            try:
                snap = graph.get_state({"configurable": {"thread_id": run_id}})
                if snap and snap.values:
                    saved_state = dict(snap.values)
            except Exception as exc:
                logger.warning(f"Could not load testing checkpoint for {run_id}: {exc}")

        with ensure_live_target(run.target_url) as live_url:
            suites = rerun_only_suites or list(run.suites or ["backend", "api_integration", "frontend", "journeys"])
            completed = (
                []
                if rerun_only_suites
                else list(saved_state.get("completed_suites") or [])
            )
            initial_state = {
                **saved_state,
                "run_id": run_id,
                "target_url": live_url,
                "suites": suites,
                "completed_suites": completed,
                "auto_heal": bool(run.auto_heal),
                "max_heal_attempts": int(run.max_heal_attempts or 2),
                "heal_attempts": 0 if rerun_only_suites else int(saved_state.get("heal_attempts") or run.heal_attempts or 0),
                "journey_mode": run.journey_mode or "fast",
                "status": "running",
                "next_action": "run",
            }
            graph.invoke(initial_state, config=base_cfg)

    except Exception as exc:
        logger.error(f"Testing run {run_id} crashed: {exc}", exc_info=True)
        run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
        if run:
            run.status = "failed"
            run.error = str(exc)
            run.completed_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        _CONTROLS.pop(run_id, None)
        db.close()
