"""
Shared test case outcome dataclass and safe timed execution wrapper.
"""
from __future__ import annotations

import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class CaseOutcome:
    suite: str
    name: str
    category: str = "functional"
    status: str = "passed"         # passed | failed | blocked
    severity: str = "info"         # critical | high | medium | low | info
    duration_ms: float = 0.0
    error_message: str = ""
    stack_trace: str = ""
    console_errors: list[str] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    layout_issues: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    screenshot_path: str = ""


def run_timed_case(
    suite: str,
    name: str,
    fn: Callable[[], dict[str, Any] | None],
    *,
    category: str = "functional",
    default_severity: str = "high",
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> CaseOutcome:
    t0 = time.perf_counter()
    try:
        meta = fn() or {}
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        outcome = CaseOutcome(
            suite=suite,
            name=name,
            category=category,
            status=meta.get("status", "passed"),
            severity=meta.get("severity", "info" if meta.get("status", "passed") == "passed" else default_severity),
            duration_ms=elapsed,
            error_message=meta.get("error_message", ""),
            console_errors=list(meta.get("console_errors") or []),
            network_failures=list(meta.get("network_failures") or []),
            layout_issues=list(meta.get("layout_issues") or []),
            evidence=dict(meta.get("evidence") or {}),
            screenshot_path=meta.get("screenshot_path", ""),
        )
    except AssertionError as exc:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        outcome = CaseOutcome(
            suite=suite,
            name=name,
            category=category,
            status="failed",
            severity=default_severity,
            duration_ms=elapsed,
            error_message=str(exc) or "Assertion failed",
            stack_trace=traceback.format_exc()[-3000:],
        )
    except Exception as exc:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        outcome = CaseOutcome(
            suite=suite,
            name=name,
            category=category,
            status="failed",
            severity="critical",
            duration_ms=elapsed,
            error_message=f"{type(exc).__name__}: {exc}",
            stack_trace=traceback.format_exc()[-3000:],
        )
    if on_result:
        on_result(outcome)
    return outcome
