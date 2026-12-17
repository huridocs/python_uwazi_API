"""The Tasks page Provider modal: the LLM provider and model tasks use.

Task generation, prompt refinement and a generated script's ``llm_complete`` /
``llm_map`` helpers default to the application's configured provider/model
(``LLM_PROVIDER`` / ``LLM_MODEL``). This read-only modal surfaces that pair so
the operator can check which backend their tasks spend on without reading the
deployment's environment.
"""

from __future__ import annotations

from typing import Any

from nicegui import context, ui

from uwazi_admin_agent.configuration import LLM_MODEL_NAME, LLM_PROVIDER_NAME
from uwazi_admin_agent.drivers.web.task_dialogs import modal_header


def provider_rows(
    provider: str = LLM_PROVIDER_NAME,
    model: str = LLM_MODEL_NAME,
) -> list[tuple[str, str]]:
    """The modal's ``(label, value)`` rows (pure, so the displayed pair is testable)."""
    return [("Provider", provider), ("Model", model)]


def provider_test_result(reply: str | None) -> str:
    """The status line shown after the provider answers (pure)."""
    answer = (reply or "").strip()[:80]
    return f"Provider answered: {answer or '(empty reply)'}"


def provider_dialog() -> None:
    """Open the read-only LLM provider modal from the Tasks page menu."""
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, "LLM provider")
            ui.label(
                "The provider and model tasks use by default for script generation, prompt refinement "
                "and the generated script's AI calls."
            ).classes("text-body2 text-grey-7")
            with ui.column().classes("uw-callout w-full gap-1"):
                for label, value in provider_rows():
                    with ui.row().classes("w-full items-center justify-between no-wrap"):
                        ui.label(label).classes("text-body2 text-grey-7")
                        ui.label(value).classes("text-body2 text-weight-bold")
            with ui.row().classes("w-full items-center gap-2"):
                test_button = ui.button("Test provider", icon="network_check").props("outline no-caps")
                test_result = ui.label().classes("text-body2 text-grey-7")
            test_button.on_click(lambda: _test_provider(test_result, test_button))
            ui.label(
                "Configured with LLM_PROVIDER and LLM_MODEL (or the provider's own model variable) in the "
                "environment. A task can still override the provider for its script's own AI calls in the wizard."
            ).classes("text-caption text-grey-7")
    dialog.open()


async def _test_provider(result: Any, button: Any) -> None:
    """Ask the configured provider a one-word question and report the answer."""
    if result is not None and not getattr(result, "is_deleted", False):
        result.set_text("Testing the provider…")
    if button is not None and not getattr(button, "is_deleted", False):
        button.disable()
    try:
        from uwazi_admin_agent.adapters.pydantic_ai_runtime import PydanticAiLlmRuntime
        from uwazi_agent.adapters.llm.factory import build_llm

        runtime = PydanticAiLlmRuntime(build_llm())
        reply = await runtime.complete("Reply with the single word OK.", "ping")
    except Exception as exc:  # noqa: BLE001 — the operator needs the provider's own error
        if result is not None and not getattr(result, "is_deleted", False):
            result.set_text(f"Provider test failed: {exc}")
        ui.notify("The provider did not answer", type="negative", multi_line=True)
        return
    finally:
        if button is not None and not getattr(button, "is_deleted", False):
            button.enable()
    if result is not None and not getattr(result, "is_deleted", False):
        result.set_text(provider_test_result(reply.output))
    ui.notify("The provider and key work", type="positive")


__all__ = ["provider_dialog", "provider_rows", "provider_test_result"]
