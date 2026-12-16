"""Classify temporary upstream failures so the operator gets an honest message.

Two upstreams can fail transiently during task creation and planning:

* **Uwazi** — the HTTP client retries 5xx status codes with a long backoff and
  finally raises urllib3's ``ResponseError('too many 500 error responses')``
  (see :mod:`uwazi_api.adapters.request_retry`). The wording is meaningless to
  an operator, and treating it as a SCRIPT crash sent the repair turn off to fix
  code that was never wrong.
* **The model service** — a provider 5xx/timeout surfaces the same way and must
  not be reported as "the script is broken".

The helpers here are PURE (string/class inspection, no I/O) so the policy is
unit-testable offline. :func:`is_transient_error` deliberately errs on the side
of NOT retrying when the text names a deterministic client error (400/401/403):
retrying bad credentials or a malformed request only wastes minutes.
"""

from __future__ import annotations

import re

#: Phrases that only ever appear on a transient failure (upstream 5xx, a
#: connect/read timeout, or a rate limit). Matched case-insensitively against
#: the exception text AND its class name.
TRANSIENT_MARKERS: tuple[str, ...] = (
    "too many 500 error responses",
    "too many 502 error responses",
    "too many 503 error responses",
    "too many 504 error responses",
    "max retries exceeded",
    "too many requests",
    "rate limit",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "temporarily unavailable",
    "connection aborted",
    "connection reset",
    "connection refused",
    "connection error",
    "remote protocol error",
    "server disconnected",
    "read timed out",
    "connect timeout",
    "timed out",
    "timeout",
    "responseerror",
    "model http error: 5",
    "status=500",
    "status=502",
    "status=503",
    "status=504",
    " 500 ",
    " 502 ",
    " 503 ",
    " 504 ",
    "429",
)

#: Exception class names that are transient on their own (the message may be
#: empty). Model/transport errors only; validation errors are never here.
TRANSIENT_CLASS_NAMES: frozenset[str] = frozenset(
    {
        "APIConnectionError",
        "APITimeoutError",
        "ConnectError",
        "ConnectTimeout",
        "ConnectionError",
        "HTTPError",
        "MaxRetryError",
        "ModelHTTPError",
        "NewConnectionError",
        "ProtocolError",
        "ReadError",
        "ReadTimeout",
        "RemoteProtocolError",
        "ResponseError",
        "ServiceUnavailable",
        "Timeout",
        "TimeoutError",
        "TimeoutException",
        "TransportError",
    }
)

#: A 4xx (other than 429) is deterministic: retrying cannot fix credentials, a
#: missing template or a malformed payload. Matched against the message.
_CLIENT_ERROR_PATTERN = re.compile(r"(?:status|http|error)[ =:]+4\d\d\b", re.IGNORECASE)
_RATE_LIMIT_PATTERN = re.compile(r"\b429\b")


def _text_of(exc: BaseException | str | None) -> str:
    """The searchable text of an exception (its class name + message)."""
    if exc is None:
        return ""
    if isinstance(exc, str):
        return exc
    return f"{type(exc).__name__}: {exc}"


def is_script_timeout(exc: BaseException | str | None) -> bool:
    """Whether a failure is the script pass's own wall-clock deadline (pure).

    A generated script that ran past ``SCRIPT_TIMEOUT_SECONDS`` is not an
    upstream blip: retrying or re-authoring it only burns the task worker's
    remaining time. The message reads ``ScriptTimeout: script exceeded ...``;
    the substring ``"timeout"`` must not let the generic transient policy retry it.
    """
    if exc is None:
        return False
    return _text_of(exc).lower().lstrip().startswith("scripttimeout:")


def is_transient_error(exc: BaseException | str | None) -> bool:
    """Whether a failure is a temporary upstream condition worth retrying (pure).

    True for 5xx/429 responses, connection resets/timeouts, exhausted HTTP
    retries, and provider transport errors. False for anything that names a
    deterministic 4xx (bad credentials, an unknown template, invalid input), so
    a credential problem is never retried into a timeout.
    """
    if exc is None:
        return False
    text = _text_of(exc).lower()
    if not text.strip():
        return False
    if is_script_timeout(exc):
        # The script hit its own deadline, not a flaky upstream. Retrying the
        # pass doubles the wall-clock cost and reaches the worker timeout.
        return False
    if text.lstrip().startswith("scriptrejected:"):
        # A safety-gate rejection is a deterministic script-shape verdict, not
        # an upstream condition: retrying the same source cannot change it, and
        # the creation flow must run its repair turn instead. (The old
        # 500-cap message quoted "500", which the numeric markers below read as
        # an HTTP status and retried as a "transient" failure.)
        return False
    if _RATE_LIMIT_PATTERN.search(text):
        return True
    if _CLIENT_ERROR_PATTERN.search(text) and "429" not in text:
        return False
    if any(marker in text for marker in TRANSIENT_MARKERS):
        return True
    names = {type(exc).__name__} if isinstance(exc, BaseException) else set()
    if isinstance(exc, BaseException):
        # The exception may be wrapped (pydantic-ai / requests): inspect the
        # chain's class names too, up to a small bound.
        seen: set[int] = set()
        current: BaseException | None = exc
        depth = 0
        while current is not None and depth < 6 and id(current) not in seen:
            seen.add(id(current))
            names.add(type(current).__name__)
            current = current.__cause__ or current.__context__
            depth += 1
    return bool(names & TRANSIENT_CLASS_NAMES)


def transient_failure_message(exc: BaseException | str | None) -> str:
    """One operator-facing sentence for a transient failure (pure).

    Names the upstream and the remedy instead of echoing urllib3's
    ``ResponseError('too many 500 error responses')`` — the raw text stays in
    the log/manifest, where support can read it.
    """
    first_line = _text_of(exc).strip().splitlines()[0] if _text_of(exc).strip() else "no detail"
    return (
        "Uwazi or the model service returned a temporary server error "
        f"({first_line}). Nothing was changed — wait a few minutes and retry."
    )


def retry_delays(attempts: int, base_seconds: float = 2.0, *, factor: float = 2.0) -> tuple[float, ...]:
    """The sleep before each RETRY of a transient call (pure).

    ``attempts`` is the TOTAL number of attempts (1 = no retry). A negative or
    zero ``attempts`` yields no delays, so callers can pass an operator-configured
    cap without special-casing it.
    """
    if attempts <= 1:
        return ()
    return tuple(base_seconds * (factor**index) for index in range(attempts - 1))


__all__ = [
    "TRANSIENT_CLASS_NAMES",
    "TRANSIENT_MARKERS",
    "is_script_timeout",
    "is_transient_error",
    "retry_delays",
    "transient_failure_message",
]
