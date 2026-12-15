"""Feedback page: durable prompt-thread library and review-feedback ledger.

Two tabs over the instance's per-instance feedback database:

* **Prompt threads** — every stored prompt conversation (including threads of
  deleted tasks), with Open / Fork from version / New task from prompt / Copy to
  new task, plus review-pack export/import.
* **Review feedback** — every durable feedback entry (all statuses), filterable
  and selectable to create a follow-up prompt task or resend the feedback to a
  task's prompt chat.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from nicegui import context, ui

from uwazi_admin_agent.domain.prompt_chat import ChatPromptStatus, ChatRole
from uwazi_admin_agent.domain.prompt_feedback import (
    FeedbackEntry,
    FeedbackStatus,
    feedback_new_task_prompt,
)
from uwazi_admin_agent.domain.run_name import free_copy_name
from uwazi_admin_agent.drivers.web import operation_gate
from uwazi_admin_agent.drivers.web.header import brand_home, instance_badge
from uwazi_admin_agent.drivers.web.instances import page_link
from uwazi_admin_agent.drivers.web.prompt_chat_dialog import prompt_chat_dialog
from uwazi_admin_agent.drivers.web.run_service import (
    clone_feedback_as_pending,
    copy_prompt_thread_to_new_task,
    export_review_pack,
    fork_prompt_thread,
    get_prompt_thread,
    get_run,
    import_review_pack,
    list_all_feedback,
    list_prompt_threads,
    list_runs,
)
from uwazi_admin_agent.drivers.web.session import (
    bind_client_instance,
    page_instance_url,
    session_is_active,
    session_user,
)
from uwazi_admin_agent.drivers.web.task_dialogs import modal_header
from uwazi_admin_agent.drivers.web.theme import install_theme

_ROLE_LABELS: dict[ChatRole, str] = {
    ChatRole.SYSTEM: "System",
    ChatRole.OPERATOR: "Operator",
    ChatRole.ASSISTANT: "Assistant",
}

_CHAT_STATUS_LABELS: dict[ChatPromptStatus, str] = {
    ChatPromptStatus.PENDING: "Not applied yet",
    ChatPromptStatus.APPLIED: "Applied",
}

_FEEDBACK_STATUS_LABELS: dict[FeedbackStatus, str] = {
    FeedbackStatus.PENDING: "Pending",
    FeedbackStatus.IN_PROMPT: "In prompt",
    FeedbackStatus.APPLIED: "Applied",
    FeedbackStatus.DISMISSED: "Dismissed",
}


def _fmt_dt(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M")


def _clip(text: str, limit: int) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _row_arg(event: Any) -> dict[str, Any]:
    args = getattr(event, "args", None)
    if isinstance(args, dict):
        return args
    if isinstance(args, list) and args and isinstance(args[0], dict):
        return args[0]
    return {}


def feedback_page(instance_url: str) -> None:
    """Render the Feedback page for one configured instance (login required)."""
    if not session_is_active(instance_url):
        ui.navigate.to(page_link("/", instance_url))
        return
    install_theme()
    bind_client_instance()
    instance = page_instance_url() or instance_url

    with ui.header().classes("uw-header items-center justify-between"):
        with ui.row().classes("items-center gap-3 no-wrap"):
            brand_home(subtitle="Feedback")
            ui.element("div").classes("header-separator")
            ui.link("Tasks", page_link("/app")).classes("header-tab")
            ui.label("Feedback").classes("header-tab header-tab-active")
        with ui.row().classes("items-center gap-2 no-wrap"):
            instance_badge(instance)

    with ui.column().classes("w-full items-center"):
        with ui.element("div").classes("uw-page w-full"):
            with ui.column().classes("uw-page-heading"):
                ui.label("Feedback").classes("uw-page-title")
                ui.label("Durable prompt conversations and every review feedback entry.").classes("uw-page-subtitle")
            with ui.element("div").classes("uw-card w-full uw-card-body"):
                with ui.tabs().classes("w-full") as tabs:
                    threads_tab = ui.tab("Prompt threads")
                    feedback_tab = ui.tab("Review feedback")
                with ui.tab_panels(tabs, value=threads_tab).classes("w-full"):
                    with ui.tab_panel(threads_tab):
                        threads_area = ui.column().classes("w-full gap-3")
                    with ui.tab_panel(feedback_tab):
                        feedback_area = ui.column().classes("w-full gap-3")

    def refresh_threads() -> None:
        _build_threads_panel(threads_area, instance, refresh_threads, refresh_feedback)

    def refresh_feedback() -> None:
        _build_feedback_panel(feedback_area, instance, refresh_threads, refresh_feedback)

    refresh_threads()
    refresh_feedback()


def _build_threads_panel(container: Any, instance: str, refresh_threads: Any, refresh_feedback: Any) -> None:
    container.clear()
    try:
        summaries = list_prompt_threads(instance)
    except Exception as exc:  # noqa: BLE001 — show the failure, never crash the page
        with container:
            ui.label(f"Could not load prompt threads: {exc}").classes("text-negative")
        return
    rows = []
    for summary in summaries:
        task_label = summary.run_id or "—"
        if summary.task_deleted and summary.run_id:
            task_label += " (task deleted)"
        rows.append(
            {
                "id": summary.id,
                "thread": _clip(summary.original_prompt, 120) or "—",
                "task": task_label,
                "updated": _fmt_dt(summary.updated_at),
                "created_by": summary.created_by or "—",
                "messages": summary.message_count,
                "versions": summary.version_count,
            }
        )
    with container:
        with ui.row().classes("w-full items-center gap-2"):
            ui.button(
                "Export review pack",
                icon="download",
                on_click=lambda: _export_review_pack(instance),
            ).props("flat no-caps")
            ui.button(
                "Import review pack",
                icon="upload",
                on_click=lambda: _open_import_dialog(instance, refresh_threads, refresh_feedback),
            ).props("flat no-caps")
        columns = [
            {"name": "thread", "label": "Thread", "field": "thread", "align": "left", "sortable": True},
            {"name": "task", "label": "Task", "field": "task", "align": "left", "sortable": True},
            {"name": "updated", "label": "Updated", "field": "updated", "align": "left", "sortable": True},
            {"name": "created_by", "label": "Created by", "field": "created_by", "align": "left", "sortable": True},
            {"name": "messages", "label": "Messages", "field": "messages", "align": "left", "sortable": True},
            {"name": "versions", "label": "Versions", "field": "versions", "align": "left", "sortable": True},
            {"name": "actions", "label": "Actions", "field": "actions", "align": "right", "sortable": False},
        ]
        table = (
            ui.table(rows=rows, columns=columns, row_key="id", pagination={"rowsPerPage": 25})
            .props("flat")
            .classes("w-full uw-table")
        )
        table.add_slot(
            "body-cell-actions",
            """
            <q-td :props="props">
              <q-btn dense flat round size="sm" icon="more_horiz" color="grey-8">
                <q-tooltip>Prompt thread actions</q-tooltip>
                <q-menu anchor="bottom right" self="top right" :offset="[0, 4]">
                  <q-list dense style="min-width: 210px">
                    <q-item clickable v-close-popup @click="$parent.$emit('open_thread', props.row)">
                      <q-item-section avatar><q-icon name="open_in_new" /></q-item-section>
                      <q-item-section>Open</q-item-section>
                    </q-item>
                    <q-item clickable v-close-popup @click="$parent.$emit('new_task', props.row)">
                      <q-item-section avatar><q-icon name="add" /></q-item-section>
                      <q-item-section>New task from prompt</q-item-section>
                    </q-item>
                    <q-item clickable v-close-popup @click="$parent.$emit('copy_task', props.row)">
                      <q-item-section avatar><q-icon name="content_copy" /></q-item-section>
                      <q-item-section>Copy to new task</q-item-section>
                    </q-item>
                  </q-list>
                </q-menu>
              </q-btn>
            </q-td>
            """,
        )
        table.on("open_thread", lambda e: _open_thread_dialog(instance, str(_row_arg(e).get("id") or ""), refresh_threads))
        table.on("new_task", lambda e: _new_task_from_prompt(instance, str(_row_arg(e).get("id") or "")))
        table.on(
            "copy_task",
            lambda e: _copy_thread_to_new_task(instance, str(_row_arg(e).get("id") or ""), refresh_threads),
        )


def _open_thread_dialog(
    instance: str,
    thread_id: str,
    refresh_threads: Any = None,
    *,
    previous_dialog: Any = None,
) -> None:
    try:
        detail = get_prompt_thread(instance, thread_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Could not load prompt thread: {exc}", type="negative")
        return
    if previous_dialog is not None and not previous_dialog.is_deleted:
        previous_dialog.close()
        previous_dialog.delete()
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl uw-dialog").props("style=height:85dvh"):
            with ui.column().classes("w-full h-full items-stretch no-wrap"):
                modal_header(dialog, f"Prompt thread — {detail.thread.run_id or detail.thread.id[:8]}")
                with ui.scroll_area().classes("w-full grow"):
                    with ui.column().classes("w-full gap-2"):
                        if detail.thread.run_id:
                            deleted = "" if detail.task_exists else " (task deleted)"
                            ui.label(f"Task: {detail.thread.run_id}{deleted}").classes("text-caption text-grey-7")
                        ui.label("Original prompt").classes("text-subtitle2")
                        ui.label(detail.thread.original_prompt or "—").classes("text-body2").style("white-space: pre-wrap")
                        if detail.thread.baseline_prompt:
                            ui.label("Baseline prompt").classes("text-subtitle2")
                            ui.label(detail.thread.baseline_prompt).classes("text-body2").style("white-space: pre-wrap")
                        ui.label(f"Messages ({len(detail.messages)})").classes("text-subtitle2 q-mt-sm")
                        if not detail.messages:
                            ui.label("No messages.").classes("text-caption text-grey-7")
                        for message in detail.messages:
                            header = _ROLE_LABELS.get(message.role, message.role.value)
                            if message.author:
                                header += f" by {message.author}"
                            if message.stamp:
                                header += f" · {message.stamp}"
                            header += f" · {_CHAT_STATUS_LABELS.get(message.status, message.status.value)}"
                            with ui.card().classes("w-full uw-subcard"):
                                ui.label(header).classes("text-caption text-weight-medium")
                                if message.text:
                                    ui.label(message.text).classes("text-body2").style("white-space: pre-wrap")
                                for question in message.questions:
                                    ui.label(f"• {question.question}").classes("text-caption text-grey-7")
                                    for option in question.options:
                                        ui.label(f"  - {option}").classes("text-caption text-grey-7")
                                if message.revised_prompt:
                                    ui.label("Revised prompt").classes("text-caption text-weight-medium q-mt-xs")
                                    ui.label(message.revised_prompt).classes("text-body2").style("white-space: pre-wrap")
                        ui.label(f"Versions ({len(detail.versions)})").classes("text-subtitle2 q-mt-sm")
                        if not detail.versions:
                            ui.label("No applied versions yet.").classes("text-caption text-grey-7")
                        for version in detail.versions:
                            with ui.row().classes("w-full items-center justify-between no-wrap"):
                                ui.label(
                                    f"v{version.version_no} · {_fmt_dt(version.created_at)} · "
                                    f"by {version.created_by or 'unknown'} · {version.message_count} messages"
                                ).classes("text-caption text-grey-8")
                                if version.id is not None:
                                    ui.button(
                                        "Fork from version",
                                        icon="call_split",
                                        on_click=lambda v=version: _fork_version(
                                            instance,
                                            thread_id,
                                            int(v.id),
                                            dialog,
                                            refresh_threads,
                                        ),
                                    ).props("flat no-caps dense").classes("uw-btn-ghost")
    dialog.open()


def _fork_version(
    instance: str,
    thread_id: str,
    version_id: int,
    dialog: Any,
    refresh_threads: Any,
) -> None:
    try:
        forked = fork_prompt_thread(instance, thread_id, version_id, session_user())
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Fork failed: {exc}", type="negative")
        return
    if not dialog.is_deleted:
        dialog.close()
    ui.notify("Created prompt fork", type="positive")
    _open_thread_dialog(instance, forked.thread.id, refresh_threads, previous_dialog=dialog)
    if refresh_threads is not None:
        refresh_threads()


def _new_task_from_prompt(instance: str, thread_id: str) -> None:
    try:
        detail = get_prompt_thread(instance, thread_id)
        taken = [run.run_id for run in list_runs(instance)]
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Could not load prompt thread: {exc}", type="negative")
        return
    taken.extend(claim.run_id for claim in operation_gate.run_claims(instance))
    latest = detail.versions[-1] if detail.versions else None
    prefill_prompt = (
        (latest.validated_prompt if latest is not None else "")
        or detail.thread.baseline_prompt
        or detail.thread.original_prompt
    )
    prefill_name = free_copy_name(detail.thread.run_id or "task", taken)
    from uwazi_admin_agent.drivers.web.app.wizard import _new_task_wizard

    _new_task_wizard(prefill_prompt=prefill_prompt, prefill_name=prefill_name)


def _copy_thread_to_new_task(instance: str, thread_id: str, refresh_threads: Any) -> None:
    try:
        name = copy_prompt_thread_to_new_task(instance, thread_id, session_user())
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Copy failed: {exc}", type="negative", multi_line=True)
        return
    try:
        from uwazi_admin_agent.drivers.web.app.broadcast import _broadcast_rows

        _broadcast_rows(instance)
    except Exception:  # noqa: BLE001 — the copy succeeded; the broadcast is best-effort
        pass
    ui.notify(f"Created drafted task '{name}'", type="positive")
    if refresh_threads is not None:
        refresh_threads()


def _build_feedback_panel(container: Any, instance: str, refresh_threads: Any, refresh_feedback: Any) -> None:
    container.clear()
    try:
        entries = list_all_feedback(instance)
        existing_run_ids = {run.run_id for run in list_runs(instance)}
    except Exception as exc:  # noqa: BLE001
        with container:
            ui.label(f"Could not load feedback: {exc}").classes("text-negative")
        return

    def property_text(entry: FeedbackEntry) -> str:
        return entry.property_label or entry.property_name or "—"

    def row_for(entry: FeedbackEntry) -> dict[str, Any]:
        task_label = entry.run_id + ("" if entry.run_id in existing_run_ids else " (task deleted)")
        return {
            "id": str(entry.id) if entry.id is not None else f"{entry.run_id}-{entry.created_at.isoformat()}",
            "entry_id": entry.id,
            "created": _fmt_dt(entry.created_at),
            "task": task_label,
            "user": entry.created_by or "—",
            "entity": entry.entity_title or entry.shared_id,
            "template": entry.template_name or "—",
            "property": property_text(entry),
            "current": entry.current_value or "—",
            "proposed": entry.proposed_value or "—",
            "reason": entry.reason or "—",
            "status": _FEEDBACK_STATUS_LABELS.get(entry.status, entry.status.value),
        }

    filters: dict[str, str] = {
        "template": "",
        "property": "",
        "reviewer": "",
        "task": "",
        "status": "",
    }

    def matches(entry: FeedbackEntry) -> bool:
        if filters["template"] and (entry.template_name or "") != filters["template"]:
            return False
        if filters["property"] and property_text(entry) != filters["property"]:
            return False
        if filters["reviewer"] and (entry.created_by or "") != filters["reviewer"]:
            return False
        if filters["task"] and entry.run_id != filters["task"]:
            return False
        if filters["status"] and entry.status.value != filters["status"]:
            return False
        return True

    templates = sorted({entry.template_name for entry in entries if entry.template_name})
    properties = sorted({property_text(entry) for entry in entries if property_text(entry) != "—"})
    reviewers = sorted({entry.created_by for entry in entries if entry.created_by})
    tasks = sorted({entry.run_id for entry in entries if entry.run_id})
    statuses = list(FeedbackStatus)

    with container:
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            ui.button(
                "Create prompt from selected feedback",
                icon="add",
                on_click=lambda: _create_prompt_from_selected(instance, table, entries),
            ).props("flat no-caps")
            ui.button(
                "Send selected feedback to prompt chat",
                icon="chat",
                on_click=lambda: _send_selected_to_chat(instance, table, entries, refresh_feedback),
            ).props("flat no-caps")
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            ui.select(
                {"": "All templates", **{value: value for value in templates}},
                label="Template",
                value="",
                on_change=lambda e: _set_feedback_filter(filters, "template", e, update_rows),
            ).props("outlined dense").classes("min-w-[160px]")
            ui.select(
                {"": "All properties", **{value: value for value in properties}},
                label="Property",
                value="",
                on_change=lambda e: _set_feedback_filter(filters, "property", e, update_rows),
            ).props("outlined dense").classes("min-w-[160px]")
            ui.select(
                {"": "All reviewers", **{value: value for value in reviewers}},
                label="Reviewer",
                value="",
                on_change=lambda e: _set_feedback_filter(filters, "reviewer", e, update_rows),
            ).props("outlined dense").classes("min-w-[160px]")
            ui.select(
                {"": "All tasks", **{value: value for value in tasks}},
                label="Task",
                value="",
                on_change=lambda e: _set_feedback_filter(filters, "task", e, update_rows),
            ).props("outlined dense").classes("min-w-[160px]")
            ui.select(
                {"": "All statuses", **{status.value: _FEEDBACK_STATUS_LABELS[status] for status in statuses}},
                label="Status",
                value="",
                on_change=lambda e: _set_feedback_filter(filters, "status", e, update_rows),
            ).props("outlined dense").classes("min-w-[160px]")
        columns = [
            {"name": "created", "label": "Created", "field": "created", "align": "left", "sortable": True},
            {"name": "task", "label": "Task", "field": "task", "align": "left", "sortable": True},
            {"name": "user", "label": "User", "field": "user", "align": "left", "sortable": True},
            {"name": "entity", "label": "Entity", "field": "entity", "align": "left", "sortable": True},
            {"name": "template", "label": "Template", "field": "template", "align": "left", "sortable": True},
            {"name": "property", "label": "Property", "field": "property", "align": "left", "sortable": True},
            {"name": "current", "label": "Current", "field": "current", "align": "left", "sortable": False},
            {"name": "proposed", "label": "Proposed", "field": "proposed", "align": "left", "sortable": False},
            {"name": "reason", "label": "Reason", "field": "reason", "align": "left", "sortable": False},
            {"name": "status", "label": "Status", "field": "status", "align": "left", "sortable": True},
        ]
        table = (
            ui.table(rows=[], columns=columns, row_key="id", selection="multiple", pagination={"rowsPerPage": 25})
            .props("flat")
            .classes("w-full uw-table")
        )

        def update_rows() -> None:
            table.rows = [row_for(entry) for entry in entries if matches(entry)]
            table.selected = []
            table.update()

        update_rows()


def _set_feedback_filter(filters: dict[str, str], key: str, event: Any, update_rows: Any) -> None:
    value = getattr(event, "value", None)
    filters[key] = str(value or "")
    update_rows()


def _selected_entries(table: Any, entries: list[FeedbackEntry]) -> list[FeedbackEntry]:
    chosen = {
        row.get("entry_id") for row in (table.selected or []) if isinstance(row, dict) and row.get("entry_id") is not None
    }
    return [entry for entry in entries if entry.id in chosen]


def _create_prompt_from_selected(instance: str, table: Any, entries: list[FeedbackEntry]) -> None:
    selected = _selected_entries(table, entries)
    if not selected:
        ui.notify("Select at least one feedback entry first", type="warning")
        return
    run_ids = {entry.run_id for entry in selected}
    if len(run_ids) != 1:
        ui.notify("Select feedback from one task first", type="warning")
        return
    run_id = next(iter(run_ids))
    base = selected[0].task_prompt or ""
    if not base:
        try:
            base = get_run(instance, run_id).prompt
        except Exception:  # noqa: BLE001 — deleted task keeps task_prompt fallback
            base = ""
    prompt = feedback_new_task_prompt(base, selected)
    try:
        taken = [run.run_id for run in list_runs(instance)]
    except Exception:  # noqa: BLE001
        taken = []
    taken.extend(claim.run_id for claim in operation_gate.run_claims(instance))
    prefill_name = free_copy_name(f"{run_id}-feedback", taken)
    from uwazi_admin_agent.drivers.web.app.wizard import _new_task_wizard

    _new_task_wizard(prefill_prompt=prompt, prefill_name=prefill_name)


def _send_selected_to_chat(
    instance: str,
    table: Any,
    entries: list[FeedbackEntry],
    refresh_feedback: Any,
) -> None:
    selected = _selected_entries(table, entries)
    if not selected:
        ui.notify("Select at least one feedback entry first", type="warning")
        return
    run_ids = {entry.run_id for entry in selected}
    if len(run_ids) != 1:
        ui.notify("Select feedback from one task first", type="warning")
        return
    run_id = next(iter(run_ids))
    try:
        get_run(instance, run_id)
    except Exception:  # noqa: BLE001 — deleted task has no chat to send to
        ui.notify(
            "This task no longer exists — use Create prompt from selected feedback instead.",
            type="warning",
        )
        return
    ids = [entry.id for entry in selected if entry.id is not None]
    try:
        clone_feedback_as_pending(instance, ids)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Could not copy feedback: {exc}", type="negative")
        return
    refresh_feedback()
    prompt_chat_dialog(run_id, on_feedback_changed=refresh_feedback)


def _export_review_pack(instance: str) -> None:
    try:
        exported = export_review_pack(instance)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Export failed: {exc}", type="negative", multi_line=True)
        return
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    ui.download.content(
        exported.content.encode("utf-8"),
        filename=f"review-pack-{stamp}.json",
        media_type="application/json",
    )
    ui.notify(f"Review pack also stored at {exported.path}", type="positive")


def _open_import_dialog(instance: str, refresh_threads: Any, refresh_feedback: Any) -> None:
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, "Import review pack")
            ui.label(
                "Import tasks, prompt threads and feedback from a review pack JSON. "
                "Tasks land as drafted; no AI runs and nothing is written to Uwazi."
            ).classes("text-body2 text-grey-7")
            ui.upload(
                on_upload=lambda event: _handle_review_pack_upload(
                    event, dialog, instance, refresh_threads, refresh_feedback
                ),
                auto_upload=True,
                max_file_size=10_000_000,
            ).props('accept=".json" flat').classes("w-full")
            with ui.row().classes("uw-dialog-footer"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
    dialog.open()


async def _handle_review_pack_upload(
    event: Any,
    dialog: Any,
    instance: str,
    refresh_threads: Any,
    refresh_feedback: Any,
) -> None:
    try:
        upload = getattr(event, "file", None)
        if upload is not None:
            raw = await upload.read()
        else:  # NiceGUI < 3: the upload payload was a spooled file on .content
            raw = event.content.read()
    except Exception as exc:  # noqa: BLE001 — surface an unreadable upload
        ui.notify(f"Could not read the file: {exc}", type="negative")
        return
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        names = import_review_pack(instance, text, session_user())
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Import failed: {exc}", type="negative", multi_line=True)
        return
    if not dialog.is_deleted:
        dialog.close()
    ui.notify(f"Imported {len(names)} task(s) from review pack", type="positive")
    try:
        from uwazi_admin_agent.drivers.web.app.broadcast import _broadcast_rows

        _broadcast_rows(instance)
    except Exception:  # noqa: BLE001 — the import succeeded; the broadcast is best-effort
        pass
    refresh_threads()
    refresh_feedback()


__all__ = ["feedback_page"]
