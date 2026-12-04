"""Bounded retry around a transient upstream call (LLM or Uwazi-backed tool).

The retry POLICY (what counts as transient, how long to wait) lives in
:mod:`uwazi_admin_agent.domain.transient_errors`; this module is the small async
runner that both the generation turn and the generated script's LLM helpers
share. It only retries failures the policy classifies as temporary: a
deterministic error (bad credentials, an unknown template, a malformed request)
propagates on the first attempt, so the operator is not kept waiting for a
failure retrying can never fix.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from loguru import logger

from uwazi_admin_agent.domain.transient_errors import is_transient_error, retry_delays

T = TypeVar("T")


async def run_with_transient_retries(
    call: Callable[[], Awaitable[T]],
    *,
    attempts: int = 2,
    base_delay_seconds: float = 2.0,
    label: str = "upstream call",
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> T:
    """Await ``call()``, retrying ONLY transient failures up to ``attempts`` total.

    ``sleep`` is injectable so the offline tests can assert the backoff schedule
    without waiting. The last failure is re-raised unchanged: the caller owns the
    operator-facing translation (see ``transient_failure_message``), and the raw
    exception keeps the traceback for the log.
    """
    delays = retry_delays(attempts, base_delay_seconds)
    nap = sleep or asyncio.sleep
    last_index = len(delays)
    for index in range(last_index + 1):
        try:
            return await call()
        except Exception as exc:  # noqa: BLE001 — the policy decides what is transient
            if index >= last_index or not is_transient_error(exc):
                raise
            delay = delays[index]
            logger.warning(
                "{} failed transiently ({}); retrying in {:.1f}s (attempt {}/{})",
                label,
                str(exc).splitlines()[0][:160],
                delay,
                index + 2,
                last_index + 1,
            )
            await nap(delay)
    raise AssertionError("unreachable: the loop returns or raises")  # pragma: no cover


__all__ = ["run_with_transient_retries"]
