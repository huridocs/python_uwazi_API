"""The prompt-improvement CHAT: the modal the operator revises a run's prompt in.

The chat opens with the run's ORIGINAL prompt and the validation step's resolved
clarifications (both read-only context), then the operator types free-form
requests. The chat has ONE input action: **Send**. Sending appends the request
as its OWN bubble; adding to the conversation never triggers the LLM
clarification step or its questions. Pressing Run is the moment clarification
runs: the clarifying questions open in their own modal (the same checkbox cards
as the New task wizard's validation step), and answering or skipping them
continues into the regeneration and review-table rebuild. The operator's
answers are folded into the SAME bubble as that request, in the wizard's
``Clarifications (resolved during validation):`` format, so every bubble has the
same shape. The clarification step's restatement ("Understanding") and its
questions are shown as context bubbles AND recorded in the history, so the
generation LLM receives them too.

Every prompt bubble carries a status badge: **Run** once the prompt is part of
the script's current prompt, **Not run yet** while it waits for the Run button.
The base prompt (original + clarifications) and each prior request recovered
from the persisted prompt get their own bubble, so re-opening the chat never
folds several prompts into one block. Every bubble is painted with the modal's
own light-blue background (``rgb(198, 220, 236)``), scoped to a
``prompt-bubble`` class so Quasar's default chat colors are untouched elsewhere.

After the last bubble a single **Run modifications** button appears, and only
when the chat has changes. It regenerates the run's script from the WHOLE
user-and-clarifications conversation and reconciles the result into the ONE
live review table — the rows the new script still produces keep their identity
and status, changed rows go back to pending, and rows it no longer produces are
deleted (only an APPLIED write stays, as the run's history). While that runs, the
modal shows a spinner with the backend's current
stage (regenerating the script, saving it, recomputing the table) and a start
toast; the closing toast reports the reconciliation counts.

The chat's history is persisted server-side in the instance's ``feedback.db``
(prompt threads/messages/versions), alongside the durable manifest
``validated_prompt`` mirror. Pending feedback entries live there too, so a
flagged correction survives closing the dialog, a browser refresh or a server
restart. Each Run generates a FRESH script from the folded context with the
CURRENT system prompt; no old generation conversation is replayed.

The improvement flow does NOT open the LLM-spend approval dialog: a
clarification turn is one tool-free request and the Run is the run's normal
planning pass, so both run on the configured default caps without asking the
operator to review caps or estimates.

The modal also serves the entity window's **Fix the prompt** action. Each click
adds a :class:`SuggestionCorrection` — the entity, property, Uwazi's current
value and the wrong proposed value — to the chat's PENDING FIXES, so the
operator can flag several wrong rows, reopening the chat for each. One "Add all
fixes to the prompt" folds them into a single request
(``combined_correction_request``), which continues through the SAME
clarification/questions/Run path. The Run ALWAYS sends the run's current script
alongside the prompt, so the generator revises the script the operator already
reviewed (with the same authoring and benchmark tools available) instead of
recreating it from the prompt alone.

The modal chrome (the header with its top-right Close) is reused from
:mod:`uwazi_admin_agent.drivers.web.task_dialogs` rather than re-implemented.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from nicegui import background_tasks, context, ui

from uwazi_admin_agent.configuration import (
    PREDICTION_DEFAULT_MAX_COST,
    PREDICTION_DEFAULT_MAX_REQUESTS,
)
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.domain.llm_script_usage import apply_script_llm_usage
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    build_final_prompt_from_chat,
    discard_message,
    mark_prompts_applied,
    pending_prompt_count,
)
from uwazi_admin_agent.domain.prompt_feedback import (
    FeedbackEntry,
    correction_of,
    feedback_display_summary,
)
from uwazi_admin_agent.domain.prompt_revision import (
    SuggestionCorrection,
    combined_correction_request,
)
from uwazi_admin_agent.domain.prompt_validation import QuestionAnswer, build_final_prompt
from uwazi_admin_agent.drivers.web.cost_dialog import SpendEstimate, build_budget
from uwazi_admin_agent.drivers.web.operation_gate import (
    release_run,
    run_claim,
    run_claim_text,
    set_claim_note,
    try_claim_run,
)
from uwazi_admin_agent.drivers.web.run_service import (
    append_prompt_message,
    attach_feedback_to_turn,
    clarify_prompt,
    delete_prompt_messages,
    detach_feedback_for_turn,
    discard_pending_feedback,
    ensure_prompt_thread,
    get_prompt_rebuild_allowed,
    list_pending_feedback,
    mark_prompt_thread_applied,
    read_run_script,
    regenerate_from_chat,
    save_pending_feedback,
    set_feedback_reasons,
    update_prompt_message_text,
)
from uwazi_admin_agent.drivers.web.session import credentials_for_instance, page_instance_url, session_user
from uwazi_admin_agent.drivers.web.task_dialogs import enter_activates, modal_header

# The projected output tokens per regeneration turn (the Run button's planning
# pass). The clarification turns are cheap and run on the configured defaults.
_CHAT_OUT_TOKENS: int = 1024

# The status badge on every prompt bubble. "Applied" means the prompt is part of
# the script's current prompt (it was written); "Not applied yet" means the
# operator wrote it and has not pressed Apply since.
_PROMPT_STATUS_TEXT: dict[ChatPromptStatus, str] = {
    ChatPromptStatus.APPLIED: "Applied",
    ChatPromptStatus.PENDING: "Not applied yet",
}
_PROMPT_STATUS_COLOR: dict[ChatPromptStatus, str] = {
    ChatPromptStatus.APPLIED: "green",
    ChatPromptStatus.PENDING: "orange",
}

# Every prompt bubble carries this class so the modal paints its background
# without touching Quasar's own chat colors. Quasar fills a received bubble with
# ``background: currentColor`` and sets that color on ``.q-message-text--received``,
# so overriding the color there (leaving the inner content black) is what
# changes the bubble background.
PROMPT_BUBBLE_CLASS = "prompt-bubble"
PROMPT_BUBBLE_BACKGROUND = "var(--uw-carbon-tint)"
_PROMPT_BUBBLE_CSS = (
    f"<style>.{PROMPT_BUBBLE_CLASS} .q-message-text--received {{ color: {PROMPT_BUBBLE_BACKGROUND} !important; }}</style>"
)


def _stamp() -> str:
    """The current time as a short display stamp (for the chat messages)."""
    return datetime.now().astimezone().strftime("%H:%M")


def _regeneration_estimate(run_id: str) -> SpendEstimate:
    """The silent budget source for the Run button's regeneration + planning pass.

    The projection is the CURRENT script's own LLM call sites (the planning
    pass runs the script once) plus the generation call itself. The entity
    count is unknown until the pass runs.
    """
    try:
        script = read_run_script(page_instance_url(), run_id)
    except OSError:
        script = ""
    usage = apply_script_llm_usage(script)
    return SpendEstimate(
        title="Regenerate and update the table",
        detail="Regenerate the script from the chat, then re-plan it over the whole table.",
        n_calls=usage.calls_per_entity + 1,
        n_entities=0,
        est_in_tokens_per_call=0,
        est_out_tokens_per_call=_CHAT_OUT_TOKENS,
        default_max_cost=PREDICTION_DEFAULT_MAX_COST,
        default_max_requests=PREDICTION_DEFAULT_MAX_REQUESTS,
        notes=[
            "The request count is a projection: the script's own LLM calls are per entity, "
            "and the entity count is only known once the pass runs.",
        ],
    )


def _notify_instance(instance: str, message: str, type_: str = "positive", **kwargs: Any) -> None:
    """Toast every client of ``instance`` (background-safe, dead clients skipped).

    The Run's background task outlives the modal: when the page navigates to
    the tasks table the dialog's client is deleted, so a ``ui.notify`` against
    it would warn ("Client has been deleted"). The instance broadcast reaches
    whichever page is still open instead.
    """
    if not instance:
        return
    # Local import: the app package imports this module, so a top-level import
    # would close the cycle.
    from uwazi_admin_agent.drivers.web.app.state import _broadcast_notify

    _broadcast_notify(instance, message, type=type_, **kwargs)


def _broadcast_run_rows(instance: str) -> None:
    """Push fresh task rows so the run's ``regenerating`` badge appears at once."""
    if not instance:
        return
    from uwazi_admin_agent.drivers.web.app.broadcast import _broadcast_rows

    _broadcast_rows(instance)


