"""Value pickers for the entity window: a relationship's targets and select values.

Both pickers persist the operator's choice through the SAME mechanism a
multiselect uses (``set_selected_values`` → the row's ``selected_values``), so
"the operator unchecks a proposed value and adds a new one" is one write path
for every pickable property type.

* A ``relationship`` and a ``multiselect`` are multi-valued and render through
  the details page's single bubble-list panel (``multivalue_review_panel``):
  matched/suggested/missing/user-added colours, per-bubble deletion, a removed
  list below and a full-catalog searchable add dialog.
* A ``select`` holds exactly ONE value: its picker is single-choice and stores
  a one-element selection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from loguru import logger
from nicegui import background_tasks, context, ui

from uwazi_admin_agent.domain.multivalue_review import (
    dedupe_tokens,
    multivalue_bubble_state,
)
from uwazi_admin_agent.domain.relationship_values import (
    RELATIONSHIP_TYPE,
    embedded_titles,
    relationship_selection,
    relationship_title,
    shared_ids_of,
)
from uwazi_admin_agent.domain.select_values import (
    ALL_VALUES_REJECTED_REASON,
    MULTISELECT_TYPE,
    catalog_labels,
    select_display_labels,
)
from uwazi_admin_agent.domain.suggestion import Suggestion, SuggestionStatus
from uwazi_admin_agent.drivers.web.run_service import (
    relationship_candidates,
    relationship_titles_for,
)
from uwazi_admin_agent.drivers.web.run_service.review import relationship_titles_pending as _titles_pending
from uwazi_admin_agent.drivers.web.session import credentials_for_instance, page_instance_url

# How many candidates the picker lists. The relationship catalog is read once
# per (template, property, language); there is no per-search narrowing.
RELATIONSHIP_CANDIDATE_LIMIT: int = 50
# The add-values dialog fetches the property's whole reachable candidate set
# (Uwazi's search window caps this at 10 000) instead of the 50 shown by the
# compact prefetch. The thesaurus add dialog likewise receives every label.
RELATIONSHIP_ADD_LIMIT: int = 10_000

_BUBBLE_STYLES: dict[str, tuple[str, str, str]] = {
    "matched": ("bg-green-2 text-green-10", "Matched", "green-8"),
    "suggested": ("bg-blue-2 text-blue-10", "Suggested addition", "blue-8"),
    "missing": ("bg-red-2 text-red-10", "Missing from suggestion", "red-8"),
    "user": ("bg-grey-3 text-grey-9", "User added", "grey-8"),
}
_REMOVED_SOURCE_STYLES: dict[str, tuple[str, str, str]] = {
    "current": ("bg-red-2 text-red-10", "current value", "red-8"),
    "suggestion": ("bg-blue-2 text-blue-10", "suggestion", "blue-8"),
    "both": ("bg-green-2 text-green-10", "current + suggestion", "green-8"),
}


def _selection_editable(suggestion: Suggestion) -> bool:
    """Whether ``set_selected_values`` accepts an edit for this row (pure)."""
    return suggestion.status is not SuggestionStatus.APPLIED and suggestion.discard_reason in (
        None,
        ALL_VALUES_REJECTED_REASON,
    )


def _select_tokens(
    value: Any,
    ids_by_label: dict[str, str] | None,
    *,
    catalog_loading: bool = False,
) -> tuple[list[str], dict[str, bool]]:
    """Resolve select/multiselect values to display-label tokens + pending flags (pure)."""
    entries = select_display_labels(value, ids_by_label, catalog_loading=catalog_loading)
    tokens = [label for label, _pending in entries if label]
    pending: dict[str, bool] = {}
    for label, is_pending in entries:
        if label and is_pending:
            pending.setdefault(label, True)
        elif label:
            pending.setdefault(label, False)
    return dedupe_tokens(tokens), pending


def _relationship_tokens(value: Any) -> list[str]:
    """Deduplicated relationship sharedIds from any stored value shape (pure)."""
    return dedupe_tokens(shared_ids_of(value))


def _relationship_known_titles(
    suggestion: Suggestion,
    titles: dict[str, str] | None,
) -> dict[str, str]:
    """Titles embedded in the row values, overridden by fresh catalog titles (pure)."""
    known: dict[str, str] = {}
    for value in (
        suggestion.current_value,
        suggestion.proposed_value,
        suggestion.selected_values,
        suggestion.rejected_values,
    ):
        if value is None:
            continue
        known.update(embedded_titles(value))
    known.update({key: title for key, title in (titles or {}).items() if title})
    return known


def _value_token_display(
    suggestion: Suggestion,
    property_type: str,
    titles: dict[str, str] | None,
) -> Callable[[str], str]:
    """The display label for one bubble token (pure)."""
    if property_type == RELATIONSHIP_TYPE:
        known = _relationship_known_titles(suggestion, titles)
        return lambda token: relationship_title(token, known)
    return lambda token: token


def _bubble_row(
    text: str,
    kind: str,
    *,
    on_remove: Callable[[], None] | None = None,
    pending: bool = False,
    source_text: str | None = None,
) -> None:
    """One coloured value pill with an optional delete icon (UI)."""
    style, _legend_label, icon_color = _BUBBLE_STYLES.get(kind, _BUBBLE_STYLES["user"])
    if kind in _REMOVED_SOURCE_STYLES:
        style, _legend_label, icon_color = _REMOVED_SOURCE_STYLES[kind]
    with ui.row().classes(f"items-center no-wrap gap-1 {style}").style("border-radius:999px; padding:2px 4px 2px 10px"):
        ui.label(text).classes("text-caption").style("white-space: normal; overflow-wrap: anywhere; word-break: break-word")
        if pending:
            ui.label("(loading label").classes("text-caption")
            ui.spinner(size="12px", color="grey-8")
            ui.label(")").classes("text-caption")
        if source_text:
            ui.label(f"· {source_text}").classes("text-caption text-grey-7")
        if on_remove is not None:
            ui.button(icon="close", on_click=on_remove).props(f"flat dense round size=xs color={icon_color}").tooltip(
                "Remove this value"
            )


def _legend() -> None:
    """The colour key for the bubble list (UI)."""
    with ui.row().classes("items-center flex-wrap gap-2 q-mb-xs"):
        ui.label("Legend:").classes("text-caption text-grey-7")
        for _kind, (_style, legend_label, _icon) in _BUBBLE_STYLES.items():
            ui.label(legend_label).classes(f"text-caption rounded-borders px-2 py-0 {_style}").style("border-radius:999px")


def _add_picker(
    dialog: Any,
    options: dict[str, str],
    *,
    on_add: Callable[[list[str]], None],
) -> None:
    """The searchable full-catalog picker used inside the add-values dialog (UI)."""
    if not options:
        ui.label("No more values are available to add.").classes("text-caption text-grey-7")
        with ui.row().classes("uw-dialog-footer no-wrap"):
            ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
        return
    picker = searchable_select(
        options,
        value=[],
        label="Values to add",
        multiple=True,
        on_change=lambda _e: None,
        clearable=True,
    )
    with ui.row().classes("uw-dialog-footer no-wrap"):

        async def _add() -> None:
            chosen = picker.value if isinstance(picker.value, list) else []
            picked = [str(value) for value in chosen if value]
            dialog.close()
            if picked:
                on_add(picked)

        ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
        ui.button("Add", icon="add", on_click=_add).props("unelevated no-caps color=primary")


def _multiselect_add_options(
    selection: list[str],
    current: list[str],
    proposed: list[str],
    known: list[str],
    ids_by_label: dict[str, str] | None,
) -> dict[str, str]:
    """Every catalog label plus known row values not currently active (pure)."""
    labels = dedupe_tokens([*catalog_labels(ids_by_label or {}), *current, *proposed, *known])
    active = set(selection)
    return {label: label for label in labels if label and label not in active}


async def _load_relationship_add_options(
    client: Any,
    dialog: Any,
    loading: Any,
    content: Any,
    state: dict[str, Any],
    suggestion: Suggestion,
    titles: dict[str, str] | None,
    selection: list[str],
    known_tokens: list[str],
    on_add: Callable[[list[str]], None],
) -> None:
    """Fetch the property's full reachable relationship catalog off the event loop (UI)."""
    options: dict[str, str] = {}
    try:
        url = page_instance_url()
        credentials = credentials_for_instance(url)
        if credentials is not None and suggestion.template_name and suggestion.property_name:
            catalog = await asyncio.to_thread(
                relationship_candidates,
                url,
                suggestion.template_name,
                suggestion.property_name,
                credentials.user,
                credentials.password,
                language=suggestion.language,
                limit=RELATIONSHIP_ADD_LIMIT,
            )
            known = _relationship_known_titles(suggestion, titles)
            for shared_id, title in catalog:
                if shared_id and shared_id not in selection:
                    options[shared_id] = title or shared_id
            for token in known_tokens:
                if token and token not in selection and token not in options:
                    options[token] = relationship_title(token, known)
            for token in selection:
                options.pop(token, None)
    except Exception as exc:  # noqa: BLE001 — a catalog read never blocks the dialog
        logger.warning("could not load relationship values for the add dialog: {}", exc)
    if getattr(client, "is_deleted", False) or getattr(dialog, "is_deleted", False):
        return
    try:
        with client:
            if loading.is_deleted:
                return
            loading.delete()
            if not content.is_deleted:
                with content:
                    _add_picker(dialog, options, on_add=on_add)
    except RuntimeError:
        return


