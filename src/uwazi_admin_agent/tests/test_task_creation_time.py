"""Isolated tests for recorded task-creation time and its readable debug bundle form.

Real domain values only: no network, no LLM, no mocks.
"""

from __future__ import annotations

from datetime import datetime, timezone

from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.run_debug_bundle import build_run_debug_bundle, format_duration
from uwazi_admin_agent.drivers.web.app.runs_table import _columns

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _manifest(seconds: float | None) -> MigrationManifest:
    return MigrationManifest(
        run_id="task",
        created_at=NOW,
        prompt="p",
        script="",
        status=RunStatus.PLANNED,
        creation_duration_seconds=seconds,
    )


def _bundle(seconds: float | None) -> dict:
    return build_run_debug_bundle(
        generated_at=NOW,
        instance_url="http://localhost:3000",
        run_id="task",
        manifest=_manifest(seconds),
        script="",
        script_exists=False,
    )


def test_readable_duration_uses_seconds_minutes_and_hours() -> None:
    assert format_duration(None) is None
    assert format_duration(0.4) == "0.4s"
    assert format_duration(42.2) == "42s"
    assert format_duration(125) == "2m 5s"
    assert format_duration(3600) == "1h"
    assert format_duration(3725) == "1h 2m 5s"


def test_debug_bundle_carries_the_creation_time_readable_and_in_seconds() -> None:
    payload = _bundle(3725.0)
    assert payload["manifest"]["creation_duration_seconds"] == 3725.0
    assert payload["task_creation"] == {
        "duration_seconds": 3725.0,
        "duration_readable": "1h 2m 5s",
    }


def test_old_manifests_render_no_creation_time_without_failing() -> None:
    payload = _bundle(None)
    assert payload["task_creation"] == {"duration_seconds": None, "duration_readable": None}


def test_created_column_is_the_last_one_before_actions() -> None:
    names = [column["name"] for column in _columns()]
    assert names[-2:] == ["created", "actions"]
