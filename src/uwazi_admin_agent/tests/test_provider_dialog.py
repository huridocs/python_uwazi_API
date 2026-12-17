"""Isolated unit tests for the Tasks page Provider modal's pure seam."""

from __future__ import annotations

from uwazi_admin_agent.configuration import LLM_ACTIVE_MODEL, LLM_MODEL_NAME, LLM_PROVIDER_NAME
from uwazi_admin_agent.drivers.web.provider_dialog import provider_rows, provider_test_result


def test_provider_rows_shows_provider_and_model() -> None:
    assert provider_rows("ollama", "deepseek-v4.1-flash:1214-cloud") == [
        ("Provider", "ollama"),
        ("Model", "deepseek-v4.1-flash:1214-cloud"),
    ]


def test_provider_rows_defaults_to_the_configured_active_pair() -> None:
    assert provider_rows() == [("Provider", LLM_PROVIDER_NAME), ("Model", LLM_MODEL_NAME)]
    assert LLM_ACTIVE_MODEL == f"{LLM_PROVIDER_NAME}/{LLM_MODEL_NAME}"


def test_provider_test_result_reports_the_answer_or_empty_reply() -> None:
    assert provider_test_result("  OK\n") == "Provider answered: OK"
    assert provider_test_result("   ") == "Provider answered: (empty reply)"
    assert provider_test_result(None) == "Provider answered: (empty reply)"


def test_provider_test_result_truncates_long_answers() -> None:
    assert provider_test_result("x" * 200) == f"Provider answered: {'x' * 80}"