def _open_add_dialog(
    state: dict[str, Any],
    suggestion: Suggestion,
    property_type: str,
    titles: dict[str, str] | None,
    selection: list[str],
    current: list[str],
    proposed: list[str],
    known_tokens: list[str],
    ids_by_label: dict[str, str] | None,
    on_add: Callable[[list[str]], None],
) -> None:
    """Open the add-values dialog; multiselect lists every thesaurus label (UI)."""
    from uwazi_admin_agent.drivers.web.task_dialogs import modal_header

    client = state.get("_client") or context.client
    with client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, "Add values")
            if property_type == MULTISELECT_TYPE:
                options = _multiselect_add_options(selection, current, proposed, known_tokens, ids_by_label)
                _add_picker(dialog, options, on_add=on_add)
            else:
                loading = ui.row().classes("items-center gap-2 q-my-sm")
                with loading:
                    ui.spinner(size="18px")
                    ui.label("Loading all available values…").classes("text-caption text-grey-7")
                content = ui.column().classes("w-full gap-2")
                background_tasks.create(
                    _load_relationship_add_options(
                        client,
                        dialog,
                        loading,
                        content,
                        state,
                        suggestion,
                        titles,
                        selection,
                        known_tokens,
                        on_add,
                    ),
                    name=f"relationship add options {suggestion.id}",
                )
            dialog.open()


