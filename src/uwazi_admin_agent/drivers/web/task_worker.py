"""Task-creation worker process (started by ``run_service/task_runner.py``).

This module is an ENTRY POINT, not a library: it exists so that generation and
the planning pass run in a process that exits when the task is done. Every
allocator page the pass touched is returned to the OS at that moment, and a
runaway pass cannot take the web server's sessions down with it. See
:mod:`uwazi_admin_agent.drivers.web.task_protocol` for the wire contract.

The flow is intentionally linear and easy to audit:

1. opt into dying with the parent (Linux ``PR_SET_PDEATHSIG``) BEFORE importing
   the application, so an orphaned worker cannot keep running (and spending LLM
   tokens) after the web process is gone;
2. reserve stdout for the protocol and point Python's ``stdout`` at stderr, so
   a stray ``print`` anywhere in the pass cannot corrupt the parent's reader;
3. read and validate the one JSON payload from stdin, with no application
   imports yet;
4. set up per-run logging (``runs/<name>/worker.log``) and stdin's credentials;
5. import the generation use case, anchor its memory guard to THIS process's
   fresh baseline, then run it;
6. report exactly one terminal ``result``/``error`` event and exit with the
   matching protocol code.

Everything operator-facing about the task's WORK (manifest status, suggestions,
partial rows) is still written to disk by the normal use case, so a worker exit
is not a special code path in the domain.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import traceback
from typing import Any

from .task_protocol import (
    EVENT_ERROR,
    EVENT_RESULT,
    EVENT_STAGE,
    EXIT_FAILED,
    EXIT_INCOMPLETE,
    EXIT_INTERNAL,
    EXIT_MEMORY,
    EXIT_OK,
    EXIT_USAGE,
    OUTCOME_FAILED,
    OUTCOME_INCOMPLETE,
    OUTCOME_INTERNAL,
    OUTCOME_MEMORY,
    OUTCOME_OK,
    TaskPayload,
    decode_payload,
    encode_event,
)

#: Cap on a traceback sent to the parent (the full one is in worker.log).
_TRACEBACK_LIMIT: int = 20_000
#: The parent passes its PID so a worker can tell "my parent is gone" from
#: "my parent IS PID 1", which is the normal case inside a container.
_PARENT_PID_ENV: str = "UWAZI_TASK_PARENT_PID"


class _Emit:
    """Write protocol events to the reserved stdout, from ANY thread.

    ``on_stage`` is invoked from the pass's worker threads as well as the loop
    thread; a lock keeps two JSON lines from interleaving. A closed pipe (the
    parent died) is not an error the worker should crash on: the process is
    about to be discarded.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._closed = False

    def event(self, name: str, **fields: Any) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._stream.write(encode_event(name, **fields) + "\n")
                self._stream.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self._closed = True

    def stage(self, stage: str) -> None:
        text = str(stage or "").strip()
        if not text:
            return
        self.event(EVENT_STAGE, stage=text)


def _die_with_parent() -> None:
    """Ask Linux to SIGTERM this worker when its parent dies.

    Best effort: non-Linux hosts simply keep the parent-side terminate/kill in
    ``task_runner`` as the only guard. Called before the application imports.

    The parent's PID is passed in the environment rather than inferred from
    ``getppid() == 1``: inside a container the WEB PROCESS IS PID 1, so that
    check would make every worker exit immediately. Comparing against the
    recorded PID still catches the race where the parent died before ``prctl``.
    """
    expected_parent = _parent_pid()
    if sys.platform != "linux":
        return
    try:
        import ctypes
        import signal

        libc = ctypes.CDLL(None, use_errno=True)
        pr_set_pdeathsig = 1
        if libc.prctl(pr_set_pdeathsig, int(signal.SIGTERM), 0, 0, 0) != 0:
            return
        if expected_parent > 0 and os.getppid() != expected_parent:
            raise SystemExit(EXIT_INTERNAL)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 — a missing prctl must not stop the worker
        return


