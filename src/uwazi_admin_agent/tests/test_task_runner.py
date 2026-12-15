"""Isolated tests for the task-creation queue and outcome mapping.

The queue is plain asyncio under the test's own loop (no web server, no
mocks); the payload/outcome helpers are pure. The subprocess itself is not
started here: that is an end-to-end concern, kept out of the default suite.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.drivers.web.run_service.models import GenerateError, GenerationIncomplete
from uwazi_admin_agent.drivers.web.run_service.task_runner import (
    TaskCreationQueue,
    TaskOutcome,
    TaskRequest,
    raise_for_outcome,
    waiting_note,
)
from uwazi_admin_agent.drivers.web.task_protocol import (
    OUTCOME_FAILED,
    OUTCOME_INCOMPLETE,
    OUTCOME_MEMORY,
    OUTCOME_OK,
)


def test_waiting_note_names_the_position() -> None:
    assert "current task" in waiting_note(0)
    assert "1 task ahead" in waiting_note(1)
    assert "2 tasks ahead" in waiting_note(2)


def test_queue_serializes_workers_and_reports_positions() -> None:
    async def scenario() -> list[tuple[str, str, int | None]]:
        queue = TaskCreationQueue(1)
        events: list[tuple[str, str, int | None]] = []

        async def job(name: str) -> None:
            await queue.acquire(lambda ahead: events.append((name, "wait", ahead)))
            events.append((name, "start", None))
            await asyncio.sleep(0)
            queue.release()
            events.append((name, "end", None))

        await asyncio.gather(job("a"), job("b"), job("c"))
        return events

    events = asyncio.run(scenario())
    # The first job starts at once; the second/third see 0/1 tasks ahead.
    assert events[0] == ("a", "start", None)
    assert ("b", "wait", 0) in events
    assert ("c", "wait", 1) in events
    # No overlap: every start is preceded by the previous end.
    starts = [index for index, event in enumerate(events) if event[1] == "start"]
    ends = [index for index, event in enumerate(events) if event[1] == "end"]
    assert starts == [0, ends[0] + 1, ends[1] + 1]


def test_queue_allows_the_configured_concurrency() -> None:
    async def scenario() -> tuple[int, int]:
        queue = TaskCreationQueue(2)
        started = 0
        release = asyncio.Event()

        async def job() -> None:
            nonlocal started
            await queue.acquire()
            try:
                started += 1
                await release.wait()
            finally:
                queue.release()

        tasks = [asyncio.create_task(job()) for _ in range(3)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        observed = started
        release.set()
        await asyncio.gather(*tasks)
        return observed, queue.active

    observed, active = asyncio.run(scenario())
    assert observed == 2  # the third job is still queued
    assert active == 0


def test_a_cancelled_waiter_does_not_consume_a_slot() -> None:
    async def scenario() -> int:
        queue = TaskCreationQueue(1)
        await queue.acquire()
        waiter = asyncio.create_task(queue.acquire())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        queue.release()
        await queue.acquire()  # the slot is free again
        queue.release()
        return queue.active

    assert asyncio.run(scenario()) == 0


def test_outcome_mapping_keeps_the_domain_contract() -> None:
    raise_for_outcome(TaskOutcome(OUTCOME_OK))  # no exception

    with pytest.raises(GenerationIncomplete, match="kept rows"):
        raise_for_outcome(TaskOutcome(OUTCOME_INCOMPLETE, "kept rows"))

    for outcome in (OUTCOME_FAILED, OUTCOME_MEMORY):
        with pytest.raises(GenerateError):
            raise_for_outcome(TaskOutcome(outcome, "operator-facing detail"))


def test_a_memory_failure_without_text_still_explains_itself() -> None:
    with pytest.raises(GenerateError) as caught:
        raise_for_outcome(TaskOutcome(OUTCOME_MEMORY, ""))
    assert "memory ceiling" in str(caught.value)


def test_payload_is_json_serializable_and_carries_no_secret_key() -> None:
    request = TaskRequest(
        url="http://localhost:3000",
        name="topic",
        prompt="Extract the topic",
        user="admin",
        password="pw",
        connect_sid="sid-value",
        validated_prompt="final prompt",
        validation_config=ValidationConfig(),
        task_scope=TaskScopeConfig(
            mode="filter",
            template_names=["Document"],
            target_property="summary",
            scope_filter="court is Kigali",
            selector_code="result = ['a']",
            selector_explanation="court is Kigali",
        ),
        entity_dates=EntityDateScope(created_from="2026-01-01", created_to="2026-01-31"),
        script_llm=ScriptLlmConfig(provider="ollama", model="some-model").with_api_key("super-secret-key"),
    )
    payload = request.payload()
    raw = json.dumps(payload)
    assert "super-secret-key" not in raw
    assert payload["connect_sid"] == "sid-value"
    assert payload["script_llm"]["model"] == "some-model"
    assert payload["entity_dates"]["created_from"] == "2026-01-01"
    assert payload["task_scope"]["mode"] == "filter"
    assert payload["task_scope"]["selector_code"] == "result = ['a']"
