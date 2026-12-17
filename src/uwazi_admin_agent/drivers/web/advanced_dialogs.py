"""Advanced menu dialogs: portable review bundles and the prompt-fixes switch."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from nicegui import context, ui

from uwazi_admin_agent.drivers.web.run_service import (
    export_review_bundle,
    import_review_bundle,
    set_prompt_rebuild_allowed,
)
from uwazi_admin_agent.drivers.web.session import page_instance_url, session_user
from uwazi_admin_agent.drivers.web.task_dialogs import modal_header


def review_advanced_dialog(state: dict[str, Any], run_id: str) -> None:
    """The review page's Advanced controls: export bundle + prompt-fixes toggle."""
    instance = page_instance_url()
    if not instance:
        ui.notify("No Uwazi instance is bound to this session", type="warning")
        return
    allowed = bool(state.get("prompt_rebuild_allowed", True))

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, f"Advanced — {run_id}")
            ui.label("Advanced tools for this task. They are local to this admin agent and never write to Uwazi.").classes(
                "text-body2 text-grey-7"
            )

            ui.separator()
            ui.label("Review bundle").classes("text-subtitle2 text-weight-medium")
            ui.label(
                "Export this task's review table and related artifacts as JSON. Entity backup snapshots and "
                "captured file bytes are NOT included: another admin agent pointing at the SAME Uwazi "
                "instance can review and execute pending rows, but cannot revert earlier writes."
            ).classes("text-body2 text-grey-7")

            def do_export() -> None:
                try:
                    exported = export_review_bundle(instance, run_id)
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Export failed: {exc}", type="negative", multi_line=True)
                    return
                stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
                ui.download.content(
                    exported.content.encode("utf-8"),
                    filename=f"review-bundle-{run_id}-{stamp}.json",
                    media_type="application/json",
                )
                ui.notify("Review bundle downloaded", type="positive")

            ui.button("Export review bundle", icon="download", on_click=do_export).props("outline no-caps color=grey-9")

            ui.separator()
            ui.label("Prompt rebuild").classes("text-subtitle2 text-weight-medium")
            allow_checkbox = ui.checkbox("Allow rebuilding the script and review table from the prompt", value=allowed)
            ui.label(
                "When off, users can still add prompt explanations and fixes — they stay pending in the "
                "conversation — but the prompt modal's Apply modifications button and the backend rebuild "
                "are disabled, so expensive script/table regeneration cannot be triggered."
            ).classes("text-caption text-grey-7")

            def save() -> None:
                try:
                    updated = set_prompt_rebuild_allowed(instance, run_id, bool(allow_checkbox.value))
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Failed to save advanced setting: {exc}", type="negative", multi_line=True)
                    return
                state["prompt_rebuild_allowed"] = updated
                dialog.close()
                ui.notify(
                    "Prompt rebuild enabled for this task"
                    if updated
                    else "Prompt rebuild disabled; prompt additions remain allowed",
                    type="positive",
                )

            with ui.row().classes("uw-dialog-footer"):
                ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button("Save", icon="save", on_click=save).props("unelevated no-caps color=primary")
    dialog.open()


def import_review_bundle_dialog(
    instance: str,
    on_imported: Callable[[str], None] | None = None,
) -> None:
    """The Tasks page Advanced import dialog for a review bundle JSON."""
    if not instance:
        ui.notify("No Uwazi instance is bound to this session", type="warning")
        return
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, "Advanced — import review bundle")
            ui.label(
                "Import a review bundle exported from another admin agent that points at the SAME Uwazi "
                "instance. Restores the review table, script, prompt, validation, drift and audit history "
                "so pending rows can be reviewed and executed here. Entity backups are not included. "
                "Nothing is sent to Uwazi during the import."
            ).classes("text-body2 text-grey-7")
            ui.upload(
                on_upload=lambda event: _handle_review_bundle_upload(event, dialog, instance, on_imported),
                auto_upload=True,
                max_file_size=100_000_000,
            ).props('accept=".json" flat').classes("w-full")
            with ui.row().classes("uw-dialog-footer"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
    dialog.open()


async def _handle_review_bundle_upload(
    event: Any,
    dialog: Any,
    instance: str,
    on_imported: Callable[[str], None] | None,
) -> None:
    try:
        upload = getattr(event, "file", None)
        if upload is not None:
            raw = await upload.read()
        else:  # NiceGUI < 3: the upload payload was a spooled file on .content
            raw = event.content.read()
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Could not read the file: {exc}", type="negative")
        return
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        name = import_review_bundle(instance, text, created_by=session_user())
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Import failed: {exc}", type="negative", multi_line=True)
        return
    if not dialog.is_deleted:
        dialog.close()
    ui.notify(f"Imported review bundle as “{name}”", type="positive")
    if on_imported is not None:
        on_imported(name)


__all__ = ["import_review_bundle_dialog", "review_advanced_dialog"]
