"""Web driver module split out of the original ``app`` (behavior preserved)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from loguru import logger
from nicegui import app, context, ui

from uwazi_admin_agent.domain.manifest import RunStatus
from uwazi_admin_agent.domain.prompt_chat import append_operator_note
from uwazi_admin_agent.domain.task_import import assign_names, parse_tasks_csv
from uwazi_admin_agent.drivers.web import operation_gate

# Import for its side effect: the ``@ui.page("/review/{run_id}")`` route registers
# on import, so the runs table's Review action can navigate to it.
from uwazi_admin_agent.drivers.web import review_page as _review_page_module  # noqa: F401
from uwazi_admin_agent.drivers.web import task_page as _task_page_module  # noqa: F401
from uwazi_admin_agent.drivers.web.instances import page_link
from uwazi_admin_agent.drivers.web.run_service import (
    copy_task,
    create_not_planned_tasks,
    current_pass,
    delete_run,
    export_tasks_csv,
    get_run,
    list_runs,
    run_task_scope,
    run_validation_config,
)
from uwazi_admin_agent.drivers.web.session import (
    credentials_for_instance,
    page_instance_url,
    session_user,
)
from uwazi_admin_agent.drivers.web.task_dialogs import debug_bundle_dialog, enter_activates, modal_header

from .broadcast import (
    _broadcast_rows,
    _run_rows,
    _sync_bulk_delete_button,
)
from .dialogs import _confirm_dialog, _delete_dialog, _error_dialog, _rename_dialog
from .state import (
    _ABORT,
    _IN_FLIGHT_JS,
    _STATUS_COLOR_JS,
    _busy_run_text,
    _release_bulk_claim,
    _run_is_busy,
    _session_ended,
    _status_label,
    _try_claim_bulk,
)
from .wizard import _new_task_wizard, _start_generation


def _columns() -> list[dict[str, Any]]:
    return [
        {
            "name": "name",
            "label": "Task",
            "field": "name",
            "align": "left",
            "sortable": True,
            "style": "max-width: 260px; white-space: normal; word-break: break-word",
        },
        {
            "name": "status",
            "label": "Status",
            "field": "status",
            "align": "left",
            "sortable": True,
            "style": "min-width: 190px",
        },
        {
            "name": "performance",
            "label": "Performance",
            "field": "performance_value",
            "align": "right",
            "sortable": True,
            "style": "min-width: 110px",
        },
        {
            "name": "created_by",
            "label": "Created by",
            "field": "created_by",
            "align": "left",
            "sortable": True,
            "style": "max-width: 160px; white-space: normal; word-break: break-word",
        },
        {"name": "last_executed", "label": "Last execution", "field": "last_executed", "align": "left", "sortable": True},
        # Creation time, NEWEST FIRST by default (the table's initial sort).
        # ``field`` is the numeric epoch so a header click orders chronologically
        # rather than lexically; the slot below prints the human timestamp.
        {"name": "created", "label": "Created", "field": "created_ts", "align": "left", "sortable": True},
        {"name": "actions", "label": "Actions", "field": "actions", "align": "center", "sortable": False},
    ]


def _build_runs_table() -> ui.table:
    """Create the runs table once per client; refreshes update rows in place.

    The 5s auto-refresh used to delete and rebuild the whole table via
    ``@ui.refreshable``, which destroyed any open row menu. Reassigning
    ``table.rows`` and calling ``update()`` re-renders the cells reactively
    while an open ``q-menu`` (rendered in a portal) survives untouched.
    """
    table = (
        ui.table(
            rows=_run_rows(),
            columns=_columns(),
            row_key="id",
            # Newest task first: creation time, descending. The server already
            # returns the rows in that order (``list_runs`` sorts by
            # ``created_at``), and this makes the table's own sort agree with
            # it — including the arrow it draws and the sort a header click
            # toggles from.
            pagination={"rowsPerPage": 0, "sortBy": "created", "descending": True},
        )
        .props("selection=multiple flat separator=none")
        .classes("w-full uw-table uw-table-select")
    )
    # The checkbox selection: the run ids the toolbar's Delete will remove.
    # Kept per client and pruned on refresh, so the 5s row push never leaves
    # stale ids in the selection (the same rule review_page applies).
    context.client._task_selection = []

    table.add_slot(
        "body-cell-status",
        f"""
        <q-td :props="props">
            <div class="column items-start">
                <q-badge :color="({_STATUS_COLOR_JS})[props.row.status] || 'grey'"
                         class="status-pill q-px-sm q-py-2xs items-center">
                    <q-spinner v-if="{_IN_FLIGHT_JS}" size="12px" color="white" class="q-mr-xs" />
                    <span>{{{{ props.row.status_label || props.row.status }}}}</span>
                </q-badge>
                <div v-if="props.row.stage" class="text-caption text-grey-7 q-mt-xs"
                     style="max-width: 260px; white-space: normal;">{{{{ props.row.stage }}}}</div>
            </div>
        </q-td>
        """,
    )

    # Actions: review, then the row menu button LAST. The menu itself is a
    # page-level ``ui.menu`` (``_build_row_menu``): a menu nested in the cell is
    # unmounted whenever the 5s rows update re-renders the table body — exactly
    # the bug this design avoids. The ``rowmenu`` event carries the row and the
    # click event so the server can replay it on an off-screen anchor at the
    # cursor position.
    table.add_slot(
        "body-cell-actions",
        f"""
        <q-td :props="props" class="text-no-wrap">
            <q-btn v-if="props.row.status === 'not_planned'" dense flat icon="play_arrow" color="primary"
                   title="Prepare task (AI)" :disable="props.row.busy" @click="$parent.$emit('plan', props.row)" />
            <q-btn v-else dense flat icon="fact_check" color="grey-8" title="Review &amp; apply"
                   :disable="props.row.status === 'creating'"
                   @click="$parent.$emit('review', props.row)" />
            <q-btn dense flat icon="more_vert" color="grey-8"
                   :disable="props.row.busy || {_IN_FLIGHT_JS}"
                   @click="$parent.$emit('rowmenu', props.row, $event)" />
        </q-td>
        """,
    )
    table.add_slot(
        "body-cell-created",
        """
        <q-td :props="props">
            <span class="text-no-wrap">{{ props.row.created }}</span>
        </q-td>
        """,
    )
    table.add_slot(
        "body-cell-performance",
        """
        <q-td :props="props" class="text-right text-no-wrap">
            <span v-if="props.row.performance_value !== null && props.row.performance_value !== undefined"
                  :title="props.row.performance_tooltip">{{ props.row.performance }}</span>
            <span v-else class="text-grey-6">{{ props.row.performance }}</span>
        </q-td>
        """,
    )
    table.add_slot("no-data", '<div class="uw-empty q-pa-lg">No tasks yet — create one with “New Task”.</div>')

    table.on_select(_on_select)
    table.on("review", _on_review)
    table.on("rowClick", _on_row_click)
    table.on("plan", _on_plan)
    table.on("rowmenu", _on_rowmenu)
    table.on("errors", _on_errors)
    table.on("delete", _on_delete)
    return table


def _build_row_menu() -> None:
    """Build the page-level per-row menu (once per client, outside the table).

    Items are server-side elements, so opening the menu never re-renders the
    table; the selected run's id travels through ``app.storage.client``. The
    menu is shown by replaying the row click on an off-screen anchor with the
    recorded coordinates, so Quasar positions it at the cursor
    (``touch-position``). The conditional items (Plan / Retry / Error details)
    are toggled per selection in ``_on_rowmenu``.
    """
    with ui.button(icon="more_vert").props("flat dense").classes("fixed top-[-100px] left-[-100px]") as anchor:
        # Raw ``q-menu`` element: ``ui.menu`` refuses the ``touch-position`` prop,
        # which is what makes Quasar place the menu at the replayed click's
        # coordinates. ``auto-close`` covers what ``ui.menu_item``'s registered
        # close callback would do (the raw element isn't a ``ui.menu``).
        menu = ui.element("q-menu").props("touch-position auto-close")
        with menu:
            review_item = ui.menu_item("Review", lambda: _row_menu_action(_rowmenu_review))
            plan_item = ui.menu_item("Prepare task (AI)", lambda: _row_menu_action(_rowmenu_plan))
            retry_item = ui.menu_item("Retry generation", lambda: _row_menu_action(_rowmenu_retry))
            errors_item = ui.menu_item("Error details", lambda: _row_menu_action(_error_dialog))
            ui.menu_item("Debug bundle", lambda: _row_menu_action(debug_bundle_dialog))
            copy_item = ui.menu_item("Copy task", lambda: _row_menu_action(_rowmenu_copy))
            ui.separator()
            ui.menu_item("Rename", lambda: _row_menu_action(_rename_dialog))
            ui.menu_item("Delete", lambda: _row_menu_action(_delete_dialog)).classes("text-negative")
    plan_item.set_visibility(False)
    retry_item.set_visibility(False)
    errors_item.set_visibility(False)
    copy_item.set_visibility(False)
    context.client._row_menu = menu  # noqa: SLF001 — per-client handle
    context.client._row_menu_anchor = anchor  # noqa: SLF001
    context.client._row_menu_review = review_item  # noqa: SLF001
    context.client._row_menu_plan = plan_item  # noqa: SLF001
    context.client._row_menu_retry = retry_item  # noqa: SLF001
    context.client._row_menu_errors = errors_item  # noqa: SLF001
    context.client._row_menu_copy = copy_item  # noqa: SLF001


def _row_menu_action(action: Any) -> None:
    """Run a menu action against the run selected in the row menu."""
    run_id = app.storage.client.get("rowmenu_run", "")
    if run_id:
        action(run_id)


def _rowmenu_review(run_id: str) -> None:
    """Jump to the run's review page, keeping the instance in the URL."""
    ui.navigate.to(page_link(f"/review/{run_id}"))