def multivalue_review_panel(
    state: dict[str, Any],
    suggestion: Suggestion,
    property_type: str,
    titles: dict[str, str] | None,
    runnable: bool,
    ids_by_label: dict[str, str] | None = None,
    *,
    catalog_loading: bool = False,
) -> None:
    """The details page's single bubble-list editor for multiselect/relationship rows (UI).

    No type/select input is rendered: the active value set is one coloured
    bubble list (legend above), deletions move original values to a removed
    list below, and the Add button opens a full, searchable virtualized picker.
    Every mutation persists through ``set_selected_values`` so reopening the
    page after an app restart shows the operator's exact active/removed state.
    """
    editable = _selection_editable(suggestion)
    if property_type == RELATIONSHIP_TYPE:
        current = _relationship_tokens(suggestion.current_value)
        proposed = _relationship_tokens(suggestion.proposed_value)
        rejected = _relationship_tokens(suggestion.rejected_values)
        stored = _relationship_tokens(suggestion.selected_values) if suggestion.selected_values is not None else None
        pending: dict[str, bool] = {}
        display = _value_token_display(suggestion, property_type, titles)
    else:
        current, current_pending = _select_tokens(suggestion.current_value, ids_by_label, catalog_loading=catalog_loading)
        proposed, proposed_pending = _select_tokens(suggestion.proposed_value, ids_by_label, catalog_loading=catalog_loading)
        rejected, _rejected_pending = _select_tokens(
            suggestion.rejected_values, ids_by_label, catalog_loading=catalog_loading
        )
        if suggestion.selected_values is not None:
            stored, _stored_pending = _select_tokens(
                suggestion.selected_values, ids_by_label, catalog_loading=catalog_loading
            )
        else:
            stored = None
        pending = {**current_pending, **proposed_pending}
        display = _value_token_display(suggestion, property_type, titles)

    model = multivalue_bubble_state(current, proposed, rejected, stored)
    selection = list(model["selected"])  # type: ignore[arg-type]
    main_entries = list(model["main"])  # type: ignore[arg-type]
    removed_entries = list(model["removed"])  # type: ignore[arg-type]

    # Keep the displayed default (union of current + proposal) consistent with
    # the persisted final selection the Run will apply. This only fires when a
    # current value is missing from the suggestion (or legacy rejections left
    # a difference), and only once: the refresh then has selected_values set.
    if editable and suggestion.id is not None and suggestion.selected_values is None:
        if property_type == RELATIONSHIP_TYPE:
            previous = relationship_selection(suggestion.proposed_value, suggestion.rejected_values, None)
        else:
            dropped = set(rejected)
            previous = [token for token in proposed if token not in dropped]
        if selection != previous:
            _persist(state, suggestion, selection)

    def _remove(token: str) -> None:
        if not editable:
            return
        _persist(state, suggestion, [item for item in selection if item != token])

    def _add(tokens: list[str]) -> None:
        if not editable:
            return
        _persist(state, suggestion, dedupe_tokens([*selection, *tokens]))

    _legend()
    if main_entries:
        with ui.row().classes("items-center flex-wrap gap-1 q-mb-sm"):
            for entry in main_entries:
                token = entry["token"]
                _bubble_row(
                    display(token),
                    entry["kind"],
                    on_remove=(lambda t=token: _remove(t)) if editable else None,
                    pending=bool(pending.get(token)),
                )
    else:
        ui.label("No values in the current selection.").classes("text-caption text-grey-7")
    if editable:

        def _open_add() -> None:
            _open_add_dialog(
                state,
                suggestion,
                property_type,
                titles,
                selection,
                current,
                proposed,
                dedupe_tokens([*current, *proposed, *selection]),
                ids_by_label,
                _add,
            )

        ui.button("Add value", icon="add", on_click=_open_add).props("flat no-caps dense color=primary").classes("q-mt-xs")
    if removed_entries:
        ui.label("Removed values").classes("text-caption text-grey-7 q-mt-sm")
        with ui.row().classes("items-center flex-wrap gap-1"):
            for entry in removed_entries:
                token = entry["token"]
                source = entry["source"]
                source_style = _REMOVED_SOURCE_STYLES.get(source, _REMOVED_SOURCE_STYLES["current"])
                label = source_style[1]
                _bubble_row(
                    display(token),
                    source,
                    pending=bool(pending.get(token)),
                    source_text=label,
                )