def _parent_pid() -> int:
    """The PID the web parent passed at spawn (0 = a manual/CLI invocation)."""
    raw = os.environ.get(_PARENT_PID_ENV, "").strip()
    try:
        return int(raw) if raw else 0
    except ValueError:
        return 0


def _setup_logging(url: str, name: str) -> Any:
    """Route the worker's loguru output to stderr and ``runs/<name>/worker.log``.

    stderr is the channel the parent forwards to the container log; the file is
    the per-run record that survives log rotation and is addressable by support.
    A fresh process has its own sinks, so nothing here collides with the web
    process's shared rotating log file.
    """
    from loguru import logger

    from uwazi_admin_agent.configuration import INSTANCE_IDS_DIR
    from uwazi_admin_agent.domain.instance_paths import instance_paths

    run_dir = instance_paths(url, INSTANCE_IDS_DIR).runs_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    fmt = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <7} | {name}:{line} - {message}"
    logger.remove()
    logger.add(sys.stderr, level="INFO", format=fmt, backtrace=False, diagnose=False, enqueue=False)
    logger.add(
        run_dir / "worker.log",
        level="INFO",
        format=fmt,
        rotation="50 MB",
        retention=2,
        enqueue=False,
        backtrace=False,
        diagnose=False,
    )
    logger.info("task worker pid={} run={!r} url={}", os.getpid(), name, url)
    return logger


def _seed_login_session(payload: TaskPayload, logger: Any) -> None:
    """Hand the worker the Uwazi session the web login already proved.

    Re-posting ``/api/login`` from a fresh process is impossible for a 2FA
    account once the 6-digit code expired; the parent therefore passes the
    cached ``connect.sid``. Without one (the cache was cold), the worker falls
    back to a normal login and a 2FA instance will reject it with a message the
    operator can act on.
    """
    from uwazi_api.adapters.login_session_cache import remember_login_session

    connect_sid = str(payload.get("connect_sid") or "").strip()
    if connect_sid:
        remember_login_session(payload["url"], payload["user"], payload["password"], connect_sid)
        logger.info("task worker reusing the web session's Uwazi cookie")
        return
    logger.warning("task worker has no cached Uwazi session; it will log in with the supplied credentials")


def _arguments(payload: TaskPayload) -> dict[str, Any]:
    """Rebuild the typed ``create_and_generate`` arguments from the JSON payload."""
    from uwazi_admin_agent.domain.entity_dates import EntityDateScope
    from uwazi_admin_agent.domain.llm_budget import LlmBudget
    from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig
    from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
    from uwazi_admin_agent.domain.validation import ValidationConfig

    def model(model_type: Any, data: Any, field: str) -> Any:
        if data is None:
            return None
        try:
            return model_type.model_validate(data)
        except Exception as exc:  # noqa: BLE001 — a bad field is a usage error
            raise ValueError(f"invalid {field}: {exc}") from exc

    return {
        "url": payload["url"],
        "name": payload["name"],
        "prompt": payload["prompt"],
        "user": payload["user"],
        "password": payload["password"],
        "validated_prompt": payload.get("validated_prompt"),
        "budget": model(LlmBudget, payload.get("budget"), "budget"),
        "validation_config": model(ValidationConfig, payload.get("validation_config"), "validation_config"),
        "task_scope": model(TaskScopeConfig, payload.get("task_scope"), "task_scope"),
        "entity_dates": model(EntityDateScope, payload.get("entity_dates"), "entity_dates"),
        "script_llm": model(ScriptLlmConfig, payload.get("script_llm"), "script_llm"),
        "prompt_rebuild_allowed": bool(payload.get("prompt_rebuild_allowed", True)),
    }


