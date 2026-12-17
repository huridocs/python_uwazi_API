"""Wire protocol for ONE task-creation worker process.

Task creation runs in a short-lived child process for a hard reason: generation
and the planning pass build very large object graphs. In the long-lived web
process those objects are freed but their pages stay in the per-thread allocator
arenas, so RSS never returns to baseline (only a restart reclaimed it), and a
runaway pass could take every operator's session down with it. A child process
returns every page when it exits, by construction.

Transport (deliberately boring and dependency-free):

- **stdin**: one JSON object, the :class:`TaskPayload`. Secrets (the Uwazi
  password and the cached ``connect.sid``) travel here, never on argv: command
  lines are visible to other processes.
- **stdout**: newline-delimited JSON events (:func:`encode_event`). Nothing else
  may write to stdout; the worker immediately redirects Python's ``sys.stdout``
  to stderr so a stray ``print`` cannot corrupt the channel. The generated
  script's own output is already captured by ``run_script_sync``.
- **stderr**: the worker's loguru output. The parent forwards it to its own
  stderr (so ``docker logs`` keeps working) and keeps the tail for failure
  messages.
- **exit code**: the stable half of the protocol (:data:`EXIT_OK` etc.). The
  parent trusts the last ``result``/``error`` event when there is one, and falls
  back to the exit code when the worker died before it could report (a crash,
  the OS OOM killer, the parent's hard kill).

This module imports only the standard library: the worker must start and read
its payload before importing the rest of the application (that keeps the
PDEATHSIG setup early and the protocol channel impossible to pollute).
"""

from __future__ import annotations

import json
from typing import Any, TypedDict

# --- exit codes ---------------------------------------------------------------

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_FAILED = 2
EXIT_INCOMPLETE = 3
EXIT_MEMORY = 4
EXIT_USAGE = 5

# --- event names --------------------------------------------------------------

EVENT_STAGE = "stage"
EVENT_RESULT = "result"
EVENT_ERROR = "error"

_EVENT_NAMES = frozenset({EVENT_STAGE, EVENT_RESULT, EVENT_ERROR})

# --- outcomes -----------------------------------------------------------------

OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_INCOMPLETE = "incomplete"
OUTCOME_MEMORY = "memory"
OUTCOME_INTERNAL = "internal"

OUTCOMES = frozenset({OUTCOME_OK, OUTCOME_FAILED, OUTCOME_INCOMPLETE, OUTCOME_MEMORY, OUTCOME_INTERNAL})

_ERROR_OUTCOMES = frozenset({OUTCOME_FAILED, OUTCOME_INCOMPLETE, OUTCOME_MEMORY, OUTCOME_INTERNAL})


class TaskPayload(TypedDict, total=False):
    """The one request the web parent sends to a task worker (over stdin).

    Required keys are named in :data:`REQUIRED_PAYLOAD_KEYS`; every model-valued
    field is the ``model_dump(mode="json")`` of the domain object (the worker
    reconstructs it, so the domain model stays the one validation authority).
    ``connect_sid`` is the Uwazi ``connect.sid`` the web session already proved
    (including 2FA): a fresh process cannot re-login after the 6-digit code
    expired, so the parent hands it the proven cookie.
    """

    url: str
    name: str
    prompt: str
    user: str
    password: str
    validated_prompt: str | None
    budget: dict[str, Any] | None
    validation_config: dict[str, Any] | None
    task_scope: dict[str, Any] | None
    entity_dates: dict[str, Any] | None
    script_llm: dict[str, Any] | None
    connect_sid: str
    prompt_rebuild_allowed: bool


REQUIRED_PAYLOAD_KEYS: tuple[str, ...] = ("url", "name", "prompt", "user", "password")


# --- payload codec ------------------------------------------------------------


def encode_payload(payload: TaskPayload) -> bytes:
    """Serialize ONE task payload for the worker's stdin (UTF-8 JSON)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_payload(raw: bytes | str) -> TaskPayload:
    """Parse and validate the worker's stdin payload.

    Raises ``ValueError`` with an operator-facing message when the document is
    not a JSON object or a required string is missing/empty. The worker turns
    that into :data:`EXIT_USAGE` before doing any work.
    """
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"the task payload is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("the task payload must be a JSON object")
    for key in REQUIRED_PAYLOAD_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"the task payload is missing the non-empty string field {key!r}")
    payload = dict(data)
    payload.setdefault("validated_prompt", None)
    payload.setdefault("budget", None)
    payload.setdefault("validation_config", None)
    payload.setdefault("task_scope", None)
    payload.setdefault("entity_dates", None)
    payload.setdefault("script_llm", None)
    payload.setdefault("connect_sid", "")
    return payload  # type: ignore[return-value]  # validated above


# --- event codec --------------------------------------------------------------


def encode_event(event: str, **fields: Any) -> str:
    """Serialize ONE newline-delimited protocol event (no trailing newline)."""
    if event not in _EVENT_NAMES:
        raise ValueError(f"unknown task protocol event {event!r}")
    document = {"event": event, **fields}
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def decode_event(line: str) -> dict[str, Any] | None:
    """Parse one stdout line; ``None`` means "not a protocol event, ignore it".

    The worker is the only writer of stdout, but a library that bypasses
    ``sys.stdout`` (or a partial last line) must never crash the parent's
    reader; an unparseable line is logged and skipped.
    """
    text = line.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    event = data.get("event")
    if event not in _EVENT_NAMES:
        return None
    if event == EVENT_STAGE:
        stage = data.get("stage")
        if not isinstance(stage, str):
            return None
    elif event == EVENT_RESULT:
        if data.get("outcome") not in (OUTCOME_OK,):
            return None
    else:  # EVENT_ERROR
        if data.get("outcome") not in _ERROR_OUTCOMES:
            return None
        if not isinstance(data.get("message"), str):
            return None
    return data


def outcome_for_exit(returncode: int) -> str:
    """The outcome a bare exit code implies (used when no event arrived)."""
    if returncode == EXIT_OK:
        return OUTCOME_OK
    if returncode == EXIT_INCOMPLETE:
        return OUTCOME_INCOMPLETE
    if returncode == EXIT_MEMORY:
        return OUTCOME_MEMORY
    if returncode == EXIT_FAILED:
        return OUTCOME_FAILED
    return OUTCOME_INTERNAL


__all__ = [
    "EVENT_ERROR",
    "EVENT_RESULT",
    "EVENT_STAGE",
    "EXIT_FAILED",
    "EXIT_INCOMPLETE",
    "EXIT_INTERNAL",
    "EXIT_MEMORY",
    "EXIT_OK",
    "EXIT_USAGE",
    "OUTCOMES",
    "OUTCOME_FAILED",
    "OUTCOME_INCOMPLETE",
    "OUTCOME_INTERNAL",
    "OUTCOME_MEMORY",
    "OUTCOME_OK",
    "REQUIRED_PAYLOAD_KEYS",
    "TaskPayload",
    "decode_event",
    "decode_payload",
    "encode_event",
    "encode_payload",
    "outcome_for_exit",
]
