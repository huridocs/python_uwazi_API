"""Parent side of one task-creation worker process: queue, spawn, read, report.

Why a child process
-------------------
Generation + the planning pass are the largest allocators in the product. Run in
the long-lived web process, their freed pages stay in per-thread allocator
arenas (RSS never returned until a restart), and a runaway pass could OOM the
server and every operator's session with it. A short-lived worker exits when the
task is done, so the OS reclaims everything, and a crash or hard kill is
contained.

What lives here
---------------
- :class:`TaskCreationQueue` — a FIFO, bounded-slot admission queue. One task at
  a time by default: each pass can use a GB, and concurrent passes multiply the
  host footprint and Uwazi load. A queued task keeps its per-run claim and shows
  "Waiting to start" on the tasks table.
- :func:`run_task_in_worker` — the one call the wizard makes. It waits for a
  slot, spawns the worker, pumps its stage events into the run claim, enforces
  the outer timeout/hard-RSS backstop, and re-raises the SAME domain exceptions
  the old in-process call raised (:class:`GenerateError`,
  :class:`GenerationIncomplete`), so the UI's success/warning/failure branches
  stay unchanged.

The wire contract (stdin payload, stdout NDJSON, exit codes) lives in
:mod:`uwazi_admin_agent.drivers.web.task_protocol`; the child entry point is
:mod:`uwazi_admin_agent.drivers.web.task_worker`. Keep this module free of
NiceGUI imports: it is also exercised by offline tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from loguru import logger

from uwazi_admin_agent.configuration import (
    ROOT_PATH,
    TASK_HARD_MAX_RSS_MB,
    TASK_MAX_CONCURRENT,
    TASK_TIMEOUT_SECONDS,
)
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.use_cases.pass_memory import process_rss_mb

from ..task_protocol import (
    EVENT_ERROR,
    EVENT_RESULT,
    EVENT_STAGE,
    OUTCOME_INCOMPLETE,
    OUTCOME_INTERNAL,
    OUTCOME_MEMORY,
    OUTCOME_OK,
    TaskPayload,
    decode_event,
    encode_payload,
    outcome_for_exit,
)
from .models import GenerateError, GenerationIncomplete

#: How often the parent samples a worker's RSS for the hard-limit backstop.
_HARD_LIMIT_INTERVAL_SECONDS: float = 2.0
#: How long a terminated worker gets to exit before it is killed.
_TERMINATE_GRACE_SECONDS: float = 5.0
#: How long the parent waits for the worker's stderr pipe to drain after exit.
_STDERR_DRAIN_SECONDS: float = 5.0


# --- the request --------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    """Serialize a domain value for the payload (pydantic models included)."""
    if value is None:
        return None
    dump = getattr(value, "model_dump", None)
    return dump(mode="json") if callable(dump) else value


@dataclass(frozen=True)
class TaskRequest:
    """Everything ONE task-creation worker needs.

    Model-valued fields stay typed here and are serialized in :meth:`payload`; the
    worker reconstructs them with their own ``model_validate`` so the domain
    models remain the single validation authority.
    """

    url: str
    name: str
    prompt: str
    user: str
    password: str
    connect_sid: str = ""
    validated_prompt: str | None = None
    budget: LlmBudget | None = None
    validation_config: ValidationConfig | None = None
    task_scope: TaskScopeConfig | None = None
    entity_dates: EntityDateScope | None = None
    script_llm: ScriptLlmConfig | None = None
    prompt_rebuild_allowed: bool = True

    def payload(self) -> TaskPayload:
        """The JSON-shaped stdin document (secrets travel over the pipe, not argv)."""
        return {
            "url": self.url,
            "name": self.name,
            "prompt": self.prompt,
            "user": self.user,
            "password": self.password,
            "validated_prompt": self.validated_prompt,
            "budget": _jsonable(self.budget),
            "validation_config": _jsonable(self.validation_config),
            "task_scope": _jsonable(self.task_scope),
            "entity_dates": _jsonable(self.entity_dates),
            "script_llm": _jsonable(self.script_llm),
            "connect_sid": self.connect_sid,
            "prompt_rebuild_allowed": self.prompt_rebuild_allowed,
        }


@dataclass(frozen=True)
class TaskOutcome:
    """What the worker reported (or what its exit code implied)."""

    outcome: str
    message: str = ""


# --- queue --------------------------------------------------------------------


def waiting_note(tasks_ahead: int) -> str:
    """The claim note a queued task shows on the tasks table (pure)."""
    if tasks_ahead <= 0:
        return "Waiting to start — the current task is still running"
    noun = "task" if tasks_ahead == 1 else "tasks"
    return f"Waiting to start — {tasks_ahead} {noun} ahead"


class TaskCreationQueue:
    """FIFO admission for task-creation workers, capped at ``max_concurrent``.

    Lives on the web event loop (the wizard's background tasks). A waiter that
    is cancelled while queued leaves its future in the deque; :meth:`release`
    skips done futures, so a cancelled waiter can never consume a slot. A waiter
    that was already handed the slot and is then cancelled passes it on.
    """

    def __init__(self, max_concurrent: int) -> None:
        self._max = max(1, int(max_concurrent))
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def active(self) -> int:
        """Slots currently held (running or handed to a waiter)."""
        return self._active

    async def acquire(self, on_wait: Callable[[int], None] | None = None) -> None:
        """Take a slot, waiting in FIFO order when all slots are busy.

        ``on_wait(tasks_ahead)`` is called once if the caller has to wait, with
        the number of queued tasks ahead of it (0 = next to start).
        """
        loop = asyncio.get_running_loop()
        if not self._waiters and self._active < self._max:
            self._active += 1
            return
        future: asyncio.Future[None] = loop.create_future()
        self._waiters.append(future)
        if on_wait is not None:
            try:
                on_wait(max(0, len(self._waiters) - 1))
            except Exception:  # noqa: BLE001 — display text must not break admission
                logger.exception("task queue wait callback failed")
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                # The slot was handed over just before cancellation: pass it on.
                self.release()
            else:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(future)
            raise

    def release(self) -> None:
        """Release a slot (or hand it directly to the next waiter)."""
        while self._waiters:
            future = self._waiters.popleft()
            if future.done():
                continue
            future.set_result(None)
            return
        self._active = max(0, self._active - 1)


_QUEUE = TaskCreationQueue(TASK_MAX_CONCURRENT)


def creation_queue() -> TaskCreationQueue:
    """The process-wide task-creation queue (one loop: the web app's)."""
    return _QUEUE


# --- public entry point -------------------------------------------------------


async def run_task_in_worker(
    request: TaskRequest,
    *,
    on_stage: Callable[[str], None],
    on_wait: Callable[[int], None] | None = None,
) -> None:
    """Run ONE task creation in a child process (waiting for a free slot first).

    Raises :class:`GenerationIncomplete` when the planning pass stopped early but
    kept rows, and :class:`GenerateError` for every other failure — exactly the
    contract the wizard's ``_do_generate`` already handles.
    """
    queue = creation_queue()
    await queue.acquire(on_wait)
    try:
        on_stage("Starting the task worker…")
        try:
            outcome = await _run_worker(request, on_stage)
        except GenerateError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a supervisor bug must not leak as an opaque error
            logger.exception("could not run the task worker for run={!r}", request.name)
            raise GenerateError(f"could not start the task worker: {exc}") from exc
    finally:
        queue.release()
    logger.info("task worker run={!r} outcome={}", request.name, outcome.outcome)
    raise_for_outcome(outcome)


def raise_for_outcome(outcome: TaskOutcome) -> None:
    """Translate the worker's terminal outcome into the domain exception (or return)."""
    if outcome.outcome == OUTCOME_OK:
        return
    message = outcome.message.strip() or _default_failure_message(outcome.outcome, 1)
    if outcome.outcome == OUTCOME_INCOMPLETE:
        raise GenerationIncomplete(message)
    raise GenerateError(message)


def _default_failure_message(outcome: str, returncode: int) -> str:
    """An operator-facing sentence for an outcome that carried no text (pure)."""
    if outcome == OUTCOME_MEMORY:
        return (
            "the task worker reached its memory ceiling and was stopped. The rows it had already "
            "saved are in the review table; re-run with a smaller scope if it aborted before the plan finished."
        )
    if outcome == OUTCOME_INCOMPLETE:
        return "the planning pass stopped early; the rows it recorded so far were kept."
    if outcome == OUTCOME_INTERNAL:
        return f"the task worker stopped unexpectedly (exit code {returncode}). See the run's worker.log for the traceback."
    return f"the task worker failed (exit code {returncode}). See the run's worker.log for details."


# --- child lifecycle ----------------------------------------------------------


def _worker_environment() -> dict[str, str]:
    """The parent's env plus an import path that works from a source checkout.

    The Docker image already sets ``PYTHONPATH=/app/src``; a local ``uv run``
    installs the package, but prepending ``src/`` makes a raw checkout work too
    without changing any deployment.
    """
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    # The worker's PDEATHSIG setup cannot use ``getppid() == 1`` to detect an
    # orphan: inside a container the web process (its parent) IS PID 1.
    env["UWAZI_TASK_PARENT_PID"] = str(os.getpid())
    src = ROOT_PATH / "src"
    if src.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join([str(src), existing]) if existing else str(src)
    return env


async def _spawn(request: TaskRequest) -> asyncio.subprocess.Process:
    """Start the worker module in its own process group (so cancel can reach it)."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uwazi_admin_agent.drivers.web.task_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(ROOT_PATH),
        env=_worker_environment(),
        start_new_session=True,
    )


async def _send_payload(proc: asyncio.subprocess.Process, request: TaskRequest) -> None:
    """Write the one stdin document and close it (the worker reads until EOF)."""
    if proc.stdin is None:
        raise GenerateError("the task worker was started without a stdin pipe")
    try:
        proc.stdin.write(encode_payload(request.payload()))
        await proc.stdin.drain()
    finally:
        proc.stdin.close()


async def _pump_stderr(stream: asyncio.StreamReader, tail: deque[str]) -> None:
    """Forward the worker's log lines (docker logs) and keep the last few."""
    while True:
        raw = await stream.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        tail.append(line)
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except OSError:
            return


async def _pump_events(
    stream: asyncio.StreamReader,
    on_stage: Callable[[str], None],
    terminal: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Read stdout until EOF; record terminal events in ``terminal`` as they arrive.

    The holder matters on a timeout: a worker can report its terminal error and
    then fail to exit (a stuck atexit handler, a native thread). Reading to EOF
    would lose that report when the parent cancels the reader; the holder lets
    the supervisor still use the worker's own explanation.
    """
    while True:
        raw = await stream.readline()
        if not raw:
            return terminal[-1] if terminal else None
        event = decode_event(raw.decode("utf-8", errors="replace"))
        if event is None:
            logger.debug("task worker wrote a non-protocol line to stdout; ignoring it")
            continue
        if event["event"] == EVENT_STAGE:
            try:
                on_stage(str(event.get("stage") or ""))
            except Exception:  # noqa: BLE001 — a UI note must not stop the reader
                logger.exception("task worker stage callback failed")
            continue
        if event["event"] in (EVENT_RESULT, EVENT_ERROR):
            terminal.append(event)
            # Keep reading: the worker may still be flushing. EOF is the real
            # end; the holder preserves the report if we have to time it out.


async def _watch_hard_limit(proc: asyncio.subprocess.Process, reason: dict[str, str]) -> None:
    """Last-resort RSS monitor for a worker that ignores its own guard."""
    while proc.returncode is None:
        await asyncio.sleep(_HARD_LIMIT_INTERVAL_SECONDS)
        if proc.returncode is not None:
            return
        rss = process_rss_mb(proc.pid)
        if rss is None or rss < TASK_HARD_MAX_RSS_MB:
            continue
        reason["kind"] = "memory"
        reason["message"] = (
            f"the task worker exceeded the host's hard memory ceiling ({TASK_HARD_MAX_RSS_MB} MB) "
            "and was stopped before it could report."
        )
        logger.error(
            "task worker pid={} rss={:.0f} MB >= hard limit {} MB; terminating",
            proc.pid,
            rss,
            TASK_HARD_MAX_RSS_MB,
        )
        await _terminate(proc)
        return


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """Terminate, then kill, a worker that is still running."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), _TERMINATE_GRACE_SECONDS)
        return
    except asyncio.TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await proc.wait()


async def _drain_task(task: asyncio.Task[Any]) -> None:
    """Let a pump finish (or cancel it) without leaking a pending task."""
    try:
        await asyncio.wait_for(task, _STDERR_DRAIN_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()


def _outcome_from(
    event: dict[str, Any] | None,
    returncode: int,
    reason: dict[str, str],
    tail: deque[str],
    name: str,
) -> TaskOutcome:
    """Turn the last event (or the absence of one) into a terminal outcome."""
    if event is not None:
        outcome = str(event.get("outcome") or OUTCOME_INTERNAL)
        message = str(event.get("message") or "").strip()
        traceback_text = event.get("traceback")
        if traceback_text:
            logger.error("task worker traceback run={!r}:\n{}", name, traceback_text)
        if outcome == OUTCOME_OK:
            return TaskOutcome(OUTCOME_OK)
        if outcome == OUTCOME_INTERNAL:
            # A raw traceback is support material, not an operator sentence.
            logger.error("task worker internal failure run={!r}: {}", name, message)
            return TaskOutcome(outcome, _default_failure_message(outcome, returncode))
        return TaskOutcome(outcome, message or _default_failure_message(outcome, returncode))
    if reason:
        outcome = OUTCOME_MEMORY if reason.get("kind") == "memory" else OUTCOME_INTERNAL
        return TaskOutcome(outcome, reason["message"])
    outcome = outcome_for_exit(returncode)
    logger.error(
        "task worker exited without a terminal event run={!r} code={}; last output:\n{}",
        name,
        returncode,
        "\n".join(tail),
    )
    return TaskOutcome(outcome, _default_failure_message(outcome, returncode))


async def _run_worker(request: TaskRequest, on_stage: Callable[[str], None]) -> TaskOutcome:
    """Spawn, feed, supervise and collect ONE worker; always leaves it dead."""
    proc = await _spawn(request)
    logger.info("task worker started run={!r} pid={}", request.name, proc.pid)
    stderr_tail: deque[str] = deque(maxlen=25)
    reason: dict[str, str] = {}
    stderr_task = asyncio.create_task(_pump_stderr(proc.stderr, stderr_tail))  # type: ignore[arg-type]
    limit_task = asyncio.create_task(_watch_hard_limit(proc, reason)) if TASK_HARD_MAX_RSS_MB > 0 else None
    event: dict[str, Any] | None = None
    terminal: list[dict[str, Any]] = []
    try:
        try:
            await _send_payload(proc, request)
            event = await asyncio.wait_for(
                _pump_events(proc.stdout, on_stage, terminal),  # type: ignore[arg-type]
                timeout=TASK_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            reason["kind"] = "internal"
            reason["message"] = f"the task worker exceeded {TASK_TIMEOUT_SECONDS:.0f}s and was stopped."
            logger.error("task worker run={!r} exceeded {}s; terminating", request.name, TASK_TIMEOUT_SECONDS)
            await _terminate(proc)
        except (BrokenPipeError, ConnectionResetError) as exc:
            reason["kind"] = "internal"
            reason["message"] = f"could not deliver the task payload to the worker: {exc}"
            await _terminate(proc)
        returncode = await proc.wait()
        await _drain_task(stderr_task)
        if event is None and terminal:
            event = terminal[-1]
        outcome = _outcome_from(event, returncode, reason, stderr_tail, request.name)
        logger.info("task worker exited run={!r} code={} outcome={}", request.name, returncode, outcome.outcome)
        return outcome
    finally:
        if limit_task is not None:
            limit_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await limit_task
        if proc.returncode is None:
            await _terminate(proc)
        if not stderr_task.done():
            await _drain_task(stderr_task)


__all__ = [
    "TaskCreationQueue",
    "TaskOutcome",
    "TaskRequest",
    "creation_queue",
    "raise_for_outcome",
    "run_task_in_worker",
    "waiting_note",
]
