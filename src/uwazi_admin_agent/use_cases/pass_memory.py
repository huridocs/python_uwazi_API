"""The pass's own memory ceiling: abort cleanly BEFORE the host OOM killer fires.

A planning/validation pass executes an LLM-written script in this process. The
script decides how much of the instance it holds at once, and a greedy one (the
whole scope passed to a bulk read helper) can grow until the kernel kills the
server — taking every operator's session with it, mid-pass, losing every row.

:func:`check_pass_memory` is called from the read helpers between batches and
from the dry-run recorder. Above :data:`~uwazi_admin_agent.configuration.PASS_MAX_RSS_MB`
it raises :class:`PassMemoryExceeded`, which the prediction pass treats like a
budget halt: the pass row goes ``ABORTED`` with the reason and every row recorded
so far is merged into the review table. Nothing is killed; the operator gets the
partial plan plus an explanation instead of a dead site.

RSS is read from ``/proc/self/status`` (the INSTANTANEOUS resident set, which is
what the OOM killer sees) and falls back to ``resource.getrusage``'s peak on
platforms without procfs. Stdlib only; no I/O beyond one small file read.
"""

from __future__ import annotations

import sys
import threading

from loguru import logger

from uwazi_admin_agent.configuration import PASS_MAX_GROWTH_MB, PASS_MAX_RSS_MB

try:  # Windows has no ``resource`` module; the guard then relies on procfs only.
    import resource as _resource
except ImportError:  # pragma: no cover - Windows
    _resource = None  # type: ignore[assignment]

_PROC_STATUS = "/proc/self/status"
_RSS_HEADER = "VmRSS:"

#: The message the watchdog's injected exception carries. ``PyThreadState_SetAsyncExc``
#: raises a CLASS (instances cannot be injected), so the default text must already
#: be operator-facing: an empty ``str(exc)`` made a memory abort surface as
#: "Generation failed: " with no explanation.
_DEFAULT_CEILING_MESSAGE = (
    "the pass reached its memory ceiling and was stopped; the rows recorded so far were kept. "
    "Re-run with a smaller scope, or let the script read one batch at a time."
)


class PassMemoryExceeded(RuntimeError):
    """The pass reached its RSS ceiling; the caller keeps the rows and aborts."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message or _DEFAULT_CEILING_MESSAGE)


# A task worker configures this ONCE, at start, with the RSS it began from. The
# effective ceiling is then ``min(absolute, baseline + growth)``. In the CLI and
# in unit tests the baseline stays unset, so the absolute ceiling is used exactly
# as before.
_BASELINE_MB: float | None = None
_GROWTH_MB: int | None = None


def configure_pass_memory_budget(*, growth_mb: int | None = None, baseline_mb: float | None = None) -> None:
    """Anchor the guard to this process's starting RSS (call once, before a pass).

    ``growth_mb`` defaults to :data:`~uwazi_admin_agent.configuration.PASS_MAX_GROWTH_MB`;
    ``0`` disables the growth bound. ``baseline_mb`` defaults to the live RSS.
    """
    global _BASELINE_MB, _GROWTH_MB
    _BASELINE_MB = current_rss_mb() if baseline_mb is None else baseline_mb
    _GROWTH_MB = PASS_MAX_GROWTH_MB if growth_mb is None else growth_mb


def reset_pass_memory_budget() -> None:
    """Drop the baseline (the absolute ceiling applies again; used by tests)."""
    global _BASELINE_MB, _GROWTH_MB
    _BASELINE_MB = None
    _GROWTH_MB = None


def pass_memory_limit_mb() -> int:
    """The effective ceiling in MiB for THIS process (pure once configured)."""
    if _BASELINE_MB is None or _GROWTH_MB is None or _GROWTH_MB <= 0:
        return PASS_MAX_RSS_MB
    growth_limit = int(_BASELINE_MB + _GROWTH_MB)
    if PASS_MAX_RSS_MB <= 0:
        return growth_limit
    return min(PASS_MAX_RSS_MB, growth_limit)


def _status_rss_mb(path: str) -> float | None:
    """Instantaneous RSS in MiB from one procfs status file (pure I/O)."""
    try:
        with open(path, encoding="ascii", errors="replace") as status:
            for line in status:
                if line.startswith(_RSS_HEADER):
                    # "VmRSS:\t  123456 kB"
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_rss_mb() -> float | None:
    """This process's instantaneous RSS in MiB, or None when procfs is unavailable."""
    return _status_rss_mb(_PROC_STATUS)


def process_rss_mb(pid: int) -> float | None:
    """Another process's RSS in MiB (Linux procfs), or None when unreadable.

    The web parent uses this only as a last-resort monitor of a task worker that
    ignores its own guard. Non-Linux hosts return None.
    """
    if pid <= 0:
        return None
    return _status_rss_mb(f"/proc/{pid}/status")


