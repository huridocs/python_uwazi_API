"""Prediction suggestions + the review filters that select them (pure models).

A **prediction pass** is a dry run whose recorded would-be writes are persisted
as :class:`Suggestion` rows. The review UI then lets the operator accept, edit,
or discard each suggestion before an *apply* run pushes the proposed property
values to Uwazi. Everything here is a value object (frozen where it is an
immutable record) plus the filter object the store compiles into SQL — the
10k-entity scale guarantee depends on selection living in the filter, never in
Python-side iteration.

Op coverage matches the dry-run recorder exactly (``_dry_run_write_helpers``):
``update`` / ``create`` records explode into one suggestion per metadata key
(plus ``_title`` when the record carries a title), while whole-entity ops
(``delete`` / ``publish`` / ``unpublish`` / ``set_publish_status`` /
``create_relationships``) produce one row each. ``info`` is a display-only
pseud-op: one parent row carrying arbitrary text plus, optionally, one child
row per detail line.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmUsage

# The ops a recorded would-be write can carry. Mirrors the dry-run recorder's
# labels verbatim (no translation layer between the recorder and the review UI),
# plus the two MERGE ops the conversion derives when a script's update/create
# record is paired with the source deletes of a file move.
SuggestionOp = Literal[
    "update",
    "create",
    "delete",
    "publish",
    "unpublish",
    "set_publish_status",
    "create_relationships",
    "move_files",
    "update_and_delete",
    "create_and_delete",
    "info",
    "matched",
    "skipped",
]

# The pseud-op the script uses to surface arbitrary text (a query's answer, a
# result summary) as a two-level row in the review table. It writes NOTHING to
# Uwazi: its rows are display-only and are never selectable, applied, or
# reverted.
INFO_OP: SuggestionOp = "info"

# Display-only outcomes of a prediction pass. ``matched`` records an extracted
# value that equals the value already stored in Uwazi; ``skipped`` records one
# entity the script could not process, with the reason and any extracted
# evidence. Neither proposes a write: both are excluded from selection and the
# apply path, so they can never be mistaken for pending work.
MATCHED_OP: SuggestionOp = "matched"
SKIPPED_OP: SuggestionOp = "skipped"
DISPLAY_ONLY_OPS: frozenset[str] = frozenset({INFO_OP, MATCHED_OP, SKIPPED_OP})

# Human-readable skip reasons. The ids are stable contract values the generated
# script passes to ``record_skipped``; the labels are what the review table
# shows. Keeping the mapping here makes every surface use the same wording.
SKIP_REASON_LABELS: dict[str, str] = {
    "no_document": "No primary document is attached to this entity.",
    "no_segmentation": "The primary document has no usable text segmentation.",
    "no_page_1": "The source has no readable first page.",
    # The generic "the source was read, no value matched" reason. The old id is
    # kept because scripts authored before it existed still emit it, but its
    # label must not claim the task extracts a document code: a task may read a
    # markdown property or any other value instead.
    "no_match": "No matching value was found in the source.",
    "no_code_in_page_1": "No matching value was found in the source.",
    "extraction_error": "An error occurred while extracting a value from the source.",
    "budget_exceeded": "Not processed: the task stopped after reaching its AI budget limit.",
    "memory_limit_exceeded": "Not processed: the task stopped after reaching its memory limit.",
    "pass_error": "Not processed: the task stopped because of an error.",
}


def skip_reason_label(reason: str | None) -> str:
    """The end-user sentence for one stable skip reason id (pure).

    Unknown reasons (a future script) still read as a sentence instead of
    leaking the raw contract id: the id is appended in parentheses so support
    can identify it without the operator having to decode snake_case.
    """
    if not reason:
        return "This entity was excluded; no reason was provided."
    return SKIP_REASON_LABELS.get(reason, f"This entity was excluded ({reason.replace('_', ' ')}).")


# Ops whose table rows carry a proposed property value (and so get current-value
# hydration, inline editing, and the update/create apply payloads).
UPDATE_OPS: frozenset[str] = frozenset({"update", "update_and_delete"})
CREATE_OPS: frozenset[str] = frozenset({"create", "create_and_delete"})
PROPERTY_OPS: frozenset[str] = UPDATE_OPS | CREATE_OPS
# A merge is ONE review row that writes a target (new or existing) and removes
# every source in the same Run; the sources are never separate table rows.
MERGE_OPS: frozenset[str] = frozenset({"update_and_delete", "create_and_delete"})
# Ops whose undo RE-CREATES an entity with a fresh sharedId: a delete's undo
# re-creates the deleted entity, and a merge's undo re-creates the sources it
# absorbed. The recorded rows keep the OLD sharedId, so their work cannot be
# executed a second time without first re-pointing the row at the new entity.
REVERT_RECREATES_OPS: frozenset[str] = frozenset({"delete", *MERGE_OPS})
# The merge whose row the per-row Revert can undo: its target is an entity that
# already exists in Uwazi (so its sharedId is real and its backup restorable) and
# its undo restores that target while re-creating the sources it deleted.
# ``create_and_delete`` is NOT undoable this way: the row's sharedId is the
# ``dry-created-N`` placeholder (Uwazi has no such entity), and undoing a create
# is a deletion — the run-level ordered revert's job.
REVERTABLE_MERGE_OPS: frozenset[str] = frozenset({"update_and_delete"})


def is_revertable_merge(row: Suggestion) -> bool:
    """Whether ``row`` is a merge the per-row Revert can undo (pure).

    True for an ``update_and_delete`` row (see :data:`REVERTABLE_MERGE_OPS`);
    every other row — including a ``create_and_delete`` merge — is undone from
    the run-level Revert.
    """
    return row.op in REVERTABLE_MERGE_OPS


# A standalone file copy: the recorded ``move_files_to_entity`` that is NOT part
# of a merge (the target is not written and the sources are not deleted). It is
# its own runnable operation — the only way to review "append this entity's files
# to that one" — and it copies bytes, so the source keeps its files.
MOVE_OP: str = "move_files"
FILE_OPS: frozenset[str] = frozenset({MOVE_OP})

# Ops that change the entity's publish state / permission grants. Those live in
# their own collection — `POST /api/entities` never writes them — so a backup
# only needs the extra publish-state read when the run contains one of these.
PUBLISH_OPS: frozenset[str] = frozenset({"publish", "unpublish", "set_publish_status"})

# Synthetic property name used for a whole-entity title change on an
# update/create record (metadata keys use their own name).
TITLE_PROPERTY: str = "_title"


class SuggestionStatus(str, Enum):
    """Review lifecycle of one suggestion.

    A row the refreshed script no longer produces is DELETED (the store drops
    it), never parked in a "no longer matches" state: a retired row still counts
    in the header cards and the Op/Status filters, so it reads as work that is
    not there. An APPLIED write is the one exception — it really happened, so it
    stays as the run's history.
    """

    PENDING = "pending"
    DISCARDED = "discarded"
    APPLIED = "applied"
    REVERTED = "reverted"


class PredictionAttemptStatus(str, Enum):
    """Lifecycle of one prediction pass over a script."""

    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"


class Suggestion(BaseModel):
    """One proposed change to one entity property, as the review UI presents it.

    ``shared_id`` / ``op`` / ``property_name`` identify the row (the store's
    idempotency key adds ``run_id``). ``proposed_value`` is what
    the script would write; ``current_value`` is Uwazi's value at prediction
    time (fetched during persistence, since dry-run records carry no
    before-state); ``match`` says whether the two agree, with ``None`` meaning
    "no current value to compare against" (a new value, not a mismatch) or "not
    a property update" (whole-entity ops).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = Field(
        default=None,
        description=(
            "The store's row id, assigned on persistence and read back by queries. "
            "None for a freshly built suggestion (before the store assigns one). "
            "The per-row actions (Run/Discard) address rows by this id."
        ),
    )
    run_id: str = Field(description="The run this prediction belongs to.")
    shared_id: str = Field(description="The entity's Uwazi sharedId (placeholder for creates).")
    entity_title: str = Field(default="", description="The entity title for display, when known.")
    template_name: str | None = Field(
        default=None,
        description="The entity's template name when the script recorded it (the review table's Template column).",
    )
    op: SuggestionOp = Field(description="Which recorded op produced this suggestion.")
    language: str | None = Field(
        default=None,
        description=(
            "The language this row's value is written in, when the property is a per-language one "
            "(text, richtext): Uwazi stores those as [{'value', 'language'}] lists, and a translation "
            "task records one row PER LANGUAGE. None means the value is language-independent — a "
            "select/multiselect/link/date value, a title, or a whole-entity op — which is also how a "
            "multi-language value that was never split reads (see records_to_suggestions)."
        ),
    )
    property_name: str | None = Field(
        default=None,
        description=(
            "The metadata key this row proposes (or `_title` for a title change); "
            "None for whole-entity ops (delete/publish/...)."
        ),
    )
    merge_source_ids: list[str] = Field(
        default_factory=list,
        description=(
            "For a merge (update_and_delete/create_and_delete): the source entities "
            "the same Run deletes after writing the target. For a move_files row: the "
            "source entities whose files it copies onto the target. Empty for every "
            "other op. The sources are part of THIS row's action, not separate rows."
        ),
    )
    merge_files: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "For a merge or a move_files row: the uploaded files the Run copies from "
            "the sources onto the target. Each entry is a file-ref dict "
            "(``from_shared_id``, ``kind``, ``originalname``, ...). Empty for every "
            "other op, and when the dry run could not read the sources' files. "
            "Display-only: the apply path re-reads the live files."
        ),
    )
    detail_key: str | None = Field(
        default=None,
        description=(
            "A per-row discriminator INSIDE one (sharedId, op, language, property) identity, "
            "for ops whose several rows share all of those: a `create_relationships` batch "
            "records one row per link, and every link of one entity has the same sharedId, "
            "op, language and (null) property name — so the link's target sharedId rides "
            "here. None for every other op (and for legacy rows), which keeps their identity "
            "exactly what it was."
        ),
    )
    entity_created_ms: int | None = Field(
        default=None,
        description=(
            "The entity's Uwazi creationDate in epoch milliseconds (the review filters' 'Date added'). "
            "None for rows recorded before the field existed (a Sync fills it) and for creates that have "
            "no entity yet."
        ),
    )
    entity_modified_ms: int | None = Field(
        default=None,
        description=(
            "The entity's Uwazi editDate in epoch milliseconds (the review filters' 'Date modified'). "
            "None when the planning read did not carry it (legacy rows) or the entity does not exist yet."
        ),
    )
    source_shared_id: str | None = Field(
        default=None,
        description=(
            "For a `create` row: the sharedId of the entity the new one was DERIVED from (the "
            "script's optional `source_shared_id` key; a list's first entry). The entity "
            "window uses it to show the SOURCE entity's primary document — the placeholder "
            "the row itself carries has no files, so without this the PDF the suggestion is "
            "based on could not be shown. None when the create names no source."
        ),
    )
    is_validation: bool = Field(
        default=False,
        description=(
            "True when this row belongs to the run's HOLDOUT validation set: it is "
            "evidence for the performance score, never work. A validation row is "
            "never selectable, never pushed by a Run, and never counted as pending "
            "work. The operator may promote its entity out of the set (and then the "
            "rows become regular, runnable rows)."
        ),
    )
    created_shared_id: str | None = Field(
        default=None,
        description=(
            "For a `create`/`create_and_delete` row: the sharedId Uwazi minted when the row "
            "was RUN. The placeholder is gone from the display once this is set — the Target "
            "cell reads the created entity's title and links to its page. None until the "
            "create has been applied, which is what keeps a not-yet-created entity from "
            "pretending to exist."
        ),
    )
    proposed_value: Any = Field(default=None, description="The value the script would write (raw metadata shape).")
    current_value: Any = Field(default=None, description="Uwazi's current value for that key, when fetched.")
    skip_reason: str | None = Field(
        default=None,
        description=(
            "For a `skipped` row: the stable reason id (`no_document`, `no_segmentation`, "
            "`no_page_1`, `no_match`, `extraction_error`, plus harness-level "
            "`budget_exceeded`/`memory_limit_exceeded`/`pass_error` for scoped entities a "
            "stopped pass did not reach; legacy scripts may also emit `no_code_in_page_1`). "
            "The UI maps it to a descriptive sentence; the raw id stays available for "
            "filtering/support."
        ),
    )
    match: bool | None = Field(
        default=None,
        description=(
            "True when proposed equals current, False when it differs, None when there is "
            "no current value (new value) or the op carries no property comparison."
        ),
    )
    status: SuggestionStatus = Field(default=SuggestionStatus.PENDING, description="Review state.")
    rejected_values: list[str] = Field(
        default_factory=list,
        description=(
            "Multiselect labels of the proposal the operator refused. The Run writes "
            "`proposed_value` minus these (see select_values.accepted_values). Empty for every "
            "other row and for an untouched multiselect."
        ),
    )
    selected_values: list[str] | None = Field(
        default=None,
        description=(
            "The operator's EXPLICIT multiselect selection: the exact labels the Run writes. "
            "None = no explicit selection (the proposal minus `rejected_values` is used). "
            "An empty list means 'nothing selected' — the row becomes the sentinel-discarded "
            "row (ALL_VALUES_REJECTED_REASON) and a Run writes nothing."
        ),
    )
    basis: list[str] = Field(
        default_factory=list,
        description=(
            "Property names the recorded value was INFERRED from instead of the primary "
            "document (the script's `basis` key; `_title` for the entity title). Non-empty "
            "makes the entity window show those properties' values instead of the document. "
            "Display-only: never written to Uwazi."
        ),
    )
    context: str | None = Field(
        default=None,
        description=(
            "The source text the recorded value was read from (the paragraph that was "
            "classified, the segment the value was extracted from). Set by the script's "
            "`context` key in an update/create dict. Display-only: never written to "
            "Uwazi. None means the row has no context to show."
        ),
    )
    discard_reason: str | None = Field(default=None, description="Why the operator discarded this row.")
    reviewed_at: datetime | None = Field(default=None, description="When the operator last changed the status.")
    created_at: datetime | None = Field(default=None, description="When the suggestion was persisted.")


