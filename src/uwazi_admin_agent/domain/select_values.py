"""Per-value accept/reject decisions for select/multiselect proposals (pure).

A multiselect change is recorded as ONE suboperation whose ``proposed_value`` is
the list of thesaurus label strings the script would write. This module holds
the pure rules every other layer (store, apply path, review UI) uses to derive
what the operator accepted, so "accepted" is never re-derived locally.
"""

from __future__ import annotations

from typing import Any

# The discard reason a fully rejected multiselect row carries: it is NOT a real
# operator refusal, it only means "nothing left to keep", so undo/re-record
# paths may reset the row to PENDING (see store + select_values rules).
ALL_VALUES_REJECTED_REASON: str = "all predicted values rejected"

MULTISELECT_TYPE: str = "multiselect"
SELECT_TYPES: frozenset[str] = frozenset({"select", "multiselect"})


def labels_of(value: Any) -> list[str]:
    """The value labels a proposal/current multiselect value carries, in order.

    Accepts ``["A", "B"]``, ``[{"value": "uuid", "label": "A"}]``, a bare str,
    ``None``. A dict entry uses its ``"label"`` when present, else its
    ``"value"``; non-str items are ``str()``'d.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    labels: list[str] = []
    for item in value:
        if isinstance(item, dict):
            label = item.get("label", item.get("value"))
        else:
            label = item
        if label is None:
            label = ""
        labels.append(str(label))
    return labels


def labels_by_id(ids_by_label: dict[str, str]) -> dict[str, str]:
    """``{value id: display label}`` for one thesaurus catalog (pure).

    Mirrors :func:`catalog_labels`: a grouped value exposed under both its child
    and qualified spellings keeps the qualified spelling, while the first
    spelling wins otherwise.
    """
    label_by_id: dict[str, str] = {}
    for label, value_id in ids_by_label.items():
        if value_id not in label_by_id or (": " in label and ": " not in label_by_id[value_id]):
            label_by_id[value_id] = label
    return label_by_id


def _value_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, (str, int, float)):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return []


def select_display_labels(
    value: Any,
    ids_by_label: dict[str, str] | None = None,
    *,
    catalog_loading: bool = False,
) -> list[tuple[str, bool]]:
    """``(display text, waiting for label)`` for select/multiselect values (pure).

    A stored value that already carries its thesaurus ``label`` displays it. A
    value carrying only a thesaurus id is mapped through ``ids_by_label``; until
    that catalog has loaded the raw id is shown and marked pending so the UI can
    show a spinner. Once the catalog is loaded an unknown id stays visible as
    the raw id without a permanent spinner.
    """
    by_id = labels_by_id(ids_by_label or {})
    entries: list[tuple[str, bool]] = []
    for item in _value_items(value):
        raw_id: str | None = None
        explicit: str | None = None
        if isinstance(item, dict):
            raw_value = item.get("value")
            if raw_value is not None:
                raw_id = str(raw_value)
            raw_label = item.get("label")
            if raw_label is not None and str(raw_label).strip():
                explicit = str(raw_label)
            if explicit is not None and raw_id is not None and explicit == raw_id:
                explicit = None
        else:
            text = str(item)
            if text:
                explicit = text
        if explicit is not None:
            if explicit in by_id:
                entries.append((by_id[explicit], False))
            else:
                entries.append((explicit, False))
            continue
        if raw_id:
            resolved = by_id.get(raw_id)
            if resolved is not None:
                entries.append((resolved, False))
            else:
                entries.append((raw_id, bool(catalog_loading)))
    return entries


def accepted_values(proposal: Any, rejected: list[str]) -> list[str]:
    """``labels_of(proposal)`` minus ``rejected``; order preserved, duplicates
    collapsed (first occurrence wins) because Uwazi de-duplicates a multiselect
    by value id."""
    dropped = set(rejected)
    seen: set[str] = set()
    accepted: list[str] = []
    for label in labels_of(proposal):
        if label in dropped or label in seen:
            continue
        seen.add(label)
        accepted.append(label)
    return accepted


def all_values_rejected(proposal: Any, rejected: list[str]) -> bool:
    """True when the proposal has at least one value and none of them is
    accepted."""
    labels = labels_of(proposal)
    if not labels:
        return False
    return not accepted_values(labels, rejected)


def _dedupe(labels: list[str]) -> list[str]:
    """``labels`` with duplicates collapsed, first occurrence wins."""
    seen: set[str] = set()
    unique: list[str] = []
    for label in labels:
        if label in seen:
            continue
        seen.add(label)
        unique.append(label)
    return unique


def effective_selection(proposal: Any, rejected: list[str], selected: list[str] | None) -> list[str]:
    """The labels a multiselect row currently writes: the operator's explicit
    ``selected`` when it was set (an EMPTY list means "nothing"), otherwise the
    proposal minus ``rejected``."""
    if selected is not None:
        return _dedupe(labels_of(selected))
    return accepted_values(proposal, rejected)


def value_options(
    proposal: Any,
    rejected: list[str],
    selected: list[str] | None,
    available: list[str],
) -> list[dict[str, Any]]:
    """The ordered options of the multiselect picker, each
    ``{"label": <str>, "recommended": <bool>}``: the proposal's distinct labels
    first (recommended), then every ``available`` catalog label the proposal
    does not carry, then any selected label in neither set (so an out-of-catalog
    selection stays visible and removable). Labels are unique, first occurrence
    wins — the picker keys its options by the display string."""
    recommended = _dedupe(labels_of(proposal))
    proposed = set(recommended)
    options: list[dict[str, Any]] = [{"label": label, "recommended": True} for label in recommended]
    seen = set(recommended)
    for label in available:
        if label in seen:
            continue
        seen.add(label)
        options.append({"label": label, "recommended": False})
    for label in effective_selection(proposal, rejected, selected):
        if label in seen:
            continue
        seen.add(label)
        options.append({"label": label, "recommended": label in proposed})
    return options


def catalog_labels(ids_by_label: dict[str, str]) -> list[str]:
    """The picker option list for a thesaurus: ONE label per value id, in the
    map's own order. A grouped thesaurus maps both ``"Child"`` and
    ``"Group: Child"`` to one id; the qualified (``": "``) form is the label
    emitted, at the position of the id's first appearance.

    The map may carry SEVERAL locales (the lookup merges them so a translated
    stored value resolves): the FIRST qualified spelling wins, so the adapter's
    primary language labels the picker instead of the last language merged."""
    order: list[str] = []
    label_by_id: dict[str, str] = {}
    for label, value_id in ids_by_label.items():
        if value_id not in label_by_id:
            order.append(value_id)
            label_by_id[value_id] = label
        elif ": " in label and ": " not in label_by_id[value_id]:
            label_by_id[value_id] = label
    return [label_by_id[value_id] for value_id in order]


def value_decisions(proposal: Any, rejected: list[str]) -> list[dict[str, Any]]:
    """``[{"label": <str>, "accepted": <bool>}]`` for the UI, one entry per
    distinct label."""
    dropped = set(rejected)
    seen: set[str] = set()
    decisions: list[dict[str, Any]] = []
    for label in labels_of(proposal):
        if label in seen:
            continue
        seen.add(label)
        decisions.append({"label": label, "accepted": label not in dropped})
    return decisions


def unpredicted_values(current: Any, proposal: Any) -> list[str]:
    """Labels present in ``current`` (live Uwazi) but absent from the proposal —
    the values the whole-list replace will drop. Order follows ``current``,
    de-duplicated."""
    proposed = set(labels_of(proposal))
    seen: set[str] = set()
    dropped: list[str] = []
    for label in labels_of(current):
        if label in proposed or label in seen:
            continue
        seen.add(label)
        dropped.append(label)
    return dropped


def select_value_envelope(
    labels: list[str],
    ids_by_label: dict[str, str],
    property_name: str,
) -> list[dict[str, str]]:
    """Uwazi's metadata shape for the accepted labels: ``[{"value": <uuid>}]``,
    ``[]`` when empty. A label found in ``ids_by_label`` maps to its uuid; a
    label that IS one of ``ids_by_label.values()`` (a proposal that already
    carries uuids) maps to itself; any other label raises
    ``UnknownThesaurusValue(property_name, label)``. Output is de-duplicated by
    uuid."""
    if not labels:
        return []
    ids_by_uuid = {v: v for v in ids_by_label.values()}
    selected_ids: list[str] = []
    seen: set[str] = set()
    for label in labels:
        thesaurus_id = ids_by_label.get(label)
        if thesaurus_id is None:
            thesaurus_id = ids_by_uuid.get(label)
        if thesaurus_id is None:
            raise UnknownThesaurusValue(property_name, label)
        if thesaurus_id in seen:
            continue
        seen.add(thesaurus_id)
        selected_ids.append(thesaurus_id)
    return [{"value": thesaurus_id} for thesaurus_id in selected_ids]


def select_value_entries(value: Any) -> list[tuple[str, str | None, str | None]]:
    """``(label, uuid, group)`` triples for a select/multiselect proposal value.

    The apply path needs more than the rendered labels: a proposal that came
    back in Uwazi's stored shape carries the thesaurus UUID (authoritative) and,
    for a GROUPED value, the group's label in ``parent``. Keeping both lets the
    resolver use the UUID when it is known and qualify the label with its group
    when two groups share a child name. Accepted shapes are the ones
    :func:`labels_of` accepts (``["A"]``, ``[{"value": "uuid", "label": "A"}]``,
    a bare string) plus the grouped entry
    ``{"label": "Child", "parent": {"label": "Group"}}``.
    """
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = []
    entries: list[tuple[str, str | None, str | None]] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for item in items:
        uuid: str | None = None
        group: str | None = None
        if isinstance(item, dict):
            raw_uuid = item.get("value")
            uuid = str(raw_uuid).strip() if isinstance(raw_uuid, str) and raw_uuid.strip() else None
            raw_label = item.get("label", raw_uuid)
            parent = item.get("parent")
            if isinstance(parent, dict):
                group = str(parent.get("label") or "").strip() or None
        else:
            raw_label = item
        label = str(raw_label).strip() if raw_label is not None else ""
        if not label and uuid:
            label = uuid
        if not label:
            continue
        key = (label, uuid, group)
        if key in seen:
            continue
        seen.add(key)
        entries.append((label, uuid, group))
    return entries


def resolve_select_entries(
    entries: list[tuple[str, str | None, str | None]],
    ids_by_label: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Resolve ``(label, uuid, group)`` entries to thesaurus ids (pure).

    Returns ``(ids, unknown_labels)``. A UUID the instance knows wins (the
    stored shape's authoritative identifier); otherwise the candidates are
    tried most-specific first: the group-qualified ``"Group: Child"`` key, the
    bare label, the ``"Group::Child"`` spelling Uwazi's dataframe format uses,
    and the unqualified child part of a ``"Group: Child"`` string. Ids are
    de-duplicated in input order. Unknown labels are RETURNED, not raised: the
    apply pass refuses only the rows that carry them instead of aborting every
    other row of the run.
    """
    known_ids = set(ids_by_label.values())
    resolved: list[str] = []
    unknown: list[str] = []
    seen: set[str] = set()
    for label, uuid, group in entries:
        candidates: list[str] = []
        if uuid:
            candidates.append(uuid)
        if group and label:
            candidates.append(f"{group}: {label}")
        if label:
            candidates.append(label)
            if "::" in label:
                candidates.append(label.replace("::", ": "))
            if ": " in label:
                candidates.append(label.partition(": ")[2])
        value_id: str | None = None
        for candidate in candidates:
            if candidate in ids_by_label:
                value_id = ids_by_label[candidate]
                break
        if value_id is None:
            value_id = next((candidate for candidate in candidates if candidate in known_ids), None)
        if value_id is None:
            if label not in unknown:
                unknown.append(label)
            continue
        if value_id in seen:
            continue
        seen.add(value_id)
        resolved.append(value_id)
    return resolved, unknown


class UnknownThesaurusValue(ValueError):
    def __init__(self, property_name: str, label: str) -> None:
        super().__init__(f"thesaurus value {label!r} of property {property_name!r} does not exist on the instance")


__all__ = [
    "ALL_VALUES_REJECTED_REASON",
    "MULTISELECT_TYPE",
    "SELECT_TYPES",
    "UnknownThesaurusValue",
    "accepted_values",
    "all_values_rejected",
    "catalog_labels",
    "effective_selection",
    "labels_by_id",
    "labels_of",
    "resolve_select_entries",
    "select_display_labels",
    "select_value_entries",
    "select_value_envelope",
    "unpredicted_values",
    "value_decisions",
    "value_options",
]
