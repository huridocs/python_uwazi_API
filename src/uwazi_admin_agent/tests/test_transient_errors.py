"""Offline tests for the transient-failure policy (pure)."""

from __future__ import annotations

import requests
from urllib3.exceptions import MaxRetryError, ResponseError

from uwazi_admin_agent.domain.transient_errors import (
    is_script_timeout,
    is_transient_error,
    retry_delays,
    transient_failure_message,
)


def test_exhausted_500_retries_are_transient() -> None:
    """The exact message the operator reported must classify as temporary."""
    assert is_transient_error("ResponseError('too many 500 error responses')") is True
    assert is_transient_error(ResponseError("too many 500 error responses")) is True


def test_a_script_rejection_is_never_transient() -> None:
    """A gate rejection is deterministic: the creation flow must repair it, not
    retry it as an upstream failure (the old 500-cap text tripped the numeric
    markers and did exactly that)."""
    rejection = (
        "ScriptRejected: query_entities_full() would materialise the discovered set "
        "(limit=10000, at most 500 may be held). Use for_each_entity(handle, ...)."
    )
    assert is_transient_error(rejection) is False


def test_a_script_timeout_is_not_a_transient_upstream_failure() -> None:
    """Retrying a timed-out script doubles the hour and hits the worker timeout."""
    timeout = "ScriptTimeout: script exceeded 16500s and was stopped."
    assert is_script_timeout(timeout) is True
    assert is_transient_error(timeout) is False
    assert is_script_timeout("Read timed out. (read timeout=30)") is False
    assert is_script_timeout(None) is False


def test_gateway_and_timeouts_are_transient() -> None:
    assert is_transient_error("HTTP 502 Bad Gateway") is True
    assert is_transient_error("503 Service Unavailable") is True
    assert is_transient_error("Read timed out. (read timeout=30)") is True
    assert is_transient_error(requests.exceptions.ConnectionError("connection reset by peer")) is True
    assert is_transient_error(MaxRetryError(None, "/api/entities", ResponseError("too many 500 error responses"))) is True


def test_rate_limit_is_transient() -> None:
    assert is_transient_error("HTTP 429 Too Many Requests") is True


def test_bad_credentials_and_invalid_input_are_not_transient() -> None:
    """Retrying a deterministic 4xx only wastes the operator's time."""
    assert is_transient_error("HTTP 401 Unauthorized") is False
    assert is_transient_error("status=400 validation failed") is False
    assert is_transient_error("ValueError: unknown template 'Nope'") is False
    assert is_transient_error(None) is False
    assert is_transient_error("") is False


def test_wrapped_cause_is_inspected() -> None:
    """pydantic-ai/requests wrap the transport error; the chain still classifies."""
    try:
        try:
            raise ResponseError("too many 500 error responses")
        except ResponseError as inner:
            raise RuntimeError("model request failed") from inner
    except RuntimeError as exc:
        assert is_transient_error(exc) is True


def test_transient_message_names_the_remedy_not_urllib3() -> None:
    message = transient_failure_message("ResponseError('too many 500 error responses')")
    assert "temporary server error" in message
    assert "retry" in message.lower()


def test_retry_delays_are_bounded_and_exponential() -> None:
    assert retry_delays(1) == ()
    assert retry_delays(0) == ()
    assert retry_delays(2, base_seconds=2.0) == (2.0,)
    assert retry_delays(3, base_seconds=2.0) == (2.0, 4.0)