def _peak_rss_mb() -> float:
    """Peak RSS in MiB via getrusage (KiB on Linux, bytes on macOS); 0 when unknown.

    The platform is tested EXPLICITLY: the old KiB-vs-bytes heuristic divided a
    sub-1 GB macOS reading by 1024, which looked like a huge number and could
    abort a healthy process (or, on Windows, crash the import).
    """
    if _resource is None:  # pragma: no cover - Windows
        return 0.0  # type: ignore[unreachable]
    peak = float(_resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss)
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def current_rss_mb() -> float:
    """The process's current RSS in MiB (peak when procfs is unavailable)."""
    instant = _proc_rss_mb()
    return instant if instant is not None else _peak_rss_mb()


def memory_limit_reached(limit_mb: int | None = None, rss_mb: float | None = None) -> bool:
    """True when ``rss_mb`` (default: the live RSS) has reached ``limit_mb`` (pure).

    ``limit_mb <= 0`` disables the guard. Split from :func:`check_pass_memory`
    so the decision is testable without touching the real process.
    """
    limit = pass_memory_limit_mb() if limit_mb is None else limit_mb
    if limit <= 0:
        return False
    rss = current_rss_mb() if rss_mb is None else rss_mb
    return rss >= limit


def check_pass_memory(limit_mb: int | None = None) -> None:
    """Raise :class:`PassMemoryExceeded` when the process has reached its ceiling.

    Cheap enough to call between batches (one small procfs read); the message is
    operator-facing and lands in the pass row's ``error`` column.
    """
    limit = pass_memory_limit_mb() if limit_mb is None else limit_mb
    rss = current_rss_mb()
    if memory_limit_reached(limit, rss):
        raise PassMemoryExceeded(
            f"the pass reached its memory ceiling ({rss:.0f} MB resident, limit {limit} MB). "
            "The rows recorded so far were kept. Re-run with a smaller scope, or let the "
            "script read one batch at a time (get_page_text_parallel / iterate the lazy "
            "bulk results) instead of materialising the whole scope."
        )


def rss_report(stage: str) -> float:
    """Log the current RSS at a named pipeline stage (returns it, in MiB).

    A growth curve with no phase marker is undiagnosable: this makes the log
    say where the process stood before and after each stage (LLM generation,
    script committed, scan start/finish, table build).
    """
    rss = current_rss_mb()
    logger.info("memory: {:>6.0f} MB at {}", rss, stage)
    return rss


def _inject_async_exception(thread_id: int, exc_type: type[BaseException]) -> None:
    """Raise ``exc_type`` in another Python thread at its next bytecode (CPython only)."""
    import ctypes

    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), ctypes.py_object(exc_type))
    if res > 1:  # pragma: no cover - defensive: more than one state matched
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), None)


class PassMemoryWatchdog:
    """Kill a running pass from OUTSIDE the script when its RSS crosses the ceiling.

    The in-band checks (read helpers, recorder) cannot see a script that grows
    its own structures without calling either. A real run reached 18 GB and was
    stopped only by the operator. This watchdog samples the process every second
    and injects :class:`PassMemoryExceeded` into the SCRIPT's thread, which the
    pass already treats as a safe abort (rows recorded so far are kept).

    Daemon thread; ``stop()`` joins it. The injected exception may land at any
    bytecode in that thread, which is exactly what makes it unavoidable.
    """

    def __init__(self, limit_mb: int | None = None, interval: float = 1.0) -> None:
        self._limit_mb: int = pass_memory_limit_mb() if limit_mb is None else limit_mb
        self._interval: float = max(0.1, interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._target: int | None = None

    def start(self, thread_id: int | None = None) -> "PassMemoryWatchdog":
        self._target = threading.get_ident() if thread_id is None else thread_id
        self._thread = threading.Thread(target=self._run, name="pass-memory-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2.0, self._interval * 2))

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if self._limit_mb <= 0 or self._target is None:
                return
            rss = current_rss_mb()
            if rss < self._limit_mb:
                continue
            logger.error(
                "memory watchdog: {:.0f} MB >= {} MB — aborting the script thread {!r}",
                rss,
                self._limit_mb,
                self._target,
            )
            _inject_async_exception(self._target, PassMemoryExceeded)
            return

    def __enter__(self) -> "PassMemoryWatchdog":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


__all__ = [
    "PassMemoryExceeded",
    "PassMemoryWatchdog",
    "check_pass_memory",
    "configure_pass_memory_budget",
    "current_rss_mb",
    "memory_limit_reached",
    "pass_memory_limit_mb",
    "process_rss_mb",
    "reset_pass_memory_budget",
    "rss_report",
]