def _editable(suggestion: Suggestion, runnable: bool) -> bool:
    """Whether the value mechanism may still change this row.

    A row discarded BY the value mechanism stays editable (picking a value back
    is the review loop); every other non-runnable state is read-only.
    """
    return runnable or suggestion.discard_reason == ALL_VALUES_REJECTED_REASON


def _persist(state: dict[str, Any], suggestion: Suggestion, selected: list[str] | None) -> None:
    """Persist one row's explicit value selection, then refresh page + window."""
    from .entity_window import _set_selection_by_id

    if suggestion.id is None:
        return
    background_tasks.create(
        _set_selection_by_id(state, suggestion.id, selected, context.client),
        name=f"select values {suggestion.id}",
    )


def searchable_select(
    options: dict[str, str],
    *,
    value: Any,
    label: str,
    multiple: bool,
    on_change: Callable[[Any], None],
    clearable: bool = False,
    use_chips: bool = False,
) -> Any:
    """A searchable, virtualized value picker that scales to thousands of options (UI).

    NiceGUI's select forwards ``use-input`` to Quasar's QSelect, whose client-side
    filter searches the complete option set as the operator types. ``virtual-scroll``
    keeps only the visible slice rendered, so a thesaurus with thousands of values
    stays responsive and every label remains reachable through search.
    """
    picker = ui.select(
        options,
        value=value,
        label=label,
        multiple=multiple,
        clearable=clearable,
        with_input=True,
        on_change=on_change,
    )
    picker.props("dense outlined virtual-scroll")
    if multiple or use_chips:
        picker.props("use-chips")
    picker.classes("w-full")
    return picker


