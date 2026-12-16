"""Budget, real-LLM helpers and failure artifacts for ``just real_test``.

The real suite has a hard 45-minute ceiling. Every live step is bounded, and a
JSON report under ``data/real_test_reports/`` records timings, run ids and — for
failed scenarios — the same per-run debug bundle the review UI and
``debug-bundle`` CLI produce.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import time
import uuid
from collections.abc import Awaitable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger

from uwazi_admin_agent.configuration import DATA_DIR
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.drivers.web.run_service import TaskRequest, get_run_debug_bundle, run_task_in_worker

REAL_SUITE_BUDGET_SECONDS: int = int(os.getenv("REAL_TEST_BUDGET_SECONDS", "2700"))
REAL_LLM_TIMEOUT_SECONDS: float = float(os.getenv("REAL_TEST_LLM_TIMEOUT_SECONDS", "420"))
REAL_SEGMENTATION_TIMEOUT_SECONDS: float = float(os.getenv("REAL_TEST_SEGMENTATION_TIMEOUT_SECONDS", "600"))
REAL_MODEL_REPEATS: int = max(1, int(os.getenv("REAL_TEST_MODEL_REPEATS", "2")))
REAL_REPORT_DIR: Path = DATA_DIR / "real_test_reports"

SUITE_STARTED: float = time.monotonic()
_CURRENT_TEST: contextvars.ContextVar[str] = contextvars.ContextVar("real_test_current", default="")
_RUNS_BY_TEST: dict[str, list[str]] = {}
_TEST_OUTCOMES: dict[str, str] = {}
_TEST_DURATIONS: dict[str, float] = {}


T = TypeVar("T")


class RealScenarioTimeout(AssertionError):
    """A bounded live action exceeded its deadline (it was cancelled, not left running)."""


def suite_elapsed() -> float:
    return time.monotonic() - SUITE_STARTED


def suite_remaining() -> float:
    return max(REAL_SUITE_BUDGET_SECONDS - suite_elapsed(), 0.0)


def check_suite_budget() -> None:
    """Fail fast instead of starting work that cannot finish inside the 45-minute cap."""
    remaining = suite_remaining()
    if remaining <= 0:
        raise RealScenarioTimeout(
            f"real_test exceeded its {REAL_SUITE_BUDGET_SECONDS}s budget; remaining scenarios not started"
        )


def set_current_test(nodeid: str) -> contextvars.Token[str]:
    return _CURRENT_TEST.set(nodeid)


def reset_current_test(token: contextvars.Token[str]) -> None:
    _CURRENT_TEST.reset(token)


def register_real_run(run_id: str) -> None:
    """Register a live run so a failed scenario's report points at its debug bundle."""
    test = _CURRENT_TEST.get()
    if not test or not run_id:
        return
    runs = _RUNS_BY_TEST.setdefault(test, [])
    if run_id not in runs:
        runs.append(run_id)


def runs_for_test(nodeid: str) -> list[str]:
    return list(_RUNS_BY_TEST.get(nodeid, []))


def record_test_outcome(nodeid: str, outcome: str, duration: float) -> None:
    _TEST_OUTCOMES[nodeid] = outcome
    _TEST_DURATIONS[nodeid] = duration


async def bounded(awaitable: Awaitable[T], timeout: float, label: str) -> T:
    """Await one live action under a deadline; a timeout cancels it and names the label."""
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RealScenarioTimeout(f"{label} exceeded {timeout:.0f}s and was cancelled") from exc


async def real_generate(
    *,
    url: str,
    run_id: str,
    prompt: str,
    user: str,
    password: str,
    budget: LlmBudget | None = None,
    timeout: float | None = None,
    validation_config: ValidationConfig | None = None,
    task_scope: TaskScopeConfig | None = None,
    script_llm: ScriptLlmConfig | None = None,
    validated_prompt: str | None = None,
) -> None:
    """Run the real LLM generation + automatic planning pass under a hard deadline.

    ``create_and_generate`` is the same service call the web worker uses; the
    only difference here is the outer ``asyncio.wait_for`` so a stuck provider
    cannot consume the 45-minute suite budget.
    """
    check_suite_budget()
    seconds = timeout or min(REAL_LLM_TIMEOUT_SECONDS, suite_remaining())
    request = TaskRequest(
        url=url,
        name=run_id,
        prompt=prompt,
        user=user,
        password=password,
        validated_prompt=validated_prompt,
        budget=budget,
        validation_config=validation_config,
        task_scope=task_scope,
        script_llm=script_llm,
    )
    await bounded(
        run_task_in_worker(request, on_stage=lambda _stage: None),
        seconds,
        f"real LLM generation for run {run_id!r}",
    )


def write_real_report(*, failed_tests: list[str] | None = None) -> Path | None:
    """Write the latest real-suite report, attaching debug bundles for failed runs."""
    if not _TEST_OUTCOMES:
        return None
    now = datetime.now(timezone.utc)
    report_root = REAL_REPORT_DIR / now.strftime("%Y%m%dT%H%M%SZ")
    report_root.mkdir(parents=True, exist_ok=True)
    tests: list[dict[str, Any]] = []
    url = os.getenv("REAL_TEST_URL") or "http://localhost:3000"
    for nodeid, outcome in sorted(_TEST_OUTCOMES.items()):
        entry: dict[str, Any] = {
            "nodeid": nodeid,
            "outcome": outcome,
            "duration_seconds": round(_TEST_DURATIONS.get(nodeid, 0.0), 3),
            "runs": runs_for_test(nodeid),
            "debug_bundles": {},
        }
        if outcome != "passed":
            for run_id in entry["runs"]:
                try:
                    bundle = get_run_debug_bundle(url, run_id)
                except Exception as exc:  # noqa: BLE001 — report generation must not fail the run
                    entry["debug_bundles"][run_id] = f"unavailable: {type(exc).__name__}: {exc}"
                    continue
                safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in run_id)
                bundle_path = report_root / f"{safe}.debug-bundle.json"
                bundle_path.write_text(bundle, encoding="utf-8")
                entry["debug_bundles"][run_id] = str(bundle_path)
        tests.append(entry)
    document = {
        "schema": "uwazi-admin-agent.real-test-report",
        "version": 1,
        "generated_at": now.isoformat(),
        "budget_seconds": REAL_SUITE_BUDGET_SECONDS,
        "elapsed_seconds": round(suite_elapsed(), 3),
        "tests": tests,
    }
    report_path = report_root / "report.json"
    report_path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    latest = REAL_REPORT_DIR / "latest.json"
    latest.write_text(report_path.read_text(encoding="utf-8"), encoding="utf-8")
    logger.info("real_test report: {}", latest)
    return latest


def new_uuid() -> str:
    return uuid.uuid4().hex[:8]


__all__ = [
    "REAL_LLM_TIMEOUT_SECONDS",
    "REAL_MODEL_REPEATS",
    "REAL_REPORT_DIR",
    "REAL_SEGMENTATION_TIMEOUT_SECONDS",
    "REAL_SUITE_BUDGET_SECONDS",
    "RealScenarioTimeout",
    "bounded",
    "check_suite_budget",
    "new_uuid",
    "real_generate",
    "record_test_outcome",
    "register_real_run",
    "reset_current_test",
    "runs_for_test",
    "set_current_test",
    "suite_elapsed",
    "suite_remaining",
    "write_real_report",
]