def prompt_chat_dialog(
    run_id: str,
    on_table_changed: Callable[[], None] | None = None,
    *,
    correction: SuggestionCorrection | None = None,
    on_run_started: Callable[[], None] | None = None,
    on_feedback_changed: Callable[[], None] | None = None,
) -> None:
    """Open the prompt-improvement chat for ``run_id``.

    ``on_table_changed`` is called after the chat's Run button rewrote the
    review table, so the page behind the modal can repaint it. It is optional:
    the runs table opens the modal without one.

    ``correction`` opens the modal in CORRECTION mode, from the entity window's
    "Fix the prompt" action: the flagged row joins the chat's pending fixes.
    The operator can open the chat again for ANOTHER wrong row; each flag is
    added to the same list, and one "Add all fixes to the prompt" turns them
    into one request, which the Run regenerates with the current script in
    hand (and the same authoring/benchmark tools the first turn had).

    ``on_run_started`` is called right after the regeneration is claimed and
    launched. The review page uses it to move to the tasks window, where the
    run's row shows the ``regenerating`` state while the script is rebuilt.
    """
    instance = page_instance_url()
    user = session_user()
    try:
        detail = ensure_prompt_thread(instance, run_id, user)
        prompt_rebuild_allowed = get_prompt_rebuild_allowed(instance, run_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to load run: {exc}", type="negative", multi_line=True)
        return

    # The bubble color: injected with the dialog (not the page) so both pages
    # that can open the chat get it, and an already-built page is updated too.
    ui.add_head_html(_PROMPT_BUBBLE_CSS)

    # The chat's state: the history (what the generation LLM sees), plus the UI
    # handles the handlers need to touch. ``_unrun_bubbles`` holds the prompt
    # bubbles written in THIS session that a successful Run has not applied yet.
    state: dict[str, Any] = {
        "run_id": run_id,
        "thread_id": detail.thread.id,
        "history": list(detail.messages),
        "baseline": detail.thread.baseline_prompt,
        "busy": False,
        "dirty": False,
        "on_feedback_changed": on_feedback_changed,
        # The wrong rows the operator flagged for THIS run, loaded from the
        # durable feedback store. Each "Fix the prompt" click adds one; nothing
        # is sent until the operator presses "Add all fixes to the prompt",
        # which turns them into ONE request so a single regeneration fixes them all.
        "prompt_rebuild_allowed": prompt_rebuild_allowed,
        "corrections": [],
        "_correction_cards": [],
        "_pending_index": None,
        "_pending_request": None,
        "_pending_bubble": None,
        "_unrun_bubbles": [],
        "_run_spinner": None,
        "_run_status": None,
    }

    client = context.client
    state["_client"] = client

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl uw-dialog").props("style=height:85dvh"):
            state["_dialog"] = dialog
            with ui.column().classes("w-full h-full items-stretch no-wrap"):
                modal_header(dialog, f"Fix prompt — {run_id}" if correction is not None else f"Prompt — {run_id}")
                scroll = ui.scroll_area().classes("w-full grow")
                with scroll:
                    messages = ui.column().classes("w-full gap-2")
                    run_area = ui.row().classes("w-full q-mt-sm")
                state["_scroll"] = scroll
                state["_messages"] = messages
                with ui.row().classes("w-full items-end no-wrap gap-2 shrink-0 uw-chat-panel"):
                    request_input = (
                        ui.textarea(placeholder="Describe the change you want…")
                        .classes("w-full font-mono")
                        .props("outlined autogrow input-style='min-height: 60px;'")
                    )
                    send_button = ui.button("Send", icon="send", on_click=lambda: _send(state, request_input)).props(
                        "unelevated no-caps color=primary"
                    )
                    state["_send_button"] = send_button

            run_button = None
            spinner = None
            status_label = None
            with run_area:
                if prompt_rebuild_allowed:
                    spinner = ui.spinner(size="sm", color="primary")
                    status_label = ui.label("").classes("text-caption text-grey-7")
                    run_button = ui.button(
                        "Apply modifications",
                        icon="play_arrow",
                        on_click=lambda: _run_clicked(state, on_table_changed, on_run_started),
                    ).props("unelevated no-caps color=primary")
                else:
                    ui.label(
                        "You can keep adding prompt explanations and fixes here. Rebuilding the script and "
                        "review table from the prompt is disabled for this task."
                    ).classes("text-caption text-grey-7 q-pa-sm")
            if run_button is not None:
                run_button.set_visibility(False)
                spinner.set_visibility(False)
                state["_run_button"] = run_button
                state["_run_spinner"] = spinner
                state["_run_status"] = status_label

            _load_persisted_context(state, detail)
            if correction is not None:
                try:
                    save_pending_feedback(instance, run_id, correction, user)
                except Exception as exc:  # noqa: BLE001 — the dialog reports, never crashes
                    ui.notify(f"Failed to save prompt feedback: {exc}", type="negative")
                else:
                    _notify_feedback_changed(state)
            try:
                state["corrections"] = list_pending_feedback(instance, run_id)
            except Exception as exc:  # noqa: BLE001
                state["corrections"] = []
                ui.notify(f"Failed to load prompt feedback: {exc}", type="negative")
            if state["corrections"]:
                _render_corrections_card(state)
            state["dirty"] = pending_prompt_count(state["history"]) > 0
            _refresh_run_button(state)

    # Enter sends; Shift+Enter inserts a newline. The SAME handler serves the
    # button and the key, so the two paths cannot drift.
    def _on_enter(event: Any) -> None:
        modifiers = getattr(event.args, "modifiers", None)
        if modifiers is not None and getattr(modifiers, "shift", False):
            return  # Shift+Enter: leave the newline in the textarea
        _send(state, request_input)

    if request_input is not None:
        request_input.on("keydown.enter", _on_enter)

    dialog.open()


def _add_prompt_bubble(
    state: dict[str, Any],
    text: str,
    stamp: str,
    *,
    label: str = "Prompt",
    status: ChatPromptStatus = ChatPromptStatus.PENDING,
) -> dict[str, Any]:
    """Render ONE prompt bubble with its own run-status badge.

    One bubble per prompt (never one bubble holding the whole conversation), so
    the operator can point at the exact request they wrote. The badge says
    whether that prompt is already part of the script ("Applied") or is still
    waiting for the Run button ("Not run yet"). A PENDING bubble also carries a
    remove button: an unexecuted prompt is just a message in the chat, so the
    operator can drop it after changing their mind. The returned handle lets a
    successful Run flip the badge in place.
    """
    handle: dict[str, Any] = {
        "root": None,
        "status": None,
        "status_value": status,
        "remove": None,
        "message": None,
        "understanding": None,
    }
    with state["_client"]:
        with state["_messages"]:
            with ui.column().classes("w-full gap-0") as root:
                handle["root"] = root
                with ui.row().classes("items-center gap-2 q-ml-sm no-wrap"):
                    ui.label(label).classes("text-caption text-weight-medium")
                    handle["status"] = ui.badge(
                        _PROMPT_STATUS_TEXT[status],
                        color=_PROMPT_STATUS_COLOR[status],
                    ).props("rounded")
                    if stamp:
                        ui.label(stamp).classes("text-caption text-grey-6")
                    if status is ChatPromptStatus.PENDING:
                        handle["remove"] = (
                            ui.button(icon="delete_outline", on_click=lambda: _remove_prompt(state, handle))
                            .props("flat dense round size=sm")
                            .tooltip("Remove this prompt")
                        )
                ui.chat_message(text=text, sent=False).classes(PROMPT_BUBBLE_CLASS)
    return handle


def _set_bubble_status(state: dict[str, Any], handle: dict[str, Any], status: ChatPromptStatus) -> None:
    """Flip one prompt bubble's run-status badge (in place)."""
    handle["status_value"] = status
    badge = handle.get("status")
    remove = handle.get("remove")
    badge_alive = badge is not None and not badge.is_deleted
    remove_alive = remove is not None and not remove.is_deleted
    if not (badge_alive or remove_alive):
        return
    with state["_client"]:
        if badge_alive:
            badge.set_text(_PROMPT_STATUS_TEXT[status])
            badge.set_background_color(_PROMPT_STATUS_COLOR[status])
        # Once the Run applied the prompt, it is no longer discardable.
        if status is ChatPromptStatus.APPLIED and remove_alive:
            remove.delete()


def _delete_bubble(state: dict[str, Any], handle: dict[str, Any] | None) -> None:
    """Remove one prompt bubble (used when its text is replaced)."""
    root = handle.get("root") if handle else None
    if root is not None and not root.is_deleted:
        with state["_client"]:
            root.delete()


def _close_questions(state: dict[str, Any]) -> None:
    """Close the clarifications modal, if it is open (a discarded prompt has none)."""
    dialog = state.get("_questions_dialog")
    if dialog is not None and not dialog.is_deleted:
        dialog.close()


def _close_dialog(state: dict[str, Any]) -> None:
    """Close the prompt modal once the Run starts (the tasks table shows it running)."""
    dialog = state.get("_dialog")
    if dialog is not None and not dialog.is_deleted:
        with state.get("_client"):
            dialog.close()


def _reindex_pending(state: dict[str, Any]) -> None:
    """Point ``_pending_index`` at the pending bubble's message after a removal.

    Removing an EARLIER bubble shifts every later history index, so the stored
    index cannot be trusted; the pending message is found by identity instead.
    A ``skipped`` request (no pending request text) stays unindexed.
    """
    pending = state.get("_pending_bubble")
    if pending is None or state.get("_pending_request") is None:
        return
    message = pending.get("message")
    state["_pending_index"] = next(
        (index for index, item in enumerate(state["history"]) if item is message),
        None,
    )


def _set_removals_enabled(state: dict[str, Any], enabled: bool) -> None:
    """Enable/disable the remove buttons while a turn or a Run is in flight."""
    for handle in state.get("_unrun_bubbles", []):
        button = handle.get("remove")
        if button is not None and not button.is_deleted:
            with state.get("_client"):
                button.enable() if enabled else button.disable()


def _remove_prompt(state: dict[str, Any], handle: dict[str, Any]) -> None:
    """Discard ONE not-yet-applied prompt and the understanding it produced.

    Only pending prompts are removable: a successful Run deletes the button.
    The history is the source of truth, so the message is dropped from it
    first (by identity, never by text), then the bubble, the pending
    bookkeeping and the Run button follow.
    """
    if state["busy"]:
        ui.notify("Wait for the current step to finish", type="warning")
        return
    message = handle.get("message")
    understanding = handle.get("understanding")
    follow_up = understanding.get("message") if understanding else None
    instance = page_instance_url()
    if message is not None and getattr(message, "id", None) is not None:
        ids = [message.id]
        if follow_up is not None and getattr(follow_up, "id", None) is not None:
            ids.append(follow_up.id)
        try:
            delete_prompt_messages(instance, state["thread_id"], ids)
            detach_feedback_for_turn(instance, message.id)
        except Exception as exc:  # noqa: BLE001 — keep the prompt when persistence fails
            ui.notify(f"Failed to discard prompt message: {exc}", type="negative")
            return
        try:
            state["corrections"] = list_pending_feedback(instance, state["run_id"])
        except Exception:  # noqa: BLE001 — the store is optional for the repaint
            state["corrections"] = []
        _render_corrections_card(state)
        _notify_feedback_changed(state)
    if message is not None:
        state["history"] = discard_message(state["history"], message, follow_up)
    if understanding is not None:
        _delete_bubble(state, {"root": understanding.get("root")})
    if state.get("_pending_bubble") is handle:
        state["_pending_index"] = None
        state["_pending_request"] = None
        state["_pending_bubble"] = None
        _close_questions(state)
    state["_unrun_bubbles"] = [item for item in state.get("_unrun_bubbles", []) if item is not handle]
    _delete_bubble(state, handle)
    _reindex_pending(state)
    state["dirty"] = pending_prompt_count(state["history"]) > 0
    _refresh_run_button(state)


def _initial_bubbles(
    baseline: str,
    history: list[ChatMessage],
) -> list[tuple[str, str, str, ChatPromptStatus]]:
    """The bubbles a re-opened chat renders, in display order (pure).

    Returns one ``(label, text, stamp, status)`` per bubble: the base prompt
    first, then EVERY prior message in chat order — each operator request and
    each clarification "Understanding" the assistant recorded, so the reopened
    chat shows the same context the generation LLM receives. Keeping this pure
    lets the test prove the recovered history is not collapsed into one bubble.
    """
    bubbles: list[tuple[str, str, str, ChatPromptStatus]] = []
    if baseline:
        bubbles.append(("Base prompt", baseline, "", ChatPromptStatus.APPLIED))
    for message in history:
        if message.role is ChatRole.OPERATOR:
            bubbles.append(("Prompt", message.text, message.stamp, message.status))
        elif message.role is ChatRole.ASSISTANT and (message.text.strip() or message.questions):
            bubbles.append(("Understanding", message.text, message.stamp, ChatPromptStatus.APPLIED))
    return bubbles


def _load_persisted_context(state: dict[str, Any], detail: Any) -> None:
    """Show the persisted prompt conversation: base prompt plus every message."""
    baseline = detail.thread.baseline_prompt or ""
    if baseline:
        _add_prompt_bubble(state, baseline, "", label="Base prompt", status=ChatPromptStatus.APPLIED)
    pending_handle: dict[str, Any] | None = None
    for message in detail.messages:
        if message.role is ChatRole.SYSTEM:
            pending_handle = None
            continue
        if message.role is ChatRole.OPERATOR:
            handle = _add_prompt_bubble(state, message.text, message.stamp, label="Prompt", status=message.status)
            handle["message"] = message
            if message.status is ChatPromptStatus.PENDING:
                state["_unrun_bubbles"].append(handle)
                pending_handle = handle
            else:
                pending_handle = None
            continue
        if message.role is ChatRole.ASSISTANT:
            if message.text.strip() or message.questions:
                root = _add_understanding_bubble(state, message.text, message.questions)
                if pending_handle is not None:
                    pending_handle["understanding"] = {"message": message, "root": root}
            pending_handle = None


def _notify_feedback_changed(state: dict[str, Any]) -> None:
    """Tell the page behind the modal that active feedback marks may have changed."""
    callback = state.get("on_feedback_changed")
    if callback is None:
        return
    try:
        callback()
    except Exception:  # noqa: BLE001 — a repaint failure must not break the dialog
        pass


def _render_corrections_card(state: dict[str, Any]) -> None:
    """(Re)draw the pending-fixes panel below the conversation."""
    client = state["_client"]
    for card in state.get("_correction_cards", []):
        if card is not None and not card.is_deleted:
            with client:
                card.delete()
    state["_correction_cards"] = []
    corrections: list[FeedbackEntry] = state.get("corrections", [])
    if not corrections:
        return
    with client:
        with state["_messages"]:
            with ui.card().classes("w-full uw-callout-warning") as card:
                ui.label(f"Fixes to add to the prompt ({len(corrections)})").classes("text-subtitle2 text-weight-medium")
                ui.label(
                    "Flag as many wrong suggestions as you need, then add them all to the "
                    "prompt at once: one Apply regenerates the script and fixes every one."
                ).classes("text-caption text-grey-8 w-full")
                for entry in corrections:
                    ui.label(feedback_display_summary(entry)).classes("text-caption text-grey-8 w-full").style(
                        "white-space: pre-wrap"
                    )
                explanation = (
                    ui.textarea(label="Why are these suggestions wrong? (optional, applies to all)")
                    .props("outlined autogrow")
                    .classes("w-full")
                )
                with ui.row().classes("w-full justify-end"):
                    ui.button(
                        "Discard",
                        icon="delete_outline",
                        on_click=lambda: _discard_corrections(state, card),
                    ).props("flat no-caps").classes("uw-btn-ghost")
                    ui.button(
                        "Add all fixes to the prompt",
                        icon="construction",
                        on_click=lambda: _send_corrections(state, explanation, card),
                    ).props("unelevated no-caps color=negative")
    state["_correction_cards"].append(card)


def _discard_corrections(state: dict[str, Any], card: Any) -> None:
    """Dismiss every pending fix without sending them (kept in the ledger)."""
    try:
        discard_pending_feedback(page_instance_url(), state["run_id"])
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to discard prompt feedback: {exc}", type="negative")
        return
    state["corrections"] = []
    state["_correction_cards"] = [item for item in state.get("_correction_cards", []) if item is not card]
    _notify_feedback_changed(state)
    with state["_client"]:
        if not card.is_deleted:
            card.delete()


def _send_corrections(
    state: dict[str, Any],
    explanation_input: Any,
    card: Any,
) -> None:
    """Fold every pending fix into ONE request and start the chat turn.

    The request then follows the SAME path as a typed request (clarification →
    questions → Run), so correction mode adds an attachment, not a second
    conversation. The attachment is removed once it was sent: its text is now
    the request's bubble, and re-sending it would duplicate it.
    """
    if state["busy"]:
        return
    corrections: list[FeedbackEntry] = state.get("corrections", [])
    if not corrections:
        return
    reason = (explanation_input.value or "").strip()
    entry_ids = [entry.id for entry in corrections if entry.id is not None]
    if reason and entry_ids:
        try:
            set_feedback_reasons(page_instance_url(), entry_ids, reason)
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Failed to save prompt feedback: {exc}", type="negative")
            return
        corrections = [entry.model_copy(update={"reason": entry.reason or reason}) for entry in corrections]
    request = combined_correction_request([correction_of(entry) for entry in corrections])
    state["corrections"] = []
    state["_correction_cards"] = []
    _notify_feedback_changed(state)
    with state["_client"]:
        if not card.is_deleted:
            card.delete()
    _submit_request(state, request, feedback_ids=entry_ids)


def _send(state: dict[str, Any], request_input: Any) -> None:
    """Send the operator's request: append it, then run the clarification step."""
    if state["busy"]:
        return
    request = (request_input.value or "").strip()
    if not request:
        ui.notify("Type a request first", type="warning")
        return
    request_input.value = ""
    _submit_request(state, request)


def _submit_request(state: dict[str, Any], request: str, feedback_ids: list[int] | None = None) -> None:
    """Persist one operator request as its own bubble (no clarification yet).

    The clarification runs only when the operator presses Run, so adding a
    prompt or a fix never interrupts them with questions. The folded prompt
    still carries the whole context — ``build_final_prompt_from_chat``: the
    original prompt, the validation clarifications, every earlier request with
    its answers and every earlier understanding.
    """
    if state["busy"]:
        return
    stamp = _stamp()
    message = ChatMessage(
        role=ChatRole.OPERATOR,
        text=request,
        stamp=stamp,
        status=ChatPromptStatus.PENDING,
        author=session_user(),
    )
    try:
        persisted = append_prompt_message(page_instance_url(), state["thread_id"], message)
    except Exception as exc:  # noqa: BLE001 — do not mutate state when persistence fails
        ui.notify(f"Failed to save prompt feedback: {exc}", type="negative")
        return
    state["history"].append(persisted)
    state["_pending_index"] = len(state["history"]) - 1
    state["_pending_request"] = request
    handle = _add_prompt_bubble(state, request, stamp, status=ChatPromptStatus.PENDING)
    handle["message"] = persisted
    state["_pending_bubble"] = handle
    state["_unrun_bubbles"].append(handle)
    state["dirty"] = True
    if feedback_ids and persisted.id is not None:
        try:
            attach_feedback_to_turn(page_instance_url(), state["thread_id"], persisted.id, feedback_ids)
        except Exception as exc:  # noqa: BLE001
            ui.notify(f"Failed to attach prompt feedback: {exc}", type="negative")
    _refresh_run_button(state)
    _scroll_to_bottom(state)


async def _do_clarify(
    state: dict[str, Any],
    prompt: str,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Run the clarification step, record its understanding, open its questions.

    The understanding is ALWAYS recorded — even when the clarification found no
    ambiguity. It is part of the context the generation LLM receives (its own
    restatement of the intent and the questions it raised). The questions open
    now (at Run time, never when a prompt is merely added), and answering or
    skipping them continues with ``on_ready`` (the table regeneration).
    """
    instance = page_instance_url()
    credentials = credentials_for_instance(instance)
    if credentials is None:
        _set_busy(state, False)
        with state.get("_client"):
            ui.notify("Not logged in to Uwazi — log in again", type="negative")
        return
    try:
        understanding = await clarify_prompt(
            instance,
            prompt,
            credentials.user,
            credentials.password,
        )
    except Exception as exc:  # noqa: BLE001 — the chat reports; the page never crashes
        _set_busy(state, False)
        ui.notify(f"Clarification failed: {exc}", type="negative", multi_line=True)
        return
    _set_busy(state, False)
    summary = (understanding.summary or "").strip()
    if summary or understanding.questions:
        understanding_message = ChatMessage(
            role=ChatRole.ASSISTANT,
            text=summary,
            stamp=_stamp(),
            status=ChatPromptStatus.APPLIED,
            questions=list(understanding.questions),
            author="",
        )
        try:
            understanding_message = append_prompt_message(instance, state["thread_id"], understanding_message)
        except Exception as exc:  # noqa: BLE001 — keep the visible read-back even if persistence failed
            ui.notify(f"Failed to save prompt understanding: {exc}", type="negative")
        state["history"].append(understanding_message)
        root = _add_understanding_bubble(state, summary, understanding.questions)
        pending = state.get("_pending_bubble")
        if pending is not None:
            # Attached so discarding the prompt also drops its read-back.
            pending["understanding"] = {"message": understanding_message, "root": root}
    if understanding.questions:
        _open_questions_dialog(state, understanding.questions, on_continue=on_ready)
    elif on_ready is not None:
        on_ready()


def _add_understanding_bubble(state: dict[str, Any], summary: str, questions: list[Any]) -> Any:
    """Show what the clarification LLM understood, above its questions.

    Display-only context (no status badge): the read-back that catches a misread
    intent. Its text is also in the chat history, so the same words reach the
    generation LLM. The returned root lets the prompt's discard remove it too.
    """
    with state["_client"]:
        with state["_messages"]:
            with ui.column().classes("w-full gap-0") as root:
                with ui.row().classes("items-center gap-2 q-ml-sm no-wrap"):
                    ui.label("Understanding").classes("text-caption text-weight-medium")
                ui.chat_message(text=summary or "(no summary)", sent=False).classes(PROMPT_BUBBLE_CLASS)
                for question in questions:
                    ui.label(f"• {question.question}").classes("text-caption text-grey-7 q-ml-md")
    _scroll_to_bottom(state)
    return root


def _open_questions_dialog(
    state: dict[str, Any],
    questions: list[Any],
    on_continue: Callable[[], None] | None = None,
) -> None:
    """Show the clarifications in their own modal.

    The questions use the same checkbox cards as the New task wizard's
    validation step: every suggested option is a checkbox plus a free-text
    field. The free-text answer counts on its own — no extra checkbox to forget.
    Sending the answers folds them into the request's existing bubble instead of
    appending an assistant message.
    """
    client = state.get("_client")
    with client.layout:
        previous = state.get("_questions_dialog")
        if previous is not None and not previous.is_deleted:
            previous.close()
            previous.delete()

        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl uw-dialog").props("style=height:85dvh"):
            dialog.props("no-backdrop-dismiss")
            with ui.column().classes("w-full h-full items-stretch no-wrap"):
                modal_header(dialog, "Clarifying questions")
                with ui.scroll_area().classes("w-full grow q-mt-sm"):
                    with ui.column().classes("w-full gap-2"):
                        answer_widgets: list[dict[str, Any]] = []
                        for question in questions:
                            with ui.card().classes("w-full q-mb-sm uw-subcard"):
                                ui.label(question.question).classes("text-body1 text-weight-medium")
                                option_checkboxes = [ui.checkbox(option) for option in question.options]
                                custom_input = ui.input("Your answer").props("outlined dense").classes("w-full")
                                answer_widgets.append(
                                    {
                                        "question": question.question,
                                        "options": list(zip(question.options, option_checkboxes)),
                                        "custom_input": custom_input,
                                    }
                                )
                with ui.row().classes("uw-dialog-footer no-wrap shrink-0"):
                    ui.button(
                        "Skip",
                        on_click=lambda: _skip_questions(state, dialog, on_continue),
                    ).props("flat no-caps").classes("uw-btn-ghost")
                    ui.button(
                        "Send answers",
                        icon="send",
                        on_click=lambda: _submit_answers(state, dialog, answer_widgets, on_continue),
                    ).props("unelevated no-caps color=primary")
        enter_activates(dialog, lambda: _submit_answers(state, dialog, answer_widgets, on_continue))
        state["_questions_dialog"] = dialog
    dialog.open()


def _skip_questions(
    state: dict[str, Any],
    dialog: Any,
    on_continue: Callable[[], None] | None = None,
) -> None:
    """Close the clarifications without folding anything into the request."""
    dialog.close()
    state["_pending_index"] = None
    state["_pending_request"] = None
    _refresh_run_button(state)
    if on_continue is not None:
        on_continue()


def _submit_answers(
    state: dict[str, Any],
    dialog: Any,
    answer_widgets: list[dict[str, Any]],
    on_continue: Callable[[], None] | None = None,
) -> None:
    """Fold the answers into the request's bubble (no new assistant turn).

    A free-text answer counts on its own: it is the operator's custom
    resolution, whether or not a suggested option was ticked.
    """
    answers = [
        QuestionAnswer(
            question=widget["question"],
            selected=[option for option, checkbox in widget["options"] if checkbox.value],
            custom=(widget["custom_input"].value or "").strip() or None,
        )
        for widget in answer_widgets
    ]
    if not any(answer.selected or (answer.custom or "").strip() for answer in answers):
        ui.notify("Tick an option or write an answer first", type="warning")
        return
    request = state.get("_pending_request") or ""
    dialog.close()
    _update_pending_message(state, build_final_prompt(request, answers, ""))
    state["_pending_index"] = None
    state["_pending_request"] = None
    _refresh_run_button(state)
    if on_continue is not None:
        on_continue()


def _update_pending_message(state: dict[str, Any], text: str) -> None:
    """Replace the pending request's bubble (and history message) with ``text``."""
    index = state.get("_pending_index")
    if index is None:
        return
    previous = state["history"][index]
    if previous.id is None:
        updated = previous.model_copy(update={"text": text})
    else:
        try:
            updated = update_prompt_message_text(page_instance_url(), previous.id, text)
        except Exception as exc:  # noqa: BLE001 — do not mutate state when persistence fails
            ui.notify(f"Failed to save prompt feedback: {exc}", type="negative")
            return
    state["history"][index] = updated
    previous_handle = state.get("_pending_bubble")
    _delete_bubble(state, previous_handle)
    handle = _add_prompt_bubble(state, updated.text, updated.stamp, status=updated.status)
    handle["message"] = updated
    if previous_handle is not None:
        handle["understanding"] = previous_handle.get("understanding")
    state["_pending_bubble"] = handle
    # Keep the Run button's pending set pointing at the NEW bubble, so a
    # successful Run flips the one that is actually on screen.
    unrun = state["_unrun_bubbles"]
    for position, item in enumerate(unrun):
        if item is previous_handle:
            unrun[position] = handle
            break
    else:
        unrun.append(handle)
    _scroll_to_bottom(state)


def _mark_prompts_run(state: dict[str, Any]) -> None:
    """Mark every prompt written in this session as folded into the Run.

    Called only after the regeneration SUCCEEDED: the requests are now part of
    the script's prompt, so their bubbles say "Applied" instead of "Not applied yet".
    A failed Run leaves them pending (the operator can try again).
    """
    try:
        mark_prompt_thread_applied(page_instance_url(), state["thread_id"])
    except Exception as exc:  # noqa: BLE001 — the regeneration itself already persisted the version
        ui.notify(f"Failed to mark the prompt as applied: {exc}", type="negative")
    state["history"] = mark_prompts_applied(state["history"])
    for handle in state.get("_unrun_bubbles", []):
        _set_bubble_status(state, handle, ChatPromptStatus.APPLIED)
    state["_unrun_bubbles"] = []
    # No clarification answer may land on an already-applied prompt afterwards.
    state["_pending_index"] = None
    state["_pending_request"] = None
    state["_pending_bubble"] = None


def _set_busy(state: dict[str, Any], busy: bool, message: str = "") -> None:
    """Flip the busy state, refresh the actions, and show/hide the progress row."""
    state["busy"] = busy
    _set_send_enabled(state, not busy)
    _set_removals_enabled(state, not busy)
    _set_run_progress(state, message if busy else "", visible=busy)
    _refresh_run_button(state)


def _set_run_progress(state: dict[str, Any], message: str, *, visible: bool) -> None:
    """Show the in-modal spinner + the backend's current stage."""
    spinner = state.get("_run_spinner")
    label = state.get("_run_status")
    with state.get("_client"):
        if spinner is not None and not spinner.is_deleted:
            spinner.set_visibility(visible)
        if label is not None and not label.is_deleted:
            label.set_text(message)


def _set_send_enabled(state: dict[str, Any], enabled: bool) -> None:
    """Enable or disable the one input action."""
    button = state.get("_send_button")
    if button is not None and not button.is_deleted:
        with state.get("_client"):
            button.enable() if enabled else button.disable()


def _refresh_run_button(state: dict[str, Any]) -> None:
    """Show the Apply button only when the chat has changes and nothing is running."""
    button = state.get("_run_button")
    if button is None or button.is_deleted:
        return
    with state.get("_client"):
        button.set_visibility(state["dirty"] and not state["busy"])
        if state["busy"]:
            button.disable()
        else:
            button.enable()


def _scroll_to_bottom(state: dict[str, Any]) -> None:
    """Scroll the chat to the newest message."""
    scroll = state.get("_scroll")
    if scroll is not None and not scroll.is_deleted:
        with state.get("_client"):
            scroll.scroll_to(percent=100, axis="vertical", duration=0.2)


def _run_clicked(
    state: dict[str, Any],
    on_table_changed: Callable[[], None] | None,
    on_run_started: Callable[[], None] | None = None,
) -> None:
    """The Apply button: clarify the folded prompt, then regenerate and reconcile.

    Adding a prompt or a fix to the conversation never raises questions by
    itself. Pressing Apply is the moment the clarification runs; its questions
    open here, and answering or skipping them continues into the table rebuild.
    """
    if state["busy"] or not state["dirty"] or not state.get("prompt_rebuild_allowed", True):
        return
    budget = build_budget(_regeneration_estimate(state["run_id"]))
    prompt = build_final_prompt_from_chat(state["history"])
    _set_busy(state, True, "Reading your request…")

    def on_ready() -> None:
        _start_run(state, on_table_changed, budget, on_run_started)

    background_tasks.create(
        _do_clarify(state, prompt, on_ready),
        name=f"clarify prompt {state['run_id']}",
    )


def _start_run(
    state: dict[str, Any],
    on_table_changed: Callable[[], None] | None,
    budget: LlmBudget,
    on_run_started: Callable[[], None] | None = None,
) -> None:
    """Regenerate in the background (no spend confirmation), with visible progress.

    The run is CLAIMED before the background task starts, with the same
    per-run claim every other local operation takes. That is what makes the
    tasks table show ``regenerating`` and refuses a discard/restore/Run on the
    same run while the planning pass rewrites its table; other runs and other
    instances stay untouched.
    """
    instance = page_instance_url()
    run_id = state["run_id"]
    if not state.get("prompt_rebuild_allowed", True):
        _notify_instance(
            instance,
            "Rebuilding the review table from the prompt is disabled for this task.",
            type_="warning",
        )
        return
    if not try_claim_run(instance, run_id, "regenerating"):
        _notify_instance(instance, run_claim_text(run_claim(instance, run_id)), type_="warning", multi_line=True)
        return
    # Push the claim into every tasks table BEFORE the optional navigation, so
    # a client that is already showing the row repaints it, and the page we
    # navigate to reads the claim when it builds.
    _broadcast_run_rows(instance)
    _close_dialog(state)
    _set_busy(state, True, "Regenerating the script from the chat…")
    _scroll_to_bottom(state)
    # A toast covers the case where the operator is scrolled away from the
    # in-modal indicator; it auto-hides, and the final result gets its own toast.
    _notify_instance(
        instance,
        "Regenerating the script and recomputing the table…",
        type_="ongoing",
        timeout=8000,
    )
    background_tasks.create(
        _do_run(state, on_table_changed, budget, instance),
        name=f"chat regeneration {run_id}",
    )
    if on_run_started is not None:
        on_run_started()


async def _do_run(
    state: dict[str, Any],
    on_table_changed: Callable[[], None] | None,
    budget: LlmBudget,
    instance: str,
) -> None:
    """Regenerate the script from the chat and reconcile the live table.

    The dialog may be gone by the time this finishes (the review page navigates
    to the tasks window when the Run starts), so every notification goes to the
    instance's live clients and the page refresh is skipped for a deleted one.
    The claim is ALWAYS released, whatever the outcome.
    """
    run_id = state["run_id"]
    client = state.get("_client")

    def _on_stage(message: str) -> None:
        # Two audiences: the modal's own spinner line, and the tasks table's
        # status caption (read from the run's claim), so the work is visible
        # even after the review page navigated to the tasks window.
        _set_run_progress(state, message, visible=True)
        set_claim_note(instance, run_id, message)

    try:
        credentials = credentials_for_instance(instance)
        if credentials is None:
            _set_busy(state, False)
            _notify_instance(instance, "Not logged in to Uwazi — log in again", type_="negative")
            return
        try:
            result = await regenerate_from_chat(
                instance,
                run_id,
                state["thread_id"],
                credentials.user,
                credentials.password,
                budget,
                on_stage=_on_stage,
            )
        except Exception as exc:  # noqa: BLE001 — the chat reports; the modal stays open
            _set_busy(state, False)
            _notify_instance(instance, f"Regeneration failed: {exc}", type_="negative", multi_line=True)
            return
        state["dirty"] = False
        _mark_prompts_run(state)
        _set_busy(state, False)
        _notify_instance(instance, result.message(), type_="positive", multi_line=True)
        if on_table_changed is not None and client is not None and not client.is_deleted:
            on_table_changed()
    finally:
        release_run(instance, run_id, "regenerating")
        _broadcast_run_rows(instance)


__all__ = ["prompt_chat_dialog"]