class EntityReviewRow(BaseModel):
    """One affected entity IN ONE LANGUAGE, aggregated from its suggestions.

    The review table is one row per affected entity (the checkbox feeds bulk
    accept / discard / generate-outcomes), not one row per suggestion: a
    suggestion set of thousands groups into a table of distinct entities.
    ``ops`` / ``properties`` follow first-appearance order so the display
    mirrors the script's own order; the counters are SQL ``SUM``s over the
    group's rows.

    ``language`` is part of the grouping key: a translation task updates the
    same entity in several languages and the operator reviews each of them
    separately, so the same sharedId can appear once per language. ``None`` is
    the language-independent group (a select change, a title, a delete) and is
    kept as its own row rather than repeated into every language group.
    """

    model_config = ConfigDict(frozen=True)

    shared_id: str = Field(description="The entity's sharedId (a create row keeps its dry-created-N placeholder).")
    language: str | None = Field(
        default=None,
        description="The language this row is written in; None = language-independent (the '—' group).",
    )
    entity_title: str = Field(default="", description="Display title, when any row recorded one.")
    template_names: list[str] = Field(
        default_factory=list,
        description="Distinct template names among the entity's rows, first-appearance order.",
    )
    ops: list[str] = Field(description="Distinct ops among the entity's rows, first-appearance order.")
    properties: list[str] = Field(description="Distinct non-null property names, first-appearance order.")
    proposal_count: int = Field(ge=0, description="Total suggestion rows for the entity.")
    pending: int = Field(ge=0, description="Rows still in review.")
    applied: int = Field(ge=0, description="Rows already written to Uwazi.")
    reverted: int = Field(ge=0, description="Written rows whose writes a revert undid (runnable again).")
    discarded: int = Field(ge=0, description="Rows rejected/discarded.")
    match_summary: str = Field(
        description=(
            "One of 'exact' | 'mismatch' | 'new' | 'mixed' | 'n/a': the single match verdict of the "
            "entity's property rows, 'mixed' when verdicts disagree, 'n/a' when none carries one."
        ),
    )
    has_outcome: bool = Field(
        description=(
            "True when at least one update/create row carries a proposed value — i.e. the "
            "'Generate outcomes' pass has filled the stored value this entity would receive."
        ),
    )


