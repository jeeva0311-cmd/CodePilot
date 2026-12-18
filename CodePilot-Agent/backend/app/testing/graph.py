"""
LangGraph-orchestrated Autonomous End-to-End Testing & Self-Healing Graph.

Graph topology:
  START -> prepare -> dispatch_suites -> [backend, api_integration, frontend, journeys]
        -> evaluate -> (passed | blocked | max_heals) -> finalize -> END
                    -> (healable failures) -> diagnose_and_repair -> verify_repairs -> evaluate
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agent.checkpointer import SqliteCheckpointSaver
from app.config import settings
from app.services.event_bus import event_bus
from app.testing.healer import (
    apply_edits_transactionally,
    classify_failure,
    default_codebase_root,
    diagnose_and_propose_fix,
    rollback_snapshots,
)
from app.testing.models import E2EHealAttempt, E2ETestCaseResult, E2ETestRun
from app.testing.suites import CaseOutcome
from app.testing.suites.backend_suite import run_backend_suite
from app.testing.suites.frontend_playwright import run_frontend_suite
from app.testing.suites.integration_suite import run_integration_suite
from app.testing.suites.journeys_suite import run_user_journeys_suite

logger = logging.getLogger("codepilot.testing.graph")

SUITE_ORDER = ["backend", "api_integration", "frontend", "journeys"]
_CP: Optional[SqliteCheckpointSaver] = None


def get_testing_checkpointer() -> SqliteCheckpointSaver:
    global _CP
    if _CP is None:
        cp_path = Path(settings.DATABASE_PATH).with_name("testing_checkpoints.db")
        _CP = SqliteCheckpointSaver(cp_path)
    return _CP


class TestingGraphState(TypedDict, total=False):
    run_id: str
    target_url: str
    suites: list[str]
    completed_suites: list[str]
    auto_heal: bool
    max_heal_attempts: int
    heal_attempts: int
    journey_mode: str
    heal_workspace: str
    status: str                   # running|healing|passed|failed|blocked|stopped|cancelled
    current_phase: str
    next_action: str              # heal|finalize|stopped|cancelled
    regression_suites: list[str]
    pending_snapshots: list[dict[str, Any]]
    last_heal_summary: str
    error: str


def _emit(run_id: str, event_type: str, data: dict[str, Any]):
    event_bus.publish(run_id, event_type, data)


def _persist_outcomes(
    db,
    run_id: str,
    outcomes: list[CaseOutcome],
    *,
    replace_existing_suite: Optional[str] = None,
):
    if replace_existing_suite:
        db.query(E2ETestCaseResult).filter(
            E2ETestCaseResult.run_id == run_id,
            E2ETestCaseResult.suite == replace_existing_suite,
        ).delete()
        db.commit()

    for o in outcomes:
        existing = (
            db.query(E2ETestCaseResult)
            .filter(E2ETestCaseResult.run_id == run_id, E2ETestCaseResult.name == o.name)
            .first()
        )
        cls_info = classify_failure({
            "suite": o.suite,
            "name": o.name,
            "error_message": o.error_message,
            "stack_trace": o.stack_trace,
            "console_errors": o.console_errors,
            "network_failures": o.network_failures,
            "layout_issues": o.layout_issues,
            "severity": o.severity,
        }) if o.status != "passed" else {"severity": "info", "category": o.category}

        if existing:
            was_fixed = existing.fix_applied and o.status == "passed"
            existing.status = "fixed" if was_fixed else o.status
            existing.severity = "info" if o.status == "passed" else cls_info["severity"]
            existing.duration_ms = o.duration_ms
            existing.error_message = o.error_message
            existing.stack_trace = o.stack_trace
            existing.console_errors = o.console_errors
            existing.network_failures = o.network_failures
            existing.layout_issues = o.layout_issues
            existing.evidence_json = o.evidence
            if o.screenshot_path:
                existing.screenshot_path = o.screenshot_path
        else:
            db.add(E2ETestCaseResult(
                run_id=run_id,
                suite=o.suite,
                name=o.name,
                category=o.category,
                status=o.status,
                severity="info" if o.status == "passed" else cls_info["severity"],
                duration_ms=o.duration_ms,
                error_message=o.error_message,
                stack_trace=o.stack_trace,
                console_errors=o.console_errors,
                network_failures=o.network_failures,
                layout_issues=o.layout_issues,
                evidence_json=o.evidence,
                screenshot_path=o.screenshot_path,
            ))
    db.commit()
    _recompute_run_counts(db, run_id)


def _recompute_run_counts(db, run_id: str) -> tuple[int, int, int, int, int]:
    rows = db.query(E2ETestCaseResult).filter(E2ETestCaseResult.run_id == run_id).all()
    total = len(rows)
    passed = sum(1 for r in rows if r.status in ("passed", "fixed"))
    failed = sum(1 for r in rows if r.status == "failed")
    fixed = sum(1 for r in rows if r.status == "fixed")
    blocked = sum(1 for r in rows if r.status == "blocked")
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if run:
        run.total_tests = total
        run.passed_tests = passed
        run.failed_tests = failed
        run.fixed_count = fixed
        run.blocked_count = blocked
        db.commit()
    return total, passed, failed, fixed, blocked


def _set_run(db, run_id: str, **fields):
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if run:
        for k, v in fields.items():
            setattr(run, k, v)
        db.commit()


def _check_control(config: RunnableConfig, state: TestingGraphState) -> Optional[dict]:
    cfg = config.get("configurable") or {}
    db = cfg["db"]
    run_id = state["run_id"]
    if cfg.get("should_cancel") and cfg["should_cancel"](run_id):
        _set_run(db, run_id, status="cancelled", current_phase="cancelled", completed_at=datetime.now(timezone.utc))
        _emit(run_id, "testing_cancelled", {"run_id": run_id, "terminal": True})
        return {"status": "cancelled", "next_action": "cancelled"}
    if cfg.get("should_stop") and cfg["should_stop"](run_id):
        _set_run(db, run_id, status="stopped", current_phase=state.get("current_phase") or "stopped")
        _emit(run_id, "testing_stopped", {"run_id": run_id, "phase": state.get("current_phase"), "terminal": True})
        return {"status": "stopped", "next_action": "stopped"}
    return None


def build_testing_graph(checkpointer=None):
    """Compile the LangGraph workflow for autonomous E2E testing + self-healing."""

    def prepare_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        if ctrl := _check_control(config, state):
            return ctrl
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        suites = [s for s in SUITE_ORDER if s in (state.get("suites") or SUITE_ORDER)]
        _set_run(db, run_id, status="running", current_phase="prepare")
        _emit(run_id, "testing_started", {"run_id": run_id, "suites": suites, "target_url": state.get("target_url")})
        return {
            "suites": suites,
            "completed_suites": list(state.get("completed_suites") or []),
            "status": "running",
            "current_phase": "prepare",
            "next_action": "run",
        }

    def _next_pending_suite(state: TestingGraphState) -> str:
        if state.get("next_action") in ("stopped", "cancelled"):
            return "end_early"
        suites = state.get("suites") or []
        done = set(state.get("completed_suites") or [])
        for s in SUITE_ORDER:
            if s in suites and s not in done:
                return s
        return "evaluate"

    def _execute_single_suite(suite_name: str, state: TestingGraphState, config: RunnableConfig) -> dict:
        if ctrl := _check_control(config, state):
            return ctrl
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        target_url = state["target_url"]
        custom_runners = cfg.get("suite_runners") or {}

        _set_run(db, run_id, status="running", current_phase=f"suite:{suite_name}")
        _emit(run_id, "suite_started", {"suite": suite_name})

        def on_res(outcome: CaseOutcome):
            _emit(run_id, "test_case_finished", {
                "suite": outcome.suite,
                "name": outcome.name,
                "status": outcome.status,
                "severity": outcome.severity,
                "duration_ms": outcome.duration_ms,
                "error": outcome.error_message[:200] if outcome.error_message else "",
            })

        if suite_name in custom_runners:
            outcomes = custom_runners[suite_name](target_url, run_id, on_res)
        elif suite_name == "backend":
            outcomes = run_backend_suite(target_url, on_result=on_res)
        elif suite_name == "api_integration":
            outcomes = run_integration_suite(target_url, on_result=on_res)
        elif suite_name == "frontend":
            outcomes = run_frontend_suite(target_url, run_id, on_result=on_res)
        elif suite_name == "journeys":
            outcomes = run_user_journeys_suite(
                target_url,
                run_id,
                journey_mode=state.get("journey_mode") or "fast",
                on_result=on_res,
            )
        else:
            outcomes = []

        _persist_outcomes(db, run_id, outcomes)
        done = list(state.get("completed_suites") or [])
        if suite_name not in done:
            done.append(suite_name)
        _emit(run_id, "suite_completed", {
            "suite": suite_name,
            "passed": sum(1 for o in outcomes if o.status == "passed"),
            "failed": sum(1 for o in outcomes if o.status != "passed"),
        })
        return {"completed_suites": done, "current_phase": f"suite:{suite_name}"}

    def backend_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        return _execute_single_suite("backend", state, config)

    def integration_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        return _execute_single_suite("api_integration", state, config)

    def frontend_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        return _execute_single_suite("frontend", state, config)

    def journeys_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        return _execute_single_suite("journeys", state, config)

    def evaluate_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        if ctrl := _check_control(config, state):
            return ctrl
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        _total, _passed, failed, _fixed, blocked = _recompute_run_counts(db, run_id)

        if failed == 0:
            next_act = "finalize"
        elif not state.get("auto_heal", True):
            next_act = "finalize"
        elif (state.get("heal_attempts") or 0) >= (state.get("max_heal_attempts") or 0):
            next_act = "finalize"
        else:
            failing = db.query(E2ETestCaseResult).filter(
                E2ETestCaseResult.run_id == run_id,
                E2ETestCaseResult.status == "failed",
            ).all()
            has_healable = any(
                not classify_failure({
                    "suite": c.suite, "name": c.name, "error_message": c.error_message,
                    "stack_trace": c.stack_trace, "console_errors": c.console_errors,
                    "network_failures": c.network_failures,
                })["blocker"]
                for c in failing
            )
            next_act = "heal" if has_healable else "finalize"

        _emit(run_id, "evaluation_complete", {
            "failed": failed, "blocked": blocked, "next_action": next_act,
            "heal_attempts": state.get("heal_attempts") or 0,
        })
        return {"next_action": next_act, "current_phase": "evaluate"}

    def diagnose_and_repair_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        if ctrl := _check_control(config, state):
            return ctrl
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        attempt_num = (state.get("heal_attempts") or 0) + 1
        repo_root = Path(state.get("heal_workspace") or default_codebase_root())
        diag_fn = cfg.get("diagnose_fn") or diagnose_and_propose_fix

        _set_run(db, run_id, status="healing", current_phase=f"healing_attempt_{attempt_num}", heal_attempts=attempt_num)
        _emit(run_id, "heal_started", {"attempt": attempt_num})

        failing = db.query(E2ETestCaseResult).filter(
            E2ETestCaseResult.run_id == run_id,
            E2ETestCaseResult.status == "failed",
        ).all()

        touched_suites: list[str] = []
        heal_summaries: list[str] = []
        pending_snaps: list[dict[str, Any]] = []

        for case in failing:
            case_dict = {
                "suite": case.suite,
                "name": case.name,
                "error_message": case.error_message,
                "stack_trace": case.stack_trace,
                "console_errors": case.console_errors or [],
                "network_failures": case.network_failures or [],
                "layout_issues": case.layout_issues or [],
                "severity": case.severity,
            }
            diag = diag_fn(case_dict, repo_root)
            case.severity = diag.get("severity") or case.severity
            case.root_cause = diag.get("root_cause") or ""
            case.proposed_fix = diag.get("proposed_fix") or ""

            if diag.get("blocker"):
                case.status = "blocked"
                db.add(E2EHealAttempt(
                    run_id=run_id, case_id=case.id, case_name=case.name,
                    attempt_number=attempt_num, severity=case.severity,
                    root_cause=case.root_cause, diagnosis_json=diag,
                    status="blocked",
                ))
                db.commit()
                _emit(run_id, "heal_blocked", {"case": case.name, "reason": case.root_cause})
                continue

            edits = diag.get("edits") or []
            patch_res = apply_edits_transactionally(edits, repo_root)
            attempt_row = E2EHealAttempt(
                run_id=run_id,
                case_id=case.id,
                case_name=case.name,
                attempt_number=attempt_num,
                severity=case.severity,
                root_cause=case.root_cause,
                diagnosis_json={"category": diag.get("category"), "proposed_fix": case.proposed_fix},
                files_modified=patch_res.get("files") or [],
                diff_preview=patch_res.get("diff") or "",
                status="applied" if patch_res.get("applied") else "proposed",
            )
            db.add(attempt_row)
            db.flush()
            if patch_res.get("applied"):
                case.fix_applied = True
                case.healed_files = patch_res.get("files") or []
                if case.suite not in touched_suites:
                    touched_suites.append(case.suite)
                heal_summaries.append(f"{case.name}: patched {', '.join(case.healed_files)}")
                _emit(run_id, "heal_applied", {
                    "case": case.name, "files": case.healed_files, "attempt": attempt_num,
                })
                # Store rollback snapshot metadata in graph state so verify_repairs can revert on failure
                pending_snaps.append({
                    "attempt_id": attempt_row.id,
                    "snapshots": patch_res["snapshots"],
                    "repo_root": str(repo_root),
                })
            else:
                heal_summaries.append(f"{case.name}: no patch applied ({patch_res.get('reason')})")
            db.commit()

        return {
            "heal_attempts": attempt_num,
            "regression_suites": touched_suites,
            "pending_snapshots": pending_snaps,
            "last_heal_summary": "; ".join(heal_summaries),
            "current_phase": f"healing_attempt_{attempt_num}",
        }

    def verify_repairs_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        if ctrl := _check_control(config, state):
            return ctrl
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        target_url = state["target_url"]
        suites_to_rerun = state.get("regression_suites") or []
        custom_runners = cfg.get("suite_runners") or {}

        _set_run(db, run_id, current_phase="verify_repairs")
        _emit(run_id, "regression_started", {"suites": suites_to_rerun})

        for s in suites_to_rerun:
            if s in custom_runners:
                outcomes = custom_runners[s](target_url, run_id, None)
            elif s == "backend":
                outcomes = run_backend_suite(target_url)
            elif s == "api_integration":
                outcomes = run_integration_suite(target_url)
            elif s == "frontend":
                outcomes = run_frontend_suite(target_url, run_id)
            elif s == "journeys":
                outcomes = run_user_journeys_suite(target_url, run_id, journey_mode=state.get("journey_mode") or "fast")
            else:
                outcomes = []
            _persist_outcomes(db, run_id, outcomes)

        # Optional project pytest regression hook (injectable cleanly via cfg)
        reg_fn = cfg.get("regression_fn")
        reg_ok = True
        if reg_fn:
            reg_ok = bool(reg_fn())

        _, _, remaining_fail, _, _ = _recompute_run_counts(db, run_id)
        snaps = list(state.get("pending_snapshots") or [])
        for snap_info in snaps:
            att = db.query(E2EHealAttempt).filter(E2EHealAttempt.id == snap_info["attempt_id"]).first()
            if not reg_ok:
                rollback_snapshots(snap_info["snapshots"], Path(snap_info["repo_root"]))
                if att:
                    att.status = "reverted"
                    att.regression_passed = False
                _emit(run_id, "heal_reverted", {"reason": "Regression check failed; rolled back patch"})
            elif att:
                att.regression_passed = True
                att.status = "verified_fixed" if remaining_fail == 0 else "applied"
        db.commit()

        _emit(run_id, "regression_completed", {"remaining_failures": remaining_fail, "regression_passed": reg_ok})
        return {"current_phase": "verify_repairs", "pending_snapshots": []}

    def finalize_node(state: TestingGraphState, config: RunnableConfig) -> dict:
        cfg = config.get("configurable") or {}
        db = cfg["db"]
        run_id = state["run_id"]
        total, passed, failed, fixed, blocked = _recompute_run_counts(db, run_id)

        run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
        now = datetime.now(timezone.utc)
        dur = 0.0
        if run and run.started_at:
            sa = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=timezone.utc)
            dur = round((now - sa).total_seconds(), 2)

        if state.get("status") in ("stopped", "cancelled"):
            final_status = state["status"]
        elif failed == 0 and blocked == 0:
            final_status = "passed"
        elif blocked > 0 and failed == 0:
            final_status = "blocked"
        else:
            final_status = "failed"

        summary = (
            f"Run {final_status}: {passed}/{total} passed "
            f"({fixed} auto-fixed, {failed} failed, {blocked} blocked) in {dur:.1f}s"
        )
        _set_run(
            db, run_id,
            status=final_status,
            current_phase="done",
            summary=summary,
            completed_at=now,
            duration_seconds=dur,
        )
        _emit(run_id, "testing_completed", {
            "run_id": run_id,
            "status": final_status,
            "total": total,
            "passed": passed,
            "failed": failed,
            "fixed": fixed,
            "blocked": blocked,
            "summary": summary,
            "terminal": True,
        })
        return {"status": final_status, "current_phase": "done"}

    graph = StateGraph(TestingGraphState)
    graph.add_node("prepare", prepare_node)
    graph.add_node("backend", backend_node)
    graph.add_node("api_integration", integration_node)
    graph.add_node("frontend", frontend_node)
    graph.add_node("journeys", journeys_node)
    graph.add_node("evaluate", evaluate_node)
    graph.add_node("diagnose_and_repair", diagnose_and_repair_node)
    graph.add_node("verify_repairs", verify_repairs_node)
    graph.add_node("finalize", finalize_node)

    graph.add_edge(START, "prepare")
    route_map = {
        "backend": "backend",
        "api_integration": "api_integration",
        "frontend": "frontend",
        "journeys": "journeys",
        "evaluate": "evaluate",
        "end_early": END,
    }
    graph.add_conditional_edges("prepare", _next_pending_suite, route_map)
    graph.add_conditional_edges("backend", _next_pending_suite, route_map)
    graph.add_conditional_edges("api_integration", _next_pending_suite, route_map)
    graph.add_conditional_edges("frontend", _next_pending_suite, route_map)
    graph.add_conditional_edges("journeys", _next_pending_suite, route_map)

    graph.add_conditional_edges(
        "evaluate",
        lambda st: (
            "end_early" if st.get("next_action") in ("stopped", "cancelled")
            else ("diagnose_and_repair" if st.get("next_action") == "heal" else "finalize")
        ),
        {
            "diagnose_and_repair": "diagnose_and_repair",
            "finalize": "finalize",
            "end_early": END,
        },
    )
    graph.add_edge("diagnose_and_repair", "verify_repairs")
    graph.add_edge("verify_repairs", "evaluate")
    graph.add_edge("finalize", END)

    cp = checkpointer if checkpointer is not None else get_testing_checkpointer()
    return graph.compile(checkpointer=cp)
