"""Pure tests for the pass memory ceiling (the live RSS read is the only I/O)."""

from __future__ import annotations

import threading
import time

import pytest

from uwazi_admin_agent.use_cases.pass_memory import (
    PassMemoryExceeded,
    PassMemoryWatchdog,
    check_pass_memory,
    current_rss_mb,
    memory_limit_reached,
)


def test_the_process_has_a_positive_resident_set() -> None:
    assert current_rss_mb() > 0


def test_disabled_limit_never_trips() -> None:
    assert memory_limit_reached(0, rss_mb=10_000) is False


def test_limit_is_inclusive() -> None:
    assert memory_limit_reached(100, rss_mb=100) is True
    assert memory_limit_reached(100, rss_mb=99.9) is False


def test_disabled_guard_does_not_raise() -> None:
    check_pass_memory(0)


def test_a_tiny_limit_raises_the_dedicated_error() -> None:
    with pytest.raises(PassMemoryExceeded) as caught:
        check_pass_memory(1)  # no real process fits in 1 MiB
    message = str(caught.value)
    assert "memory ceiling" in message
    assert "rows recorded so far were kept" in message


def test_watchdog_stays_quiet_below_the_ceiling() -> None:
    watchdog = PassMemoryWatchdog(limit_mb=10_000_000, interval=0.01)
    watchdog.start()
    time.sleep(0.05)
    watchdog.stop()  # stopping a quiet watchdog must always return


def test_watchdog_injects_the_abort_into_the_target_thread() -> None:
    """A script loop that never calls a guarded helper is still stoppable."""
    seen: list[str] = []

    def work() -> None:
        try:
            while True:
                sum(range(1000))
        except PassMemoryExceeded:
            seen.append("aborted")

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    watchdog = PassMemoryWatchdog(limit_mb=1, interval=0.01)  # 1 MiB: every real process is over
    watchdog.start(worker.ident)
    worker.join(timeout=5)
    watchdog.stop()
    assert seen == ["aborted"]
