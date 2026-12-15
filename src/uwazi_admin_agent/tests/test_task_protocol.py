"""Isolated tests for the task-worker wire protocol (pure functions)."""

from __future__ import annotations

import json

import pytest

from uwazi_admin_agent.drivers.web.task_protocol import (
    EVENT_ERROR,
    EVENT_RESULT,
    EVENT_STAGE,
    EXIT_FAILED,
    EXIT_INCOMPLETE,
    EXIT_INTERNAL,
    EXIT_MEMORY,
    EXIT_OK,
    OUTCOME_FAILED,
    OUTCOME_INCOMPLETE,
    OUTCOME_INTERNAL,
    OUTCOME_MEMORY,
    OUTCOME_OK,
    decode_event,
    decode_payload,
    encode_event,
    encode_payload,
    outcome_for_exit,
)


def test_a_stage_event_round_trips() -> None:
    decoded = decode_event(encode_event(EVENT_STAGE, stage="LLM is writing the script"))
    assert decoded is not None
    assert decoded["event"] == EVENT_STAGE
    assert decoded["stage"] == "LLM is writing the script"


def test_a_terminal_event_round_trips() -> None:
    decoded = decode_event(encode_event(EVENT_ERROR, outcome=OUTCOME_MEMORY, message="ceiling"))
    assert decoded is not None
    assert decoded["outcome"] == OUTCOME_MEMORY
    assert decoded["message"] == "ceiling"


def test_non_protocol_stdout_lines_are_ignored() -> None:
    assert decode_event("") is None
    assert decode_event("some library printed this") is None
    assert decode_event('{"event": "unknown"}') is None
    assert decode_event('{"event": "stage"}') is None  # a stage must carry text
    assert decode_event('{"event": "error"}') is None  # an error must carry its outcome + message


def test_a_result_event_must_be_ok() -> None:
    assert decode_event(encode_event(EVENT_RESULT, outcome=OUTCOME_OK)) is not None
    assert decode_event(encode_event(EVENT_RESULT, outcome=OUTCOME_FAILED)) is None


def test_payload_round_trips_over_utf8_bytes() -> None:
    payload = {
        "url": "http://localhost:3000",
        "name": "Extract topic",
        "prompt": "Extract the topic — with an accent é",
        "user": "admin",
        "password": "secret",
        "connect_sid": "sid",
    }
    decoded = decode_payload(encode_payload(payload))  # type: ignore[arg-type]
    assert decoded["name"] == "Extract topic"
    assert decoded["prompt"].endswith("é")
    assert decoded["connect_sid"] == "sid"
    # Optional keys are defaulted, never missing.
    assert decoded["budget"] is None
    assert decoded["script_llm"] is None
    assert decoded["task_scope"] is None


def test_a_task_scope_payload_round_trips() -> None:
    payload = {
        "url": "http://localhost:3000",
        "name": "Extract topic",
        "prompt": "Extract the topic",
        "user": "admin",
        "password": "secret",
        "task_scope": {
            "mode": "filter",
            "template_names": ["Document"],
            "target_property": "summary",
            "scope_filter": "court is Kigali",
            "selector_code": "result = ['a']",
        },
    }
    decoded = decode_payload(encode_payload(payload))  # type: ignore[arg-type]
    assert decoded["task_scope"]["mode"] == "filter"
    assert decoded["task_scope"]["selector_code"] == "result = ['a']"


def test_payload_requires_every_core_string() -> None:
    with pytest.raises(ValueError, match="name"):
        decode_payload(json.dumps({"url": "x", "prompt": "p", "user": "u", "password": "s"}))
    with pytest.raises(ValueError, match="JSON"):
        decode_payload("{not json}")
    with pytest.raises(ValueError, match="JSON object"):
        decode_payload("[]")


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        (EXIT_OK, OUTCOME_OK),
        (EXIT_FAILED, OUTCOME_FAILED),
        (EXIT_INCOMPLETE, OUTCOME_INCOMPLETE),
        (EXIT_MEMORY, OUTCOME_MEMORY),
        (EXIT_INTERNAL, OUTCOME_INTERNAL),
        (137, OUTCOME_INTERNAL),  # the OS killed it; no protocol outcome was reported
    ],
)
def test_exit_codes_map_to_outcomes(code: int, outcome: str) -> None:
    assert outcome_for_exit(code) == outcome