def _report_failure(emit: _Emit, logger: Any, outcome: str, message: str, exc: BaseException | None = None) -> None:
    """Log the failure and send its terminal protocol event (one place, one shape)."""
    detail = message.strip() or f"{type(exc).__name__ if exc is not None else 'error'}"
    if outcome == OUTCOME_INTERNAL and exc is not None:
        logger.opt(exception=exc).error("task worker failed: {}", detail)
    else:
        logger.error("task worker failed: {}", detail)
    fields: dict[str, Any] = {"outcome": outcome, "message": detail}
    if outcome == OUTCOME_INTERNAL:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc is not None else ""
        if tb:
            fields["traceback"] = tb[-_TRACEBACK_LIMIT:]
    emit.event(EVENT_ERROR, **fields)


def _run(payload: TaskPayload, emit: _Emit) -> int:
    """Set up the worker and run the ONE task this process was started for."""
    from uwazi_admin_agent.domain.run_name import validate_run_name

    name = validate_run_name(payload["name"])  # path segment: validate before logging
    logger = _setup_logging(payload["url"], name)
    _seed_login_session(payload, logger)
    arguments = _arguments(payload)

    # Import the pass BEFORE anchoring the baseline: its imports are part of the
    # worker's starting footprint, not part of the pass's own growth.
    from uwazi_admin_agent.drivers.web.run_service.generation import create_and_generate
    from uwazi_admin_agent.drivers.web.run_service.models import GenerateError, GenerationIncomplete
    from uwazi_admin_agent.use_cases.pass_memory import (
        PassMemoryExceeded,
        configure_pass_memory_budget,
        rss_report,
    )

    configure_pass_memory_budget()
    rss_report("task worker started")

    try:
        asyncio.run(create_and_generate(on_stage=emit.stage, **arguments))
    except GenerationIncomplete as exc:
        # The planning pass stopped early, but the rows it recorded are a real
        # review table. The parent shows a WARNING, not a failure.
        _report_failure(emit, logger, OUTCOME_INCOMPLETE, str(exc), exc)
        return EXIT_INCOMPLETE
    except PassMemoryExceeded as exc:
        _report_failure(emit, logger, OUTCOME_MEMORY, str(exc), exc)
        return EXIT_MEMORY
    except GenerateError as exc:
        # Expected, operator-facing failures: the manifest/rows are already
        # persisted by the use case and the message is safe to show.
        _report_failure(emit, logger, OUTCOME_FAILED, str(exc), exc)
        return EXIT_FAILED
    except BaseException as exc:  # noqa: BLE001 — a worker must always report
        _report_failure(emit, logger, OUTCOME_INTERNAL, f"{type(exc).__name__}: {exc}", exc)
        return EXIT_INTERNAL

    rss_report("task worker finished")
    logger.info("task worker completed run={!r}", name)
    emit.event(EVENT_RESULT, outcome=OUTCOME_OK)
    return EXIT_OK


def main() -> int:
    """Entry point used by ``python -m ...task_worker`` (see the module docstring)."""
    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # reserve the real stdout for the protocol
    emit = _Emit(protocol_out)
    _die_with_parent()

    try:
        payload = decode_payload(sys.stdin.read())
    except (ValueError, OSError) as exc:
        emit.event(EVENT_ERROR, outcome=OUTCOME_INTERNAL, message=f"invalid task payload: {exc}")
        return EXIT_USAGE

    try:
        return _run(payload, emit)
    except (ValueError, OSError) as exc:
        emit.event(EVENT_ERROR, outcome=OUTCOME_INTERNAL, message=f"the task worker could not start: {exc}")
        return EXIT_USAGE
    except BaseException as exc:  # noqa: BLE001 — preserve an actionable failure
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-_TRACEBACK_LIMIT:]
        emit.event(
            EVENT_ERROR,
            outcome=OUTCOME_INTERNAL,
            message=f"{type(exc).__name__}: {exc}",
            traceback=tb,
        )
        return EXIT_INTERNAL


if __name__ == "__main__":
    raise SystemExit(main())
