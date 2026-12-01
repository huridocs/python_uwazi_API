"""Process-wide memory monitor: who is holding the RAM, right now.

The pass-level guard only sees the code paths it wraps. A real run grew to
14–18 GB while the offline simulation of the SAME pass stayed flat — so the
growth is somewhere the pass does not cover (the LLM generation turn, a tool
call, a vendor client) and we need to know WHERE, not guess.

This daemon thread samples the process RSS and, when it crosses a threshold,
writes a **stack dump of every live thread** to the log. The frames name the
function that is allocating/holding (``json.loads`` inside a tool result, a
pydantic-ai conversation buffer, the segmentation parser, ...), which is the
difference between "it grows" and "it grows HERE".

Cheap at rest: one procfs read per interval, no stack walking until a threshold
is crossed (``traceback.format_stack`` is the expensive part and only runs on
those few events). Stdlib only; the dump goes through loguru at WARNING.
"""

from __future__ import annotations

import sys
import threading
import time
import traceback

from loguru import logger

from uwazi_admin_agent.use_cases.pass_memory import current_rss_mb

#: RSS values (MiB) at which a thread dump is written, once each.
DEFAULT_THRESHOLDS_MB: tuple[int, ...] = (500, 1000, 1500, 2000, 3000, 4000, 6000, 8000)

#: Frames kept per thread, from the outermost call site (the allocating path is
#: usually near the top of the stack: a tool handler, a parser, a client call).
_FRAMES_PER_THREAD: int = 8


def _thread_names() -> dict[int, str]:
    """``{ident: name}`` for the live threads (pure-ish; reads threading state)."""
    return {thread.ident: thread.name for thread in threading.enumerate() if thread.ident is not None}


class MemoryMonitor(threading.Thread):
    """Sample RSS and dump every thread's stack when it crosses a threshold."""

    def __init__(
        self,
        thresholds_mb: tuple[int, ...] = DEFAULT_THRESHOLDS_MB,
        interval: float = 10.0,
        log_every_seconds: float = 120.0,
        step_mb: float = 250.0,
    ) -> None:
        super().__init__(name="memory-monitor", daemon=True)
        self._thresholds = sorted(threshold for threshold in thresholds_mb if threshold > 0)
        self._interval = max(0.05, interval)
        self._log_every = max(self._interval, log_every_seconds)
        self._step_mb = max(1.0, step_mb)
        self._stop_event = threading.Event()
        self._crossed: set[int] = set()
        self._last_log = 0.0
        self._last_rss = 0.0

    # --- thread body ----------------------------------------------------------

    def run(self) -> None:
        started = time.monotonic()
        self._last_log = started
        while not self._stop_event.wait(self._interval):
            try:
                self.sample()
            except Exception as exc:  # noqa: BLE001 - a monitor must never break the app
                logger.debug("memory monitor sample failed: {}", exc)

    def sample(self) -> float:
        """Read RSS, log the level, and dump the threads at a threshold (once)."""
        rss = current_rss_mb()
        now = time.monotonic()
        if rss - self._last_rss >= self._step_mb or now - self._last_log >= self._log_every:
            logger.info("memory: {:>6.0f} MB (monitor)", rss)
            self._last_rss = rss
            self._last_log = now
        for threshold in self._thresholds:
            if rss >= threshold and threshold not in self._crossed:
                self._crossed.add(threshold)
                self.dump(f"rss crossed {threshold} MB")
        return rss

    def dump(self, reason: str) -> None:
        """Log every live thread's current stack (the allocating path)."""
        names = _thread_names()
        logger.warning("memory monitor: {} — dumping {} thread stack(s)", reason, len(names))
        for ident, frame in sys._current_frames().items():
            name = names.get(ident, "?")
            stack = traceback.format_stack(frame, limit=_FRAMES_PER_THREAD)
            logger.warning("thread {!r} ({}):\n{}", name, ident, "".join(stack).rstrip())
        self._dump_tracemalloc()

    @staticmethod
    def _dump_tracemalloc(limit: int = 10) -> None:
        """The top allocation sites, when tracing was enabled (else a no-op)."""
        import tracemalloc

        if not tracemalloc.is_tracing():
            return
        snapshot = tracemalloc.take_snapshot()
        logger.warning("memory monitor: top allocations since tracing started")
        for stat in snapshot.statistics("lineno")[:limit]:
            logger.warning("  {}", stat)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=max(2.0, self._interval * 2))

    def __enter__(self) -> MemoryMonitor:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


__all__ = ["DEFAULT_THRESHOLDS_MB", "MemoryMonitor"]