class OperationReviewRow(BaseModel):
    """One affected ENTITY — the review table's operation — and its suboperations.

    The table's row is the entity, so its key is the ``shared_id`` alone: a
    translation task that writes the same entity in ``es`` and ``en`` is ONE
    operation, and each language's property rows are SUBOPERATIONS of it (see
    ``Suggestion``). ``subs`` carries those rows, already narrowed by the page's
    filter — a filter is a SUBOPERATION filter, so an operation whose every part
    the filter removed never reaches the table in the first place.

    The counters are SQL sums over the SAME filter, and ``languages`` is the
    distinct language set of the matching rows (the operation has no language of
    its own; the language is a suboperation attribute).
    """

    model_config = ConfigDict(frozen=True)

    shared_id: str = Field(description="The entity's sharedId (a create row keeps its dry-created-N placeholder).")
    entity_title: str = Field(default="", description="Display title, when any row recorded one.")
    template_names: list[str] = Field(
        default_factory=list,
        description="Distinct template names among the entity's rows, first-appearance order.",
    )
    ops: list[str] = Field(description="Distinct ops among the entity's rows, first-appearance order.")
    properties: list[str] = Field(description="Distinct non-null property names, first-appearance order.")
    languages: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct languages among the matching rows (sorted, language-independent rows excluded — "
            "they carry no language). Display/navigation only; the table shows language per suboperation."
        ),
    )
    proposal_count: int = Field(ge=0, description="Total matching suggestion rows for the entity.")
    pending: int = Field(ge=0, description="Rows still in review.")
    applied: int = Field(ge=0, description="Rows already written to Uwazi.")
    reverted: int = Field(ge=0, description="Written rows whose writes a revert undid (runnable again).")
    discarded: int = Field(ge=0, description="Rows rejected/discarded.")
    validation: int = Field(
        default=0,
        ge=0,
        description=(
            "How many of the matching rows belong to the run's holdout validation set. The table "
            "marks a row 'validation' and never offers Run/Discard on those parts."
        ),
    )
    match_summary: str = Field(
        description=(
            "One of 'exact' | 'mismatch' | 'new' | 'mixed' | 'n/a': the single match verdict of the "
            "entity's property rows, 'mixed' when verdicts disagree, 'n/a' when none carries one."
        ),
    )
    has_outcome: bool = Field(
        description=(
            "True when at least one update/create row carries a proposed value — i.e. the "
            "'Generate outcomes' pass has filled the stored value this entity would receive."
        ),
    )
    modified_at: datetime | None = Field(
        default=None,
        description=(
            "The newest review activity among the operation's rows: the last status change "
            "(``reviewed_at``) or, for a row nobody has reviewed yet, when it was recorded "
            "(``created_at``). Drives the review table's Modified column and its sort."
        ),
    )
    subs: list[Suggestion] = Field(
        default_factory=list,
        description=(
            "The operation's suboperations — one Suggestion row each, in first-appearance order, "
            "already narrowed by the page's filter. Loaded per page, never for the whole set."
        ),
    )


