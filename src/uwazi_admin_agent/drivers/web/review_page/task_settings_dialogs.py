"""Review-page dialogs for the persisted entities-set and test-set texts.

The prompt chat already lets the operator inspect and update the prompt. These
two dialogs expose the other two operator-authored selection texts that the
wizard persists with the task:

* the entities-set filter text (``TaskScopeConfig.scope_filter``), and
* the custom test-set description (``ValidationConfig.selector_explanation``).

Editing saves to the run manifest (and refreshes the frozen set's explanation
for the test set) so export, task copy and replacement catalogues all see the
new value.
"""

from __future__ import annotations

from nicegui import context, ui

from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.drivers.web.run_service import (
    get_run,
    run_task_scope,
    run_validation_config,
    update_task_scope_text,
    update_validation_config_text,
)
from uwazi_admin_agent.drivers.web.session import page_instance_url
from uwazi_admin_agent.drivers.web.task_dialogs import modal_header


def entities_set_summary(config: TaskScopeConfig | None) -> str:
    """One-line description of the persisted entities-set recipe (pure)."""
    if config is None:
        return "No entity-set recipe is recorded for this task."
    templates = ", ".join(name for name in config.template_names if name) or "all templates"
    if config.mode == "filter":
        return f"Entities matching a filter in {templates} (target property: {config.target_property or '—'})."
    if config.mode == "empty":
        return f"Entities where {config.target_property or 'the target property'} is empty in {templates}."
    return f"All entities in {templates}."


def test_set_summary(config: ValidationConfig | None) -> str:
    """One-line description of the persisted test-set recipe (pure)."""
    if config is None or str(getattr(config, "mode", "none")) == "none":
        return "No test set is recorded for this task."
    templates = ", ".join(name for name in config.template_names if name) or "all templates"
    noun = "entity" if config.sample_size == 1 else "entities"
    how = "custom rule" if config.mode == "custom" else "automatic sample"
    return f"{how}: up to {config.sample_size} {noun} from {templates}, measuring {config.property_name or '—'}."


def entities_set_dialog(run_id: str) -> None:
    """Show and update the persisted text used to pick this task's entities."""
    instance = page_instance_url()
    try:
        get_run(instance, run_id)
        config = run_task_scope(instance, run_id)
    except Exception as exc:  # noqa: BLE001 — a load failure is a toast, never a broken page
        ui.notify(f"Failed to load the entities set: {exc}", type="negative", multi_line=True)
        return
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl uw-dialog"):
            modal_header(dialog, f"Entities set — {run_id}")
            ui.label(entities_set_summary(config)).classes("text-body2 text-grey-7")
            editable = config is not None and config.mode == "filter"
            text_input = None
            if editable and config is not None:
                ui.label("Text used to pick the entities set").classes("text-subtitle2 q-mt-sm")
                text_input = (
                    ui.textarea(value=config.scope_filter or config.selector_explanation)
                    .props("outlined autogrow")
                    .classes("w-full font-mono")
                )
                ui.label(
                    "Saving updates the task recipe; the compiled selector is rebuilt the next time the task is "
                    "prepared or regenerated."
                ).classes("text-caption text-grey-7")
            elif config is not None:
                ui.label("This entity set uses no editable filter text.").classes("text-caption text-grey-7")

            def save() -> None:
                if text_input is None:
                    return
                try:
                    update_task_scope_text(instance, run_id, text_input.value or "")
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Failed to save the entities-set text: {exc}", type="negative", multi_line=True)
                    return
                dialog.close()
                ui.notify("Entities-set text saved", type="positive")

            with ui.row().classes("uw-dialog-footer"):
                ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                if editable:
                    ui.button("Save", icon="save", on_click=save).props("unelevated no-caps color=primary")
    dialog.open()


def test_set_dialog(run_id: str) -> None:
    """Show and update the persisted text used to pick this task's test set."""
    instance = page_instance_url()
    try:
        get_run(instance, run_id)
        config = run_validation_config(instance, run_id)
    except Exception as exc:  # noqa: BLE001 — a load failure is a toast, never a broken page
        ui.notify(f"Failed to load the test set: {exc}", type="negative", multi_line=True)
        return
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl uw-dialog"):
            modal_header(dialog, f"Test set — {run_id}")
            ui.label(test_set_summary(config)).classes("text-body2 text-grey-7")
            editable = config is not None and config.mode == "custom"
            text_input = None
            if editable and config is not None:
                ui.label("Text used to pick the test set").classes("text-subtitle2 q-mt-sm")
                text_input = (
                    ui.textarea(value=config.selector_explanation).props("outlined autogrow").classes("w-full font-mono")
                )
                ui.label(
                    "Saving updates the task recipe and the stored explanation; the existing frozen test set keeps "
                    "its members until the task is regenerated or prepared."
                ).classes("text-caption text-grey-7")
            elif config is not None:
                ui.label("This test set uses no editable custom text.").classes("text-caption text-grey-7")

            def save() -> None:
                if text_input is None:
                    return
                try:
                    update_validation_config_text(instance, run_id, text_input.value or "")
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Failed to save the test-set text: {exc}", type="negative", multi_line=True)
                    return
                dialog.close()
                ui.notify("Test-set text saved", type="positive")

            with ui.row().classes("uw-dialog-footer"):
                ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                if editable:
                    ui.button("Save", icon="save", on_click=save).props("unelevated no-caps color=primary")
    dialog.open()


__all__ = [
    "entities_set_dialog",
    "entities_set_summary",
    "test_set_dialog",
    "test_set_summary",
]
