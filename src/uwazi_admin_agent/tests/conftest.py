"""Fixtures shared by the admin agent's live E2E modules.

The fixture itself calls the localhost guard before it builds a client. The
modules also carry an autouse guard, so every test is refused early if the
configured target stops being loopback.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from uwazi_admin_agent.tests.e2e_support import UWAZI_URL, AdminE2EWorkspace
from uwazi_admin_agent.tests.real_support import (
    REAL_SUITE_BUDGET_SECONDS,
    record_test_outcome,
    reset_current_test,
    set_current_test,
    suite_elapsed,
    suite_remaining,
    write_real_report,
)
from uwazi_admin_agent.tests.scenario_lab import LabConfig
from uwazi_api.testing.e2e_guard import require_local_e2e_target


@pytest.fixture
def workspace(request: pytest.FixtureRequest) -> AdminE2EWorkspace:
    require_local_e2e_target(UWAZI_URL)
    return AdminE2EWorkspace(request)


# --- the real scenario suite (``just real_test``) ----------------------------


@pytest.fixture(autouse=True)
def real_test_context(request: pytest.FixtureRequest) -> Iterator[None]:
    """Bind the current node id for failure artifacts and enforce the 45-minute cap."""
    if request.node.get_closest_marker("real") is None:
        yield
        return
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    if suite_remaining() <= 0:
        pytest.skip(
            f"real_test budget exceeded ({REAL_SUITE_BUDGET_SECONDS}s elapsed={suite_elapsed():.0f}s); "
            "remaining scenario not started"
        )
    token = set_current_test(request.node.nodeid)
    try:
        yield
    finally:
        reset_current_test(token)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> None:
    """Record real-test outcomes/durations and collect failed-scenario debug bundles."""
    outcome = yield
    report = outcome.get_result()
    if item.get_closest_marker("real") is None:
        return
    phases = getattr(item, "_real_phases", [])
    phases.append((report.when, report.outcome, report.duration))
    item._real_phases = phases  # type: ignore[attr-defined]
    if report.when != "teardown":
        return
    failed = any(phase_outcome == "failed" for _when, phase_outcome, _duration in phases)
    skipped = any(phase_outcome == "skipped" for _when, phase_outcome, _duration in phases)
    label = "failed" if failed else ("skipped" if skipped and not any(o == "passed" for _w, o, _d in phases) else "passed")
    record_test_outcome(item.nodeid, label, sum(duration for _w, _o, duration in phases))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del session, exitstatus
    try:
        write_real_report()
    except Exception:  # noqa: BLE001 — reporting must never turn a test run into a crash
        pass