class SuggestionFilter(BaseModel):
    """The selection predicate every review surface produces.

    The grid's checkboxes, the bulk accept/discard buttons, the subset
    re-predict, and the subset apply all funnel into either this object (a
    server-side query) or an explicit id list — never a Python-side pass over
    loaded rows. ``limit``/``offset`` are the pagination window; ``counts`` and
    ``shared_ids`` ignore them (they aggregate / project instead).
    """

    model_config = ConfigDict(frozen=True)

    status: list[SuggestionStatus] | None = Field(
        default=None,
        description=(
            "Only rows in these statuses (the review table's multi-select Status filter). "
            "An explicit empty list matches NOTHING."
        ),
    )
    op: list[str] | None = Field(
        default=None,
        description=(
            "Only rows of these ops (the review table's multi-select Op filter). An explicit empty list matches NOTHING."
        ),
    )
    display_status: (
        list[Literal["pending", "applied", "reverted", "discarded", "excluded", "matched", "info", "validate"]] | None
    ) = Field(
        default=None,
        description=(
            "Only rows whose DISPLAYED status (the table's Status badge) is one of these. "
            "The lifecycle ``status`` column stores a skipped row as pending, but the table "
            "shows 'excluded'; this filter selects by the word the operator sees. An explicit "
            "empty list matches NOTHING. None = no constraint."
        ),
    )
    property_name: str | None = Field(default=None, description="Only rows for this property (or '_title').")
    match: Literal["exact", "mismatch", "new"] | None = Field(
        default=None,
        description=(
            "Only rows with this match verdict: 'exact' (proposed equals current), "
            "'mismatch' (differs), 'new' (no current value to compare). None = no filter. "
            "A three-way literal rather than a bool because 'new' is a distinct, "
            "operator-meaningful state, not the absence of a filter."
        ),
    )
    matches: list[Literal["exact", "mismatch", "new"]] | None = Field(
        default=None,
        description=(
            "Only VALIDATION rows whose frozen-label comparison is one of these verdicts. "
            "The review table's Status filter exposes 'match' / 'mismatch' for the holdout "
            "rows (their lifecycle status is not the question); this field carries that "
            "choice. An explicit empty list matches NOTHING."
        ),
    )
    text: str | None = Field(default=None, description="Case-insensitive LIKE over title + sharedId.")
    shared_ids: list[str] | None = Field(
        default=None,
        description=(
            "Restrict to these sharedIds (every language of them). An explicit "
            "empty list matches NOTHING — 'nothing selected' is distinct from 'no constraint'."
        ),
    )
    entity_languages: list[tuple[str, str | None]] | None = Field(
        default=None,
        description=(
            "Restrict to these (sharedId, language) PAIRS — the table's checkbox "
            "selection, whose rows are per language. A pair with None language "
            "means the language-independent group. An explicit empty list matches "
            "NOTHING, as with shared_ids."
        ),
    )
    languages: list[str] | None = Field(
        default=None,
        description=(
            "Restrict to rows written in these languages (the table's Language filter). "
            "The language-independent rows (language IS NULL) are never matched by it — "
            "they are their own group. An explicit empty list matches NOTHING."
        ),
    )
    created_from_ms: int | None = Field(
        default=None,
        description="Only entities created at/after this epoch-ms instant (the 'Date added' filter's from-bound).",
    )
    created_to_ms: int | None = Field(
        default=None,
        description="Only entities created at/before this epoch-ms instant (the 'Date added' filter's to-bound).",
    )
    modified_from_ms: int | None = Field(
        default=None,
        description="Only entities modified at/after this epoch-ms instant (the 'Date modified' filter's from-bound).",
    )
    modified_to_ms: int | None = Field(
        default=None,
        description="Only entities modified at/before this epoch-ms instant (the 'Date modified' filter's to-bound).",
    )
    suggestion_ids: list[int] | None = Field(
        default=None,
        description=(
            "Restrict to these suggestion row ids — the SUBOPERATION selection, which is "
            "how the review table's checked parts reach the store. An explicit empty list "
            "matches NOTHING (nothing checked is distinct from no constraint)."
        ),
    )
    is_validation: bool | None = Field(
        default=None,
        description=(
            "Restrict to holdout validation rows (True) or regular rows (False). None = no "
            "constraint. The apply path sets it to False so a Run can never push a validation "
            "row whatever its status."
        ),
    )
    limit: int = Field(default=25, ge=1, description="Page size (ignored by aggregate/projection queries).")
    offset: int = Field(default=0, ge=0, description="Page offset (ignored by aggregate/projection queries).")
    sort_by: Literal["recorded", "modified", "title", "template", "ops", "status"] = Field(
        default="recorded",
        description=(
            "How the OPERATIONS page is ordered. 'recorded' preserves the script's own order "
            "(the first suggestion id); the rest sort by the review table's columns, so the "
            "order is global rather than limited to the loaded page."
        ),
    )
    sort_desc: bool = Field(
        default=False,
        description="True for descending order. The review page turns it on for 'modified' so the latest rows read first.",
    )

    def without(self, *fields: str) -> "SuggestionFilter":
        """A copy of this filter with some fields cleared (pure).

        The review page counts each filter's options against the OTHER active
        filters: the Status options must say how many rows remain once the
        Property/Operation/Language/Validation choices are applied, not the
        whole run's totals. Clearing one field at a time — ``without("status")``
        for the Status options, ``without("op")`` for the Operation options —
        is that count's filter.
        """
        return self.model_copy(update={field: None for field in fields})


