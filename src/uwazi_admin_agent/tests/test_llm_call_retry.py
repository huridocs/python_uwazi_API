"""Offline tests for the bounded transient-retry runner (no mocks)."""

from __future__ import annotations

import asyncio

import pytest

from uwazi_admin_agent.use_cases.llm_call_retry import run_with_transient_retries


def _run(coro):
    return asyncio.run(coro)


def test_transient_failure_is_retried_and_the_result_returned() -> None:
    calls = {"n": 0}
    slept: list[float] = []

    async def call() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("ResponseError('too many 500 error responses')")
        return "ok"

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    result = _run(
        run_with_transient_retries(
            call,
            attempts=2,
            base_delay_seconds=1.5,
            label="test",
            sleep=fake_sleep,
        )
    )
    assert result == "ok"
    assert calls["n"] == 2
    assert slept == [1.5]


def test_deterministic_failure_is_not_retried() -> None:
    calls = {"n": 0}

    async def call() -> str:
        calls["n"] += 1
        raise ValueError("HTTP 400 Bad Request")

    with pytest.raises(ValueError, match="Bad Request"):
        _run(run_with_transient_retries(call, attempts=3, sleep=_noop))
    assert calls["n"] == 1


def test_transient_failure_propagates_after_the_last_attempt() -> None:
    calls = {"n": 0}

    async def call() -> str:
        calls["n"] += 1
        raise RuntimeError("503 Service Unavailable")

    with pytest.raises(RuntimeError, match="503"):
        _run(run_with_transient_retries(call, attempts=2, sleep=_noop))
    assert calls["n"] == 2


async def _noop(_delay: float) -> None:
    return None