def _rowmenu_plan(run_id: str) -> None:
    """Open the plan confirmation for a prompt-only imported task."""
    _plan_task_dialog(run_id)


def _rowmenu_copy(run_id: str) -> None:
    """Duplicate the task definition under a fresh drafted name."""
    instance = page_instance_url()
    if _session_ended(instance):
        return
    try:
        new_name = copy_task(instance, run_id, session_user())
    except Exception as exc:  # noqa: BLE001 — surface the failure, keep the table consistent
        ui.notify(f"Copy failed: {exc}", type="negative", multi_line=True)
        return
    ui.notify(f"Copied task to “{new_name}”", type="positive")
    _broadcast_rows(instance)


def _rowmenu_retry(run_id: str) -> None:
    """Delete the failed run and restart its generation with the same prompt."""
    instance = page_instance_url()
    if _session_ended(instance):
        return
    # Claim the run BEFORE the destructive delete: another operation on the
    # SAME run aborts the retry with no folder removed. Generation itself does
    # not take the Uwazi write gate: it does not change Uwazi.
    if not operation_gate.try_claim_run(instance, run_id, "creating", session_user()):
        ui.notify(_busy_run_text(instance, run_id), type="warning")
        return
    try:
        detail = get_run(instance, run_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to load run: {exc}", type="negative", multi_line=True)
        operation_gate.release_run(instance, run_id, "creating")
        return
    # The retry DELETES the run before regenerating it, which also removes its
    # validation set. Read the settings the retry must reproduce FIRST: without
    # them the second attempt ran with the deny-by-default allowance and no test
    # set, so a task the operator had configured came back weaker than its source.
    try:
        pass_row = current_pass(instance, run_id)
        retry_budget = pass_row.budget if pass_row is not None else detail.llm_budget
        retry_validation = run_validation_config(instance, run_id)
        retry_task_scope = run_task_scope(instance, run_id)
    except Exception as exc:  # noqa: BLE001 — a settings read must not block a retry
        logger.warning("could not read the settings of {} for its retry: {}", run_id, exc)
        retry_budget = detail.llm_budget
        retry_validation = None
        retry_task_scope = None
    try:
        delete_run(instance, run_id)
    except Exception:
        # A failed delete must not leave the run claimed until restart.
        operation_gate.release_run(instance, run_id, "creating")
        raise
    credentials = credentials_for_instance(instance)
    if credentials is None:
        operation_gate.release_run(instance, run_id, "creating")
        ui.notify("Not logged in to Uwazi — log in again", type="negative")
        return
    _start_generation(
        run_id,
        detail.prompt,
        credentials.user,
        credentials.password,
        instance=instance,
        validated_prompt=detail.validated_prompt,
        claimed=True,
        budget=retry_budget,
        validation_config=retry_validation,
        script_llm=detail.script_llm,
        entity_dates=detail.entity_dates,
        task_scope=retry_task_scope,
        prompt_rebuild_allowed=detail.prompt_rebuild_allowed,
    )


def _on_errors(e: Any) -> None:
    run_id = e.args["name"] if isinstance(e.args, dict) else e.args
    _error_dialog(run_id)


def _on_select(e: Any) -> None:
    """Record the checkbox selection, pruned to the rows still visible.

    Reassigning ``table.rows`` on the 5s refresh re-renders the body without
    clearing the checkbox state, so stale ids must be dropped here (the same
    pruning rule review_page applies).
    """
    # ``on_select`` delivers a ``TableSelectionEventArguments`` (``.selection``);
    # keep the raw-list branch for direct test drivers.
    args = getattr(e, "args", None)
    if isinstance(args, list):
        selection = args
    else:
        selection = getattr(e, "selection", None) or []
    table = getattr(context.client, "_runs_table", None)
    table_rows = (table.rows if table is not None and not table.is_deleted else None) or []
    visible = {str(row.get("id")) for row in table_rows if isinstance(row, dict) and row.get("id") is not None}
    context.client._task_selection = [
        row["id"] for row in selection if isinstance(row, dict) and str(row.get("id")) in visible
    ]
    # Enable/disable NOW, not on the next 5s refresh: the button is
    # Quasar-disabled until this runs, and a disabled q-btn silently eats clicks.
    _sync_bulk_delete_button()


def _selection_toolbar() -> None:
    """The row above the tasks table: New Task (solid primary) + bulk Delete.

    "New Task" is never disabled: creating a script does not change Uwazi, so
    an in-flight write elsewhere must not stop an operator from generating.
    """
    with ui.row().classes("items-center gap-2 no-wrap"):
        # Solid primary matches the review UI's Run button (`color="primary"`).
        ui.button("New Task", icon="add", on_click=_new_task_wizard).props("unelevated no-caps color=primary")
        delete_button = (
            ui.button("Delete", icon="delete", on_click=_bulk_delete_selected)
            .props("outline no-caps")
            .classes("uw-btn-danger")
        )
        # Export/Import are the portable side of a task: the prompts. Export is a
        # READ (no selection, never blocked); import writes prompt-only
        # ``not_planned`` tasks and never spends AI.
        ui.button("Export CSV", icon="download", on_click=_export_tasks_csv).props("flat no-caps").classes(
            "uw-btn-ghost"
        ).tooltip("Download the selected task definitions as a flat CSV (no runtime state; API keys never exported)")
        ui.button("Import CSV", icon="upload", on_click=_import_tasks_csv).props("flat no-caps").classes(
            "uw-btn-ghost"
        ).tooltip("Import tasks as “Drafted” from a flat CSV exported by this page (no AI)")
        context.client._delete_selected_button = delete_button  # noqa: SLF001 — per-client enable state


def _export_tasks_csv() -> None:
    """Open the task picker, then download the CSV for the selected tasks.

    The flat CSV carries each task definition (prompts, scope, test set,
    dates, allowances, script-LLM provider choice and feedback) for review,
    diff or hand-off. A failure is reported as a toast — the file is generated
    in memory, so nothing partial reaches the browser.
    """
    instance = page_instance_url()
    if _session_ended(instance):
        return
    try:
        runs = list_runs(instance)
    except Exception as exc:  # noqa: BLE001 — surface the failure, never a broken picker
        ui.notify(f"Could not list the tasks: {exc}", type="negative", multi_line=True)
        return
    rows = [
        {
            "id": run.run_id,
            "name": run.run_id,
            "status": _status_label(run.status.value),
            "created": run.created_at.strftime("%Y-%m-%d %H:%M"),
        }
        for run in sorted(runs, key=lambda item: item.created_at, reverse=True)
    ]
    if not rows:
        ui.notify("There are no tasks to export yet.", type="warning")
        return
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl uw-dialog"):
            modal_header(dialog, "Export tasks")
            ui.label(
                "Choose the tasks to include. The CSV carries each flat task definition: prompts, entity set, "
                "source and language settings, test-set recipe, entity dates, AI allowance, the custom "
                "script-LLM provider/model/base URL and feedback. The provider API key and runtime "
                "status/counters are never exported."
            ).classes("text-body2 text-grey-7")
            table = (
                ui.table(
                    rows=rows,
                    columns=[
                        {"name": "name", "label": "Task", "field": "name", "align": "left", "sortable": True},
                        {"name": "status", "label": "Status", "field": "status", "align": "left", "sortable": True},
                        {"name": "created", "label": "Created", "field": "created", "align": "left", "sortable": True},
                    ],
                    row_key="id",
                    selection="multiple",
                    pagination={"rowsPerPage": 0, "sortBy": "created", "descending": True},
                )
                .props("flat separator=none")
                .classes("w-full uw-table")
            )
            # Default: everything. The operator unticks what should stay behind.
            table.selected = list(rows)
            table.update()
            with ui.row().classes("uw-dialog-footer"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button(
                    "Export selected",
                    icon="download",
                    on_click=lambda: _download_selected_tasks(dialog, table, instance),
                ).props("unelevated no-caps color=primary")
    enter_activates(dialog, lambda: _download_selected_tasks(dialog, table, instance))
    dialog.open()


def _download_selected_tasks(dialog: Any, table: Any, instance: str) -> None:
    """Download the CSV of the tasks ticked in the export picker."""
    run_ids = [str(row["id"]) for row in (table.selected or []) if isinstance(row, dict) and row.get("id")]
    if not run_ids:
        ui.notify("Select at least one task to export.", type="warning")
        return
    if _session_ended(instance):
        return
    try:
        content = export_tasks_csv(instance, run_ids)
    except Exception as exc:  # noqa: BLE001 — surface the failure, never a broken download
        ui.notify(f"Export failed: {exc}", type="negative", multi_line=True)
        return
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    ui.download.content(content.encode("utf-8"), filename=f"tasks-{stamp}.csv", media_type="text/csv")
    dialog.close()


def _import_tasks_csv() -> None:
    """Open the upload dialog, then let the operator pick which rows to import.

    Import is the inverse of the export: the flat task definition travels, the
    counters and runtime state do not. Tasks land as ``NOT_PLANNED`` — no AI
    and no Uwazi access — and the operator plans each one later from the table.
    """
    instance = page_instance_url()
    if _session_ended(instance):
        return
    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl uw-dialog"):
            dialog.props("no-backdrop-dismiss")
            modal_header(dialog, "Import tasks from CSV")
            ui.label(
                "Tasks are imported as “Drafted”. No AI runs and nothing is written to Uwazi during import. "
                "Use “Prepare task” on a row to generate its script and review table. "
                "The file must be a flat CSV exported by this app: prompts, entity set, source/language "
                "settings, test-set recipe, entity dates, AI allowance, custom script-LLM provider/model/"
                "base URL and feedback travel; the provider API key never does (re-enter it if needed)."
            ).classes("text-body2 text-grey-7")
            ui.upload(
                on_upload=lambda event: _handle_tasks_upload(event, dialog, instance, tasks_area, actions_area),
                auto_upload=True,
                max_file_size=5_000_000,
            ).props('accept=".csv" flat').classes("w-full")
            ui.label("Or paste the CSV content:").classes("text-body2 text-grey-7 q-mt-sm")
            pasted_csv = ui.textarea(placeholder="name,prompt\n…").props("outlined autogrow").classes("w-full")
            tasks_area = ui.column().classes("w-full gap-2")
            actions_area = ui.row().classes("uw-dialog-footer")
            with actions_area:
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button(
                    "Read pasted CSV",
                    icon="upload",
                    on_click=lambda: _show_import_picker(
                        str(pasted_csv.value or ""), dialog, instance, tasks_area, actions_area
                    ),
                ).props("flat no-caps color=primary")
    dialog.open()


async def _handle_tasks_upload(event: Any, dialog: Any, instance: str, tasks_area: Any, actions_area: Any) -> None:
    """Parse the uploaded CSV, then show its tasks with checkboxes.

    NiceGUI 3 hands ``on_upload`` an :class:`UploadEventArguments` whose payload
    is ``event.file`` (a :class:`FileUpload` with an ASYNC ``read``); older
    versions exposed a spooled file as ``event.content``. Read both shapes, and
    keep the handler ``async`` so the awaited read runs without blocking the UI.

    The parse is pure (``domain.task_import``): bad rows are reported and
    skipped instead of aborting the file. Name collisions with existing or
    in-flight runs are resolved to ``"<id> copy"`` when the rows are shown, so
    the picker names what will actually be created.
    """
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
    _show_import_picker(text, dialog, instance, tasks_area, actions_area)


def _show_import_picker(text: str, dialog: Any, instance: str, tasks_area: Any, actions_area: Any) -> None:
    """Parse CSV text (uploaded file or pasted content), then show the picker.

    The parse is pure (``domain.task_import``): bad rows are reported and
    skipped instead of aborting the CSV. Name collisions with existing or
    in-flight runs are resolved to ``"<id> copy"`` when the rows are shown, so
    the picker names what will actually be created.
    """
    parsed = parse_tasks_csv(text)
    if not parsed.ok:
        ui.notify(parsed.error, type="negative", multi_line=True)
        return
    try:
        taken = [run.run_id for run in list_runs(instance)]
        taken.extend(claim.run_id for claim in operation_gate.run_claims(instance))
    except Exception as exc:  # noqa: BLE001 — refuse rather than overwrite a run
        ui.notify(f"Could not list the existing tasks: {exc}", type="negative")
        return
    planned = assign_names(parsed.tasks, taken)
    rows = [
        {
            "id": str(index),
            "name": name,
            "prompt": _clip_prompt(task.prompt),
        }
        for index, (name, task) in enumerate(planned)
    ]
    tasks_area.clear()
    actions_area.clear()
    with tasks_area:
        ui.label(f"{len(rows)} task(s) read. Choose which ones to import.").classes("text-body2 text-grey-7")
        table = (
            ui.table(
                rows=rows,
                columns=[
                    {"name": "name", "label": "Task", "field": "name", "align": "left", "sortable": True},
                    {
                        "name": "prompt",
                        "label": "Prompt",
                        "field": "prompt",
                        "align": "left",
                        "sortable": False,
                        "style": "max-width: 460px; white-space: normal; word-break: break-word",
                    },
                ],
                row_key="id",
                selection="multiple",
                pagination={"rowsPerPage": 0},
            )
            .props("flat separator=none")
            .classes("w-full uw-table")
        )
        # Default: everything. The operator unticks what should not be created.
        table.selected = list(rows)
        table.update()
        if parsed.skipped:
            ui.label("Skipped rows: " + "; ".join(parsed.skipped)).classes("text-caption text-orange-9")
    with actions_area:
        ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
        ui.button(
            "Import selected",
            icon="upload",
            on_click=lambda: _import_selected_tasks(dialog, table, planned, instance),
        ).props("unelevated no-caps color=primary")


def _clip_prompt(prompt: str, limit: int = 140) -> str:
    """One-line preview of an imported task's prompt (pure)."""
    text = " ".join((prompt or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _import_selected_tasks(dialog: Any, table: Any, planned: tuple[tuple[str, Any], ...], instance: str) -> None:
    """Persist the tasks ticked in the import picker as prompt-only runs."""
    chosen = {str(row.get("id")) for row in (table.selected or []) if isinstance(row, dict)}
    selected = [pair for index, pair in enumerate(planned) if str(index) in chosen]
    if not selected:
        ui.notify("Select at least one task to import.", type="warning")
        return
    # Recompute the names against the CURRENT runs: a task created while the
    # picker was open must not be overwritten.
    try:
        taken = [run.run_id for run in list_runs(instance)]
        taken.extend(claim.run_id for claim in operation_gate.run_claims(instance))
    except Exception as exc:  # noqa: BLE001 — refuse rather than overwrite a run
        ui.notify(f"Could not list the existing tasks: {exc}", type="negative")
        return
    renamed = assign_names([task for _name, task in selected], taken)
    result = _import_tasks(renamed, instance)
    if result is _ABORT:
        return
    dialog.close()
    ui.notify(f"Imported {len(renamed)} task(s) as Drafted", type="positive")
    _broadcast_rows(instance)


def _import_tasks(planned: tuple[tuple[str, Any], ...], instance: str) -> Any:
    """Persist the parsed tasks as prompt-only ``not_planned`` runs."""
    if _session_ended(instance):
        return _ABORT
    try:
        create_not_planned_tasks(instance, planned, created_by=session_user())
    except Exception as exc:  # noqa: BLE001 — surface the failure, keep the table consistent
        logger.exception("task import failed")
        ui.notify(f"Import failed: {exc}", type="negative", multi_line=True)
        _broadcast_rows(instance)
        return _ABORT
    return None


def _on_plan(e: Any) -> None:
    """Open the preparation confirmation for the row's task."""
    run_id = e.args["name"] if isinstance(e.args, dict) else e.args
    _plan_task_dialog(run_id)


def _plan_task_dialog(run_id: str) -> None:
    """Show the saved prompt, then let the operator prepare the task explicitly.

    Preparation is the normal AI generation pass (script + automatic planning
    scan) — this dialog is the only trigger for an imported task. It does not
    write to Uwazi.
    """
    instance = page_instance_url()
    if _session_ended(instance):
        return
    try:
        detail = get_run(instance, run_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to load task: {exc}", type="negative", multi_line=True)
        return
    if detail.status is not RunStatus.NOT_PLANNED:
        ui.notify("This task is no longer a draft", type="info")
        return
    with context.client.layout:
        with (
            ui.dialog() as dialog,
            ui.card().classes("w-full max-w-2xl uw-dialog").style("height: 80dvh; max-height: 900px"),
        ):
            dialog.props("no-backdrop-dismiss")
            modal_header(dialog, f"Prepare task — {run_id}")
            ui.label(
                "This uses the AI to prepare the task: it writes the script and builds the review table. "
                "It does not change Uwazi."
            ).classes("text-body2 text-grey-7")
            ui.textarea(value=detail.prompt).props("readonly outlined").classes("w-full uw-prepare-prompt")
            remarks_input = (
                ui.textarea(
                    "Remarks (optional)",
                    placeholder="Add a note or remark for the AI before the task runs…",
                )
                .props("outlined autogrow input-style='min-height: 100px;'")
                .classes("w-full q-mt-md")
            )
            ui.label(
                "The remark is stored as another prompt-chat turn: it shows up in the prompt conversation "
                "and the generated task is prepared with it."
            ).classes("text-caption text-grey-7")
            with ui.row().classes("uw-dialog-footer").style("margin-top: auto"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button(
                    "Prepare task",
                    icon="play_arrow",
                    on_click=lambda: _plan_task_confirmed(dialog, detail, remarks_input.value),
                ).props("unelevated no-caps color=primary")
    dialog.open()


def _plan_task_confirmed(dialog: Any, detail: Any, remarks: str = "") -> None:
    """Close the dialog and start planning the task with its prompt + remarks."""
    dialog.close()
    _start_task_planning(detail, remarks)


def _start_task_planning(detail: Any, remarks: str = "") -> None:
    """Launch the generation/planning pass for an imported ``NOT_PLANNED`` task."""
    instance = page_instance_url()
    if _session_ended(instance):
        return
    credentials = credentials_for_instance(instance)
    if credentials is None:
        ui.notify("Not logged in to Uwazi — log in again", type="negative")
        return
    try:
        validation_config = run_validation_config(instance, detail.run_id)
        task_scope = run_task_scope(instance, detail.run_id)
    except Exception:  # noqa: BLE001 — an unreadable optional recipe must not block planning
        validation_config = None
        task_scope = None
    validated_prompt = detail.validated_prompt
    if (remarks or "").strip():
        validated_prompt = append_operator_note(
            detail.prompt,
            detail.validated_prompt,
            remarks,
            stamp=datetime.now().isoformat(timespec="minutes"),
        )
    _start_generation(
        detail.run_id,
        detail.prompt,
        credentials.user,
        credentials.password,
        instance=instance,
        validated_prompt=validated_prompt,
        budget=detail.llm_budget,
        validation_config=validation_config,
        entity_dates=detail.entity_dates,
        script_llm=detail.script_llm,
        task_scope=task_scope,
    )


def _bulk_delete_selected() -> None:
    """Open one confirmation for every checked task, then delete them all.

    The claims are taken when the operator CONFIRMS (not here), so closing the
    dialog leaves nothing held. Only a selected run that is ALREADY busy
    refuses the action; unrelated runs never block each other.
    """
    selected: list[str] = list(getattr(context.client, "_task_selection", []))
    if not selected:
        ui.notify("Nothing selected", type="warning")
        return
    instance = page_instance_url()
    if _session_ended(instance):
        return
    busy = [run_id for run_id in selected if _run_is_busy(instance, run_id)]
    if busy:
        ui.notify(
            "Cannot delete now: " + "; ".join(_busy_run_text(instance, run_id) for run_id in busy),
            type="warning",
            multi_line=True,
        )
        return

    names = ", ".join(repr(r) for r in selected)
    _confirm_dialog(
        "Delete selected tasks",
        f"Permanently remove {len(selected)} task(s): {names}? This deletes each run folder. "
        "If a run is EXECUTED, revert will no longer be possible.",
        lambda: _delete_selected_and_release(selected, instance),
        success_msg=f"Deleted {len(selected)} task(s)",
        instance=instance,
    )


def _delete_selected_and_release(selected: list[str], instance: str) -> Any:
    """Delete every selected run under ATOMIC per-run claims; always release."""
    if not _try_claim_bulk(instance, selected, "deleting"):
        busy = [run_id for run_id in selected if _run_is_busy(instance, run_id)]
        ui.notify(
            "Cannot delete now: " + "; ".join(_busy_run_text(instance, run_id) for run_id in busy),
            type="warning",
            multi_line=True,
        )
        return _ABORT
    deleted = 0
    try:
        for run_id in selected:
            delete_run(instance, run_id)
            deleted += 1
    finally:
        if deleted:
            selection = getattr(context.client, "_task_selection", [])
            context.client._task_selection = [run_id for run_id in selection if run_id not in set(selected)]
            # Quasar's footer banner counts ``table.selected``, not our list:
            # pruning only the ids left it saying "2 records selected" under a
            # table that no longer had those rows. The rows here are still the
            # STALE page payload, so ``_prune_table_selection`` cannot see the
            # deletion — drop the removed ids explicitly.
            table = getattr(context.client, "_runs_table", None)
            if table is not None and not table.is_deleted:
                removed = set(selected)
                table.selected = [
                    row for row in (table.selected or []) if not (isinstance(row, dict) and row.get("id") in removed)
                ]
                table.update()
        # Release AFTER pruning: its broadcast refreshes the toolbar from the
        # pruned selection, so the Delete button disables immediately.
        _release_bulk_claim(instance, selected)
    return None


def _on_review(e: Any) -> None:
    """Open the run's review page — the primary write path (accept writes there).

    A row being CREATED has no run on disk yet: its placeholder is clickable
    until the 5s refresh re-renders it with the button disabled, so the click
    is refused here as well instead of opening a page for a missing run.
    """
    run_id = e.args["name"] if isinstance(e.args, dict) else e.args
    _open_review(run_id)


def _on_row_click(e: Any) -> None:
    """Open the clicked task's review page, unless the click was a control.

    Quasar emits ``rowClick`` for every click inside a body row, including the
    selection checkbox and the action buttons. The page's capture listener
    tags those events (``__ompControlClick``) before they bubble, so a control
    click keeps doing its own job and only a click on the row itself navigates.
    """
    args = getattr(e, "args", None)
    if not isinstance(args, list) or not args:
        return
    event = args[0] if isinstance(args[0], dict) else {}
    if event.get("__ompControlClick"):
        return
    row = next((arg for arg in args if isinstance(arg, dict) and ("name" in arg or "id" in arg)), None)
    if row is None:
        return
    run_id = row.get("name") or row.get("id")
    if run_id:
        _open_review(run_id)


def _open_review(run_id: str) -> None:
    """Validate the run state, then navigate to its review page."""
    instance = page_instance_url()
    try:
        detail = get_run(instance, run_id)
    except Exception:  # noqa: BLE001 — no manifest yet is the normal case here
        claim = operation_gate.run_claim(instance, run_id)
        if claim is not None and claim.kind == "creating":
            ui.notify("This task is still being created — the review table opens when generation finishes", type="warning")
            return
    else:
        if detail.status is RunStatus.NOT_PLANNED:
            ui.notify("This task is still a draft — use “Prepare task” first", type="warning")
            return
    ui.navigate.to(page_link(f"/review/{run_id}"))


def _on_delete(e: Any) -> None:
    run_id = e.args["name"] if isinstance(e.args, dict) else e.args
    _delete_dialog(run_id)


def _on_rowmenu(e: Any) -> None:
    """Open the page-level row menu for the clicked run at the click position.

    ``e.args`` is ``[row, click_event]``; only ``clientX``/``clientY`` survive
    event serialization. Conditional items (Plan / Retry / Error details) are
    toggled per the run's state, then the row's click is replayed on the
    off-screen anchor so Quasar positions the menu at the cursor
    (``touch-position``).
    """
    args = e.args if isinstance(e.args, list) else [e.args]
    row = args[0] if args else {}
    run_id = row["name"] if isinstance(row, dict) else row
    click = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
    app.storage.client["rowmenu_run"] = run_id
    show_plan = False
    show_retry = False
    show_errors = False
    show_copy = False
    try:
        detail = get_run(page_instance_url(), run_id)
        show_plan = detail.status is RunStatus.NOT_PLANNED
        show_retry = detail.status is RunStatus.GENERATION_FAILED
        show_errors = bool(detail.error)
        show_copy = True
    except Exception:  # noqa: BLE001 — a missing run just hides the conditional items
        pass
    context.client._row_menu_review.set_visibility(not show_plan)  # noqa: SLF001
    context.client._row_menu_plan.set_visibility(show_plan)  # noqa: SLF001
    context.client._row_menu_retry.set_visibility(show_retry)  # noqa: SLF001
    context.client._row_menu_errors.set_visibility(show_errors)  # noqa: SLF001
    context.client._row_menu_copy.set_visibility(show_copy)  # noqa: SLF001

    anchor = context.client._row_menu_anchor  # noqa: SLF001
    client_x = int(click.get("clientX", 0) or 0)
    client_y = int(click.get("clientY", 0) or 0)
    ui.run_javascript(
        f"""
        (() => {{
          const anchor = getHtmlElement({anchor.id});
          anchor.dispatchEvent(new MouseEvent('click', {{clientX: {client_x}, clientY: {client_y}, bubbles: true}}));
        }})()
        """
    )