class PredictionPass(BaseModel):
    """One prediction pass over a run's script: its budget, spend, progress, and outcome.

    There is exactly ONE pass row per run — the review table is a single live
    table, and a re-run overwrites this row instead of adding another.

    The UI polls this row while a pass runs (``entities_done`` vs
    ``entities_total``) and reads it afterwards for the spent-vs-budget badge —
    including the ``ABORTED`` case, where the spend is exactly why the pass
    stopped.
    """

    model_config = ConfigDict(frozen=True)

    run_id: str = Field(description="The run the pass belongs to.")
    status: PredictionAttemptStatus = Field(default=PredictionAttemptStatus.RUNNING, description="Pass lifecycle state.")
    budget: LlmBudget = Field(description="The approved ceiling this pass ran under.")
    spent: LlmUsage = Field(default_factory=LlmUsage, description="Real consumption recorded by the ledger.")
    entities_total: int = Field(default=0, description="How many entities the pass intends to cover.")
    entities_done: int = Field(default=0, description="How many entities have been processed so far.")
    entity_scope: list[str] | None = Field(
        default=None,
        description=(
            "The sharedIds a subset pass was restricted to (None = the script's own "
            "discovery, i.e. the whole instance it selects)."
        ),
    )
    error: str | None = Field(default=None, description="Why the pass aborted/failed, when it did.")
    created_at: datetime | None = Field(default=None, description="When the pass started.")
    finished_at: datetime | None = Field(default=None, description="When the pass reached a terminal state.")
    refused_commit: bool = Field(
        default=False,
        description=(
            "The pass ran cleanly but its plan has NOTHING the operator can run (a 'changes' plan of "
            "info rows only). Nothing was merged, so the run's previous table — and its previous "
            "script — are unchanged; the message says why. Separate from ``error`` because a refused "
            "commit leaves a USABLE table, while a failure leaves none."
        ),
    )


def entity_language_key(shared_id: str, language: str | None) -> str:
    """One review-table row's identity: the entity plus its language (pure).

    The table's rows are per (entity, language), so the checkbox, the Quasar
    ``row_key`` and the store's per-group projection all need the same flat key.
    The language-independent group keys as an empty language, which keeps it a
    distinct row rather than colliding with any language.
    """
    return f"{shared_id}|{language or ''}"


__all__ = [
    "CREATE_OPS",
    "DISPLAY_ONLY_OPS",
    "EntityReviewRow",
    "FILE_OPS",
    "INFO_OP",
    "MATCHED_OP",
    "MERGE_OPS",
    "MOVE_OP",
    "OperationReviewRow",
    "PROPERTY_OPS",
    "PredictionAttemptStatus",
    "PredictionPass",
    "REVERT_RECREATES_OPS",
    "SKIP_REASON_LABELS",
    "SKIPPED_OP",
    "Suggestion",
    "SuggestionFilter",
    "SuggestionOp",
    "SuggestionStatus",
    "TITLE_PROPERTY",
    "UPDATE_OPS",
    "entity_language_key",
    "skip_reason_label",
]
