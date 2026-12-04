"""Row/SQL helpers shared by the suggestion-store mixins (moved verbatim)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from uwazi_admin_agent.domain.suggestion import (
    PredictionAttemptStatus,
    PredictionPass,
    Suggestion,
    SuggestionFilter,
    SuggestionStatus,
)

_TABLES = """
CREATE TABLE IF NOT EXISTS prediction_pass (
    run_id TEXT NOT NULL PRIMARY KEY,
    status TEXT NOT NULL,
    budget TEXT NOT NULL,
    spent TEXT NOT NULL,
    entities_total INTEGER NOT NULL DEFAULT 0,
    entities_done INTEGER NOT NULL DEFAULT 0,
    entity_scope TEXT,
    error TEXT,
    refused_commit INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS suggestion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    shared_id TEXT NOT NULL,
    entity_title TEXT NOT NULL DEFAULT '',
    template_name TEXT,
    op TEXT NOT NULL,
    language TEXT,
    property_name TEXT,
    detail_key TEXT,
    proposed_value TEXT,
    current_value TEXT,
    skip_reason TEXT,
    match_state INTEGER,
    merge_source_ids TEXT,
    merge_files TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    is_validation INTEGER NOT NULL DEFAULT 0,
    created_shared_id TEXT,
    rejected_values TEXT,
    selected_values TEXT,
    basis TEXT,
    context TEXT,
    source_shared_id TEXT,
    entity_created_ms INTEGER,
    entity_modified_ms INTEGER,
    discard_reason TEXT,
    reviewed_at TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS drift_baseline (
    run_id TEXT NOT NULL,
    shared_id TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    edit_date INTEGER,
    title TEXT,
    captured_at TEXT,
    PRIMARY KEY (run_id, shared_id, language)
);

CREATE TABLE IF NOT EXISTS drift_state (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'unknown',
    baseline_max_edit_date INTEGER,
    live_count INTEGER,
    checked_at TEXT,
    checked_by TEXT,
    detail TEXT,
    modified_count INTEGER NOT NULL DEFAULT 0,
    files_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0
);
"""


_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS suggestion_identity
    ON suggestion (
        run_id, shared_id, op,
        ifnull(language, ''), ifnull(property_name, ''), ifnull(detail_key, '')
    );

CREATE INDEX IF NOT EXISTS suggestion_review
    ON suggestion (run_id, status, match_state);

CREATE INDEX IF NOT EXISTS suggestion_entity_language
    ON suggestion (run_id, shared_id, language);

CREATE INDEX IF NOT EXISTS suggestion_validation
    ON suggestion (run_id, is_validation);
"""


# The rows a Run may write: still to be written, or written once and then
# reverted (which makes them runnable again).
RUNNABLE_STATUSES: tuple[str, ...] = (
    SuggestionStatus.PENDING.value,
    SuggestionStatus.REVERTED.value,
)


# The Operation filter's value for a row: the run's holdout rows read
# "validate" (they are evidence for the score, not a write of their own), every
# other row reads its recorded op. Both the facet counts and the filter use it,
# so picking "validate" selects exactly the rows the table labels that way.
OP_VALUE_EXPR: str = "CASE WHEN is_validation = 1 THEN 'validate' ELSE op END"


# The Status filter's value for a row: the word the review table's STATUS column
# shows, not the stored lifecycle state. A skipped row is stored PENDING but the
# table badges it "excluded" (and a matched row "matched"), so counting it under
# "pending" told the operator there was pending work while every visible badge
# said otherwise. Holdout rows are their own value here; their VERDICT
# (match/mismatch) rides the ``matches`` filter instead, exactly as the badge
# shows it.
DISPLAY_STATUS_EXPR: str = """
CASE
    WHEN is_validation = 1 THEN 'validate'
    WHEN op = 'skipped' THEN 'excluded'
    WHEN op = 'matched' THEN 'matched'
    WHEN op = 'info' THEN 'info'
    ELSE status
END"""

_OPERATION_SORT_FIELDS: dict[str, str] = {
    "recorded": "first_id",
    "modified": "modified_sort",
    "title": "title_sort",
    "template": "template_sort",
    "ops": "ops_sort",
    "status": "status_sort",
}

# The Status column's sort rank: an INTEGER rank per group, not the row status.
# The words the review table can show on the badge (via ``operation_status`` and
# its overrides) must be what the sort groups by — otherwise a click on Status
# looks broken precisely on the rows the operator watches: holdout evidence and
# display-only outcomes are stored as ordinary rows, but their badge says
# "validate"/"info"/"matched"/"excluded", so bucketing by the raw status
# lumps them all into "pending" while the table shows different words. Within a
# word the order ties back to ``first_id``, so ties always keep recorded order.
# Lifecycle order, most actionable first: work remaining, then outcomes, then
# evidence, then display-only noise.
#   0 pending · 1 applied · 2 reverted · 3 discarded · 4 validation
#   5 matched ("matched") · 6 skipped ("excluded") · 7 info
OPERATION_STATUS_RANK_CASE: str = """
CASE
    WHEN COUNT(*) = SUM(CASE WHEN is_validation = 1 THEN 1 ELSE 0 END) THEN 5
    WHEN COUNT(*) = SUM(CASE WHEN op = 'info' THEN 1 ELSE 0 END) THEN 8
    WHEN COUNT(*) = SUM(CASE WHEN op = 'matched' THEN 1 ELSE 0 END) THEN 6
    WHEN COUNT(*) = SUM(CASE WHEN op = 'skipped' THEN 1 ELSE 0 END) THEN 7
    WHEN COUNT(*) = SUM(CASE WHEN status = 'applied' THEN 1 ELSE 0 END) THEN 1
    -- Some parts written, some not: the operation reads "mixed" and sorts
    -- between fully applied and fully reverted (work landed, work remains).
    WHEN SUM(CASE WHEN status = 'applied' THEN 1 ELSE 0 END) > 0 THEN 2
    WHEN COUNT(*) = SUM(CASE WHEN status = 'reverted' THEN 1 ELSE 0 END) THEN 3
    WHEN COUNT(*) = SUM(CASE WHEN status = 'discarded' THEN 1 ELSE 0 END) THEN 4
    ELSE 0
END"""


def operation_order_by(sort_by: str, sort_desc: bool) -> str:
    """The ORDER BY clause for one page of operations (pure; whitelisted fields).

    The sort control orders the WHOLE filtered set in SQL, so page flips keep
    the order rather than sorting one page at a time. Unknown values fall back
    to the recorded order, and every non-recorded order ties on ``first_id`` so
    two rows with the same title keep a stable page order. A row with no
    timestamp sorts last in either direction.
    """
    if sort_by not in _OPERATION_SORT_FIELDS or sort_by == "recorded":
        return f"first_id {'DESC' if sort_desc else 'ASC'}"
    direction = "DESC" if sort_desc else "ASC"
    field = _OPERATION_SORT_FIELDS[sort_by]
    if sort_by == "modified":
        return f"modified_sort IS NULL, modified_sort {direction}, first_id ASC"
    return f"{field} {direction}, first_id ASC"


def match_summary_of(verdicts: int, verdict_rows: int, has_mismatch: bool) -> str:
    """An entity group's match verdict label (pure).

    ``verdicts`` is COUNT(DISTINCT match_state) over the group's rows (NULLs are
    NOT distinct-counted by SQL), ``verdict_rows`` the count of property rows
    that actually carry a proposal to compare, ``has_mismatch`` whether any row
    carries ``match_state = 0``. A single distinct verdict is its label;
    more than one distinct verdict = "mixed"; nothing comparable = "n/a" (and a
    NULL-only group is "new" — the proposed value has no current counterpart).
    """
    if verdicts > 1:
        return "mixed"
    if verdicts == 1:
        return "mismatch" if has_mismatch else "exact"
    return "new" if verdict_rows else "n/a"


def latest_review_activity(subs: list[Suggestion]) -> datetime | None:
    """The newest OPERATOR ACTION among one operation's rows (pure).

    Only ``reviewed_at`` counts: the Modified column answers "when did someone
    act on this?", so a freshly recorded row (nobody has touched it) reads
    empty instead of borrowing its recording time. The comparison is numeric
    (``timestamp()``) so a legacy NAIVE timestamp and a timezone-aware one can
    still be ordered together instead of raising ``TypeError``.
    """
    stamps = [sub.reviewed_at for sub in subs]
    present = [stamp for stamp in stamps if stamp is not None]
    if not present:
        return None

    def _key(value: datetime) -> float:
        try:
            return value.timestamp()
        except (ValueError, OSError, OverflowError):
            return float("-inf")

    return max(present, key=_key)


def _entity_fields(subs: list[Suggestion]) -> dict[str, list[str]]:
    """One operation's ops / templates / properties, first-appearance order (pure).

    The page-sized suboperation rows ARE the source: no second projection query
    is needed, and the order mirrors the rows the table shows. ``properties``
    skips whole-entity rows (a delete writes no property) and keeps ``_title``,
    which is a real, filterable row.
    """
    ops: list[str] = []
    templates: list[str] = []
    properties: list[str] = []
    for sub in subs:
        if sub.op not in ops:
            ops.append(sub.op)
        if sub.template_name and sub.template_name not in templates:
            templates.append(sub.template_name)
        if sub.property_name is not None and sub.property_name not in properties:
            properties.append(sub.property_name)
    return {"ops": ops, "templates": templates, "properties": properties}


def _json_or_none(value: Any) -> str | None:
    """Serialize a value for a TEXT column (None stays SQL NULL)."""
    if value is None:
        return None
    return json.dumps(value)


def _value_from_json(text: str | None) -> Any:
    """Deserialize a TEXT column back to a value (NULL → None)."""
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _dt_to_text(value: datetime | None) -> str | None:
    """Serialize a datetime as ISO-8601 (sorted lexicographically)."""
    return value.isoformat() if value is not None else None


def _dt_from_text(text: str | None) -> datetime | None:
    """Parse an ISO-8601 datetime (tolerating a naive legacy value)."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _pairs_by_language(
    pairs: list[tuple[str, str | None]],
) -> list[tuple[str | None, list[str]]]:
    """Group ``(sharedId, language)`` pairs by language, deduping ids (pure).

    Groups and ids keep their first-appearance order, so the generated clause
    and its bound parameters are deterministic.
    """
    grouped: dict[str | None, dict[str, None]] = {}
    for shared_id, language in pairs:
        grouped.setdefault(language, {}).setdefault(shared_id, None)
    return [(language, list(ids_by_shared_id)) for language, ids_by_shared_id in grouped.items()]


def _or_tree(terms: list[str]) -> str:
    """Join ``terms`` with OR as a BALANCED tree (pure).

    SQLite parses a flat ``a OR b OR c ...`` chain into a left-deep tree, so its
    depth grows with the number of terms and can exceed
    ``SQLITE_MAX_EXPR_DEPTH`` (1000 in stock builds), failing with "Expression
    tree is too large" before touching any row. The pair selection is already
    collapsed to one term per language by :func:`_pairs_by_language`; this keeps
    any many-term OR shallow (depth ``O(log n)``) while preserving order, so the
    bound parameters still line up with their placeholders.
    """
    if len(terms) == 1:
        return terms[0]
    mid = len(terms) // 2
    return f"({_or_tree(terms[:mid])} OR {_or_tree(terms[mid:])})"


def build_where(f: SuggestionFilter, run_id: str) -> tuple[str, list[Any]]:
    """Compose the parameterized WHERE clause for a filter (pure).

    Returns ``(sql, params)`` where ``sql`` starts with ``run_id = ?`` and
    appends only the predicates the filter actually sets. Every value is a bound
    parameter, so no filter input is ever interpolated into SQL.
    ``limit``/``offset`` are deliberately NOT part of the clause — the caller
    appends them, and the count/projection queries omit them.
    """
    clause = ["run_id = ?"]
    params: list[Any] = [run_id]
    if f.status is not None:
        if not f.status:
            clause.append("1 = 0")  # an explicit empty selection matches nothing
        else:
            clause.append(f"status IN ({', '.join('?' for _ in f.status)})")
            params.extend(s.value for s in f.status)
    if f.op is not None:
        # "validate" names the row's DISPLAY op (see OP_VALUE_EXPR): the run's
        # holdout rows. Every other value selects a regular row of that op, so
        # picking "update" never returns the validation evidence beside it.
        if not f.op:
            clause.append("1 = 0")
        else:
            wants_validate = "validate" in f.op
            regular = [value for value in f.op if value != "validate"]
            terms: list[str] = []
            if regular:
                terms.append(f"(is_validation = 0 AND op IN ({', '.join('?' for _ in regular)}))")
                params.extend(regular)
            if wants_validate:
                terms.append("is_validation = 1")
            clause.append(f"({' OR '.join(terms)})")
    if f.display_status is not None:
        # The Status filter selects the words the table SHOWS (DISPLAY_STATUS_EXPR),
        # not the stored lifecycle status: an excluded row is stored pending but
        # badges "excluded", and offering "pending" for it told the operator
        # there was runnable work where there was none.
        if not f.display_status:
            clause.append("1 = 0")
        else:
            placeholders = ", ".join("?" for _ in f.display_status)
            clause.append(f"({DISPLAY_STATUS_EXPR}) IN ({placeholders})")
            params.extend(f.display_status)
    if f.property_name is not None:
        clause.append("property_name = ?")
        params.append(f.property_name)
    if f.match is not None:
        if f.match == "new":
            clause.append("match_state IS NULL")
        else:
            clause.append("match_state = ?")
            params.append(1 if f.match == "exact" else 0)
    if f.matches is not None:
        # The Status filter's "match"/"mismatch" options describe the HOLDOUT
        # comparison, not the lifecycle status: they are scoped to validation
        # rows so choosing one can never show regular work under a verdict word.
        if not f.matches:
            clause.append("1 = 0")
        else:
            verdict_terms: list[str] = []
            if "exact" in f.matches:
                verdict_terms.append("(is_validation = 1 AND match_state = 1)")
            differing = [value for value in f.matches if value != "exact"]
            if differing:
                predicates: list[str] = []
                if "mismatch" in differing:
                    predicates.append("match_state = 0")
                if "new" in differing:
                    predicates.append("match_state IS NULL")
                verdict_terms.append(f"(is_validation = 1 AND ({' OR '.join(predicates)}))")
            clause.append(f"({' OR '.join(verdict_terms)})")
    if f.text:
        clause.append("(entity_title LIKE ? OR shared_id LIKE ?)")
        like = f"%{f.text}%"
        params.extend([like, like])
    if f.shared_ids is not None:
        if not f.shared_ids:
            clause.append("1 = 0")  # an explicit empty selection matches nothing
        else:
            clause.append(f"shared_id IN ({', '.join('?' for _ in f.shared_ids)})")
            params.extend(f.shared_ids)
    if f.entity_languages is not None:
        # The table's rows are per language, so the selection is (sharedId,
        # language) pairs. Grouping them by language turns thousands of
        # ``(shared_id = ? AND language = ?)`` OR terms into ONE
        # ``language = ? AND shared_id IN (...)`` term per language: the clause
        # stays small, the ids use the shared_id index, and a whole-result
        # selection no longer builds a tree deep enough to trip SQLite's
        # expression-depth limit. A None language is the language-independent
        # group, hence IS NULL.
        if not f.entity_languages:
            clause.append("1 = 0")
        else:
            terms = []
            for language, shared_ids in _pairs_by_language(f.entity_languages):
                placeholders = ", ".join("?" for _ in shared_ids)
                if language is None:
                    terms.append(f"(language IS NULL AND shared_id IN ({placeholders}))")
                    params.extend(shared_ids)
                else:
                    terms.append(f"(language = ? AND shared_id IN ({placeholders}))")
                    params.append(language)
                    params.extend(shared_ids)
            clause.append(_or_tree(terms))
    if f.languages is not None:
        # The table's Language filter names the languages a SUBOPERATION is
        # written in; the language-independent rows belong to no language, so
        # they are not part of this selection.
        if not f.languages:
            clause.append("1 = 0")
        else:
            clause.append(f"language IN ({', '.join('?' for _ in f.languages)})")
            params.extend(f.languages)
    if f.created_from_ms is not None:
        # "Date added": the entity's own Uwazi creationDate. A row without one
        # (legacy, or a create not yet applied) cannot satisfy a date bound and
        # disappears from the filtered view until a Sync records it.
        clause.append("entity_created_ms >= ?")
        params.append(f.created_from_ms)
    if f.created_to_ms is not None:
        clause.append("entity_created_ms <= ?")
        params.append(f.created_to_ms)
    if f.modified_from_ms is not None:
        clause.append("entity_modified_ms >= ?")
        params.append(f.modified_from_ms)
    if f.modified_to_ms is not None:
        clause.append("entity_modified_ms <= ?")
        params.append(f.modified_to_ms)
    if f.is_validation is not None:
        clause.append("is_validation = ?")
        params.append(1 if f.is_validation else 0)
    if f.suggestion_ids is not None:
        # The SUBOPERATION selection: the review table's checked parts are
        # suggestion row ids, so the bulk Run/Discard/Restore scopes to exactly
        # those rows (not to their entity-language siblings).
        if not f.suggestion_ids:
            clause.append("1 = 0")
        else:
            clause.append(f"id IN ({', '.join('?' for _ in f.suggestion_ids)})")
            params.extend(f.suggestion_ids)
    return " AND ".join(clause), params


def _row_to_suggestion(row: sqlite3.Row) -> Suggestion:
    """Convert one ``suggestion`` row into the domain model."""
    match_state = row["match_state"]
    return Suggestion(
        id=int(row["id"]),
        run_id=row["run_id"],
        shared_id=row["shared_id"],
        entity_title=row["entity_title"],
        template_name=row["template_name"],
        op=row["op"],
        language=row["language"],
        property_name=row["property_name"],
        detail_key=row["detail_key"],
        proposed_value=_value_from_json(row["proposed_value"]),
        current_value=_value_from_json(row["current_value"]),
        skip_reason=row["skip_reason"],
        match=None if match_state is None else bool(match_state),
        merge_source_ids=_value_from_json(row["merge_source_ids"]) or [],
        merge_files=_value_from_json(row["merge_files"]) or [],
        status=SuggestionStatus(row["status"]),
        is_validation=bool(row["is_validation"]),
        created_shared_id=row["created_shared_id"] if "created_shared_id" in row.keys() else None,
        rejected_values=_value_from_json(row["rejected_values"]) or [],
        selected_values=_value_from_json(row["selected_values"]),
        basis=_value_from_json(row["basis"]) or [],
        context=row["context"],
        source_shared_id=row["source_shared_id"],
        entity_created_ms=row["entity_created_ms"] if "entity_created_ms" in row.keys() else None,
        entity_modified_ms=row["entity_modified_ms"] if "entity_modified_ms" in row.keys() else None,
        discard_reason=row["discard_reason"],
        reviewed_at=_dt_from_text(row["reviewed_at"]),
        created_at=_dt_from_text(row["created_at"]),
    )


def _row_to_pass(row: sqlite3.Row) -> PredictionPass:
    """Convert one ``prediction_pass`` row into the domain model."""
    return PredictionPass(
        run_id=row["run_id"],
        status=PredictionAttemptStatus(row["status"]),
        budget=_value_from_json(row["budget"]),
        spent=_value_from_json(row["spent"]),
        entities_total=row["entities_total"],
        entities_done=row["entities_done"],
        entity_scope=_value_from_json(row["entity_scope"]),
        error=row["error"],
        created_at=_dt_from_text(row["created_at"]),
        finished_at=_dt_from_text(row["finished_at"]),
        refused_commit=bool(row["refused_commit"]) if "refused_commit" in row.keys() else False,
    )