def single_select_picker(
    state: dict[str, Any],
    suggestion: Suggestion,
    available: list[str],
    selected: list[str],
    runnable: bool,
) -> None:
    """The select row's picker: ONE thesaurus value (UI).

    A ``select`` holds a single value, so the picker is single-choice and
    persists a one-element selection (``[]`` when cleared). The options are the
    proposal first, then the property's whole thesaurus, so the operator can
    replace the proposed value with any other.
    """
    from uwazi_admin_agent.domain.select_values import select_display_labels

    from .entity_window import _select_catalog_map

    ids_by_label = _select_catalog_map(suggestion)
    selected_labels = [label for label, _pending in select_display_labels(selected, ids_by_label)]
    proposed_labels = [label for label, _pending in select_display_labels(suggestion.proposed_value, ids_by_label)]
    options: list[str] = []
    for label in [*selected_labels, *proposed_labels, *available]:
        if label and label not in options:
            options.append(label)
    chosen = options[0] if selected else None
    picker = searchable_select(
        {label: label for label in options},
        value=chosen,
        clearable=True,
        label="Value",
        multiple=False,
        on_change=lambda e, s=suggestion: _persist(
            state,
            s,
            [e.value] if isinstance(e.value, str) and e.value else [],
        ),
    )
    if not _editable(suggestion, runnable):
        picker.disable()
    if not available:
        ui.label("Could not read this property's thesaurus — only the recommended value is listed.").classes(
            "text-caption text-grey-7"
        )


def select_catalog(suggestion: Suggestion) -> list[str]:
    """The property's thesaurus labels (``[]`` when unreachable)."""
    from uwazi_admin_agent.domain.select_values import catalog_labels

    from .entity_window import _select_catalog_map

    return catalog_labels(_select_catalog_map(suggestion))


def _relationship_title_ids(suggestions: list[Suggestion]) -> list[str]:
    """The distinct related-entity ids these rows name (pure)."""
    from uwazi_admin_agent.domain.relationship_values import shared_ids_of

    ids: list[str] = []
    for suggestion in suggestions:
        for value in (suggestion.proposed_value, suggestion.current_value, suggestion.selected_values):
            for shared_id in shared_ids_of(value):
                if shared_id not in ids:
                    ids.append(shared_id)
    return ids


def relationship_titles(suggestions: list[Suggestion], *, fetch: bool = True) -> dict[str, str]:
    """``{sharedId: title}`` for every target named by these rows (best effort).

    ``fetch=False`` is the synchronous render path: it reads only the warm cache
    and never performs HTTP on the event loop.
    """
    ids = _relationship_title_ids(suggestions)
    if not ids:
        return {}
    url = page_instance_url()
    credentials = credentials_for_instance(url)
    if credentials is None:
        return {}
    return relationship_titles_for(
        url,
        ids,
        credentials.user,
        credentials.password,
        next((s.language for s in suggestions if s.language), None),
        fetch=fetch,
    )


def relationship_titles_unwarmed(suggestions: list[Suggestion]) -> bool:
    """Whether any relationship id these rows name has not been looked up yet."""
    ids = _relationship_title_ids(suggestions)
    if not ids:
        return False
    url = page_instance_url()
    if not url:
        return False
    return _titles_pending(
        url,
        ids,
        next((s.language for s in suggestions if s.language), None),
    )


__all__ = [
    "RELATIONSHIP_ADD_LIMIT",
    "RELATIONSHIP_CANDIDATE_LIMIT",
    "multivalue_review_panel",
    "relationship_titles",
    "relationship_titles_unwarmed",
    "searchable_select",
    "select_catalog",
    "single_select_picker",
]
