# mypy: disable-error-code="attr-defined"
"""Suggestion-store module split out of ``sqlite_suggestion_store`` (behavior preserved)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from loguru import logger

from uwazi_admin_agent.domain.review_refresh import (
    ReconciliationSummary,
    identity_of,
    keeps_after_refresh,
    matched_swap_pairs,
    reconciled_status,
    same_proposal,
    suggestion_identity,
)
from uwazi_admin_agent.domain.select_values import ALL_VALUES_REJECTED_REASON
from uwazi_admin_agent.domain.suggestion import (
    INFO_OP,
    MATCHED_OP,
    REVERT_RECREATES_OPS,
    UPDATE_OPS,
    Suggestion,
    SuggestionFilter,
    SuggestionStatus,
)

from .sql import _dt_to_text, _json_or_none, _value_from_json, build_where


def _reconciled_values(old: Any, suggestion: Suggestion, now_text: str | None) -> tuple[tuple[Any, ...], dict[str, bool]]:
    """The UPDATE bindings for one stored row that survives a refresh (pure-ish).

    Shared by the identity match and by the matched/update swap, so both apply
    exactly the same status rules. The tuple order must match the UPDATE
    statement in ``reconcile_suggestions``.
    """
    old_status = SuggestionStatus(str(old["status"]))
    same = same_proposal(_value_from_json(old["proposed_value"]), suggestion.proposed_value)
    status = reconciled_status(
        old_status,
        same=same,
        # A delete/merge undo re-created an entity, so the reverted row
        # could not be run again. The refresh has just re-read the
        # operation from live Uwazi (and replaced a merge's source ids),
        # so it is safe to put it back in the runnable queue.
        rerun_after_refresh=str(old["op"]) in REVERT_RECREATES_OPS,
    )
    # A display-only outcome is not work the operator can accept or run: coming
    # back to MATCHED drops any pending review decision (APPLIED, a write that
    # really happened, stays as history). Promoting a MATCHED row to a real
    # change puts it back in the review queue.
    if suggestion.op == MATCHED_OP:
        status = SuggestionStatus.APPLIED if old_status is SuggestionStatus.APPLIED else SuggestionStatus.PENDING
    elif str(old["op"]) == MATCHED_OP:
        status = SuggestionStatus.PENDING
    elif old_status is SuggestionStatus.APPLIED and suggestion.op in UPDATE_OPS:
        # The refresh now sees a REAL change for a row this run already applied:
        # the live value no longer holds what the run wrote (the operator undid
        # it in Uwazi, or another run replaced it). The applied history is stale,
        # so reopen the row — the sync has just refreshed its Current value and
        # the operator must be able to review and run it again. When Uwazi still
        # holds the written value the pass emits a MATCHED row, handled above,
        # and the applied status stays as history.
        status = SuggestionStatus.PENDING
    discard_reason = old["discard_reason"] if status is SuggestionStatus.DISCARDED else None
    reviewed_at = old["reviewed_at"] if status is old_status else now_text
    old_rejected = _value_from_json(old["rejected_values"]) or []
    # Same proposal keeps the operator's value-level choices; a changed
    # proposal clears them (never carry stale tokens into a new list).
    rejected_values: list[str] = old_rejected if same else []
    old_selected = _value_from_json(old["selected_values"])
    # The explicit selection is operator state like the rejections: a changed
    # proposal clears it, the same proposal keeps it.
    selected_values: list[str] | None = old_selected if same else None
    if not same and old_status is SuggestionStatus.DISCARDED:
        # A whole-row discard left by the value mechanism only means
        # "nothing left to keep", not a real refusal: the refresh puts
        # the new proposal back into review.
        if old["discard_reason"] == ALL_VALUES_REJECTED_REASON:
            status = SuggestionStatus.PENDING
            discard_reason = None
    old_match = old["match_state"]
    new_match = None if suggestion.match is None else (1 if suggestion.match else 0)
    refreshed = (
        not same
        or old["entity_title"] != suggestion.entity_title
        or old["template_name"] != suggestion.template_name
        or _value_from_json(old["current_value"]) != suggestion.current_value
        or old["skip_reason"] != suggestion.skip_reason
        or old_match != new_match
        or (_value_from_json(old["merge_files"]) or []) != suggestion.merge_files
        or str(old["op"]) != suggestion.op
        or old["detail_key"] != suggestion.detail_key
        or (_value_from_json(old["basis"]) or []) != suggestion.basis
        or old["context"] != suggestion.context
        or old["source_shared_id"] != suggestion.source_shared_id
        or old["entity_created_ms"] != suggestion.entity_created_ms
        or old["entity_modified_ms"] != suggestion.entity_modified_ms
    )
    values = (
        suggestion.op,
        suggestion.detail_key,
        suggestion.entity_title,
        suggestion.template_name,
        _json_or_none(suggestion.proposed_value),
        _json_or_none(suggestion.current_value),
        suggestion.skip_reason,
        new_match,
        _json_or_none(suggestion.merge_source_ids) if suggestion.merge_source_ids else None,
        _json_or_none(suggestion.merge_files) if suggestion.merge_files else None,
        status.value,
        discard_reason,
        _json_or_none(rejected_values) if rejected_values else None,
        _json_or_none(selected_values) if selected_values is not None else None,
        _json_or_none(suggestion.basis) if suggestion.basis else None,
        suggestion.context,
        suggestion.source_shared_id,
        suggestion.entity_created_ms,
        suggestion.entity_modified_ms,
        1 if suggestion.is_validation else 0,
        suggestion.created_shared_id or old["created_shared_id"],
        reviewed_at,
        int(old["id"]),
    )
    return values, {
        "refreshed": refreshed,
        "status_reset": status is SuggestionStatus.PENDING and status is not old_status,
    }


class WritesMixin:
    """Suggestion-store writes methods (moved verbatim from the original class)."""

    def add_suggestions(self, suggestions: list[Suggestion]) -> None:
        """Upsert suggestion rows, preserving operator review state.

        The upsert refreshes the PROPOSAL columns (proposed/current/match/title)
        and leaves the REVIEW columns (status/discard_reason/reviewed_at)
        untouched for an existing identity: a re-run over the same scope must
        not silently un-discard an operator's earlier decision.
        """
        if not suggestions:
            return
        rows = [
            (
                s.run_id,
                s.shared_id,
                s.entity_title,
                s.template_name,
                s.op,
                s.language,
                s.property_name,
                s.detail_key,
                _json_or_none(s.proposed_value),
                _json_or_none(s.current_value),
                s.skip_reason,
                None if s.match is None else (1 if s.match else 0),
                _json_or_none(s.merge_source_ids) if s.merge_source_ids else None,
                _json_or_none(s.merge_files) if s.merge_files else None,
                s.status.value,
                1 if s.is_validation else 0,
                s.created_shared_id,
                _json_or_none(s.rejected_values) if s.rejected_values else None,
                _json_or_none(s.selected_values) if s.selected_values is not None else None,
                _json_or_none(s.basis) if s.basis else None,
                s.context,
                s.source_shared_id,
                s.entity_created_ms,
                s.entity_modified_ms,
                s.discard_reason,
                _dt_to_text(s.reviewed_at),
                _dt_to_text(s.created_at),
            )
            for s in suggestions
        ]
        logger.info("prediction suggestions upserted: {} row(s)", len(rows))
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO suggestion
                    (run_id, shared_id, entity_title, template_name, op, language, property_name,
                     detail_key, proposed_value, current_value, skip_reason, match_state, merge_source_ids,
                     merge_files, status, is_validation, created_shared_id, rejected_values,
                     selected_values, basis, context, source_shared_id, entity_created_ms,
                     entity_modified_ms, discard_reason, reviewed_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id, shared_id, op, ifnull(language, ''), ifnull(property_name, ''),
                             ifnull(detail_key, ''))
                DO UPDATE SET
                    entity_title = excluded.entity_title,
                    template_name = excluded.template_name,
                    proposed_value = excluded.proposed_value,
                    current_value = excluded.current_value,
                    skip_reason = excluded.skip_reason,
                    match_state = excluded.match_state,
                    merge_source_ids = excluded.merge_source_ids,
                    merge_files = excluded.merge_files,
                    basis = excluded.basis,
                    context = excluded.context,
                    source_shared_id = excluded.source_shared_id,
                    entity_created_ms = excluded.entity_created_ms,
                    entity_modified_ms = excluded.entity_modified_ms,
                    is_validation = excluded.is_validation,
                    created_shared_id = COALESCE(excluded.created_shared_id, suggestion.created_shared_id)
                """,
                rows,
            )
            self._conn.commit()

    def reconcile_suggestions(
        self,
        run_id: str,
        suggestions: list[Suggestion],
        entity_scope: list[str] | None = None,
    ) -> ReconciliationSummary:
        """Merge a refreshed script pass into the SAME table, in place.

        Unlike :meth:`add_suggestions` (which preserves every status on an
        identity match), a refresh also reacts to the proposal CHANGING and to
        rows the script no longer produces. The pure rules live in
        :mod:`uwazi_admin_agent.domain.review_refresh`; this method applies
        them in one transaction:

        - new identity → insert PENDING;
        - same proposal → keep the operator's status, refresh the proposal
          columns (including ``current_value``);
        - changed proposal → PENDING unless the row is DISCARDED;
        - a property that starts/stops matching Uwazi → the SAME row becomes the
          incoming ``update``/``matched`` row (one row, one identity slot);
        - missing → APPLIED stays APPLIED (it really happened: the run's
          history), everything else is DELETED.

        Deleting beats parking a retired row: a stale row still counts in the
        header cards and in the Op/Status filter options, so it reads as work
        the table does not contain. That is exactly how a re-plan used to leave
        TWO rows for one entity — the earlier pass's ``skipped`` row beside the
        new proposal, one of them under a language group the entity no longer
        writes.

        ``entity_scope`` narrows the merge to the entities the pass covered
        (None = the whole run). A scope-limited pass says NOTHING about the
        entities it never visited, so their rows are left exactly as they are —
        only the rows of the covered entities can be removed. INFO rows are the
        exception: their synthetic ``info-N`` id names no entity, and the pass
        always re-decides them, so a scoped refresh removes a stale info row
        instead of leaving it in the table forever.
        """
        scope = set(entity_scope) if entity_scope is not None else None
        existing = self._query("SELECT * FROM suggestion WHERE run_id = ?", (run_id,))
        if scope is not None:
            # INFO rows have synthetic ids that name no entity, and the pass
            # always re-decides them, so a scoped refresh can drop a stale one
            # instead of leaving it in the table forever. Matched/skipped rows
            # DO name real entities, so they follow the same scope rule as
            # changes: an unscoped entity's result stays untouched.
            existing = [row for row in existing if str(row["op"]) == INFO_OP or str(row["shared_id"]) in scope]
        incoming_by_key: dict[tuple[str, str, str, str, str], Suggestion] = {}
        for suggestion in suggestions:
            incoming_by_key[identity_of(suggestion)] = suggestion
        existing_by_key = {
            suggestion_identity(
                str(row["shared_id"]),
                str(row["op"]),
                row["language"],
                row["property_name"],
                row["detail_key"],
            ): row
            for row in existing
        }
        now_text = _dt_to_text(datetime.now().astimezone())
        inserts: list[Suggestion] = []
        updates: list[tuple[Any, ...]] = []
        refreshed = status_reset = 0

        # A property can flip between "already equal to Uwazi" (a display-only
        # MATCHED row) and a real change (an UPDATE row). Their store identities
        # differ, so without this pairing the merge would delete the matched row
        # and insert a fresh update for the same property: the operator's status
        # on that row would be lost for no reason. Pair them and rewrite the
        # stored row in place instead.
        swaps = matched_swap_pairs(
            [(key, str(row["op"]), row["language"], row["property_name"]) for key, row in existing_by_key.items()],
            [
                (key, suggestion.op, suggestion.language, suggestion.property_name)
                for key, suggestion in incoming_by_key.items()
            ],
        )
        swapped_existing = {old_key for old_key, _incoming_key in swaps}
        swapped_incoming = {incoming_key for _old_key, incoming_key in swaps}

        for old_key, incoming_key in swaps:
            values, meta = _reconciled_values(existing_by_key[old_key], incoming_by_key[incoming_key], now_text)
            updates.append(values)
            refreshed += int(meta["refreshed"])
            status_reset += int(meta["status_reset"])

        for key, suggestion in incoming_by_key.items():
            if key in swapped_incoming:
                continue
            old = existing_by_key.get(key)
            if old is None:
                inserts.append(suggestion)
                continue
            values, meta = _reconciled_values(old, suggestion, now_text)
            updates.append(values)
            refreshed += int(meta["refreshed"])
            status_reset += int(meta["status_reset"])

        removal_ids: list[int] = []
        kept_applied = 0
        for key, old in existing_by_key.items():
            if key in incoming_by_key or key in swapped_existing:
                continue
            if keeps_after_refresh(SuggestionStatus(str(old["status"]))):
                kept_applied += 1
                continue
            if int(old["is_validation"] or 0):
                # Holdout evidence is not the production pass's to retire: a
                # production pass never visits these entities (they are excluded
                # from its reads), so "the script no longer produces this row"
                # means the WRONG pass is reconciling it. The validation pass
                # owns these rows inside its own scope.
                continue
            removal_ids.append(int(old["id"]))

        if updates or removal_ids:
            with self._lock:
                if updates:
                    self._conn.executemany(
                        """
                        UPDATE suggestion
                           SET op = ?, detail_key = ?, entity_title = ?, template_name = ?,
                               proposed_value = ?, current_value = ?, skip_reason = ?, match_state = ?,
                               merge_source_ids = ?, merge_files = ?, status = ?,
                               discard_reason = ?, rejected_values = ?, selected_values = ?, basis = ?,
                               context = ?, source_shared_id = ?, entity_created_ms = ?,
                               entity_modified_ms = ?, is_validation = ?, created_shared_id = ?,
                               reviewed_at = ?
                         WHERE id = ?
                        """,
                        updates,
                    )
                if removal_ids:
                    self._conn.executemany(
                        "DELETE FROM suggestion WHERE id = ?",
                        [(suggestion_id,) for suggestion_id in removal_ids],
                    )
                self._conn.commit()
        if inserts:
            self.add_suggestions(inserts)
        summary = ReconciliationSummary(
            inserted=len(inserts),
            refreshed=refreshed,
            status_reset=status_reset,
            removed=len(removal_ids),
            kept_applied=kept_applied,
        )
        logger.info(
            "table refresh merged run={} scope={}: {}",
            run_id,
            "all" if scope is None else len(scope),
            summary.summary_text(),
        )
        return summary

    def replace_validation_rows(self, run_id: str, suggestions: list[Suggestion]) -> None:
        """Make the run's validation rows exactly ``suggestions`` (one script version).

        The evaluation pass re-runs the script over the SAME frozen entities, so
        its rows refresh by identity. Rows the NEW script no longer produces
        describe a script that no longer exists: they are deleted — but only
        inside the holdout (``is_validation = 1``), so a promoted entity's
        regular rows are never touched.

        ``is_validation`` is forced on every incoming row here: this is the
        validation pass's write path, so it cannot be used to slip work in.
        """
        incoming = [row.model_copy(update={"is_validation": True}) for row in suggestions]
        keep = {
            suggestion_identity(row.shared_id, row.op, row.language, row.property_name, row.detail_key) for row in incoming
        }
        existing = self.query(run_id, SuggestionFilter(is_validation=True, limit=100000))[0]
        stale = [
            row.id
            for row in existing
            if row.id is not None
            and suggestion_identity(row.shared_id, row.op, row.language, row.property_name, row.detail_key) not in keep
        ]
        if stale:
            placeholders = ", ".join("?" for _ in stale)
            self._execute(
                f"DELETE FROM suggestion WHERE id IN ({placeholders}) AND is_validation = 1",
                list(stale),
            )
        if incoming:
            self.add_suggestions(incoming)
        logger.info(
            "validation rows replaced run={}: {} written, {} removed",
            run_id,
            len(incoming),
            len(stale),
        )

    def promote_to_regular(
        self,
        run_id: str,
        shared_id: str,
        *,
        label_property: str | None = None,
        label: Any = None,
    ) -> int:
        """Turn one entity's rows into regular reviewable work.

        TWO kinds of row belong to an entity that left the holdout:

        - its validation rows (``is_validation = 1``), which become PENDING with
          their review columns cleared — the entity just LEFT the holdout, so any
          earlier decision about it is meaningless;
        - its REGULAR rows of the measured property, which become PENDING too.
          They were recorded by the production pass from the live value, so the
          table showed ``validate`` for the entity while its runnable work sat
          under a different row: pressing Run wrote the held-out value back
          (the pre-flight refused it) and the operator saw "nothing to run".
          ``label_property``/``label`` stamp those rows' ``current_value`` with
          the frozen label the score measures, so the promoted row reads exactly
          like the validation row it replaces.

        The set's own bookkeeping (shrinking and version bump) belongs to the
        caller.
        """
        cursor = self._execute(
            """
            UPDATE suggestion
               SET is_validation = 0, status = ?, discard_reason = NULL,
                   rejected_values = NULL, selected_values = NULL, reviewed_at = ?
             WHERE run_id = ? AND shared_id = ? AND is_validation = 1
            """,
            [
                SuggestionStatus.PENDING.value,
                _dt_to_text(datetime.now().astimezone()),
                run_id,
                shared_id,
            ],
        )
        promoted = int(cursor.rowcount)
        if label_property:
            regular = self._execute(
                """
                UPDATE suggestion
                   SET status = ?, is_validation = 0, discard_reason = NULL,
                       rejected_values = NULL, selected_values = NULL, reviewed_at = ?,
                       current_value = ?, match_state = ?
                 WHERE run_id = ? AND shared_id = ? AND is_validation = 0 AND property_name = ?
                """,
                [
                    SuggestionStatus.PENDING.value,
                    _dt_to_text(datetime.now().astimezone()),
                    _json_or_none(label),
                    None,
                    run_id,
                    shared_id,
                    label_property,
                ],
            )
            promoted += int(regular.rowcount)
        logger.info("promoted rows run={} shared_id={}: {}", run_id, shared_id, promoted)
        return promoted

    def mark_validation_rows(
        self,
        run_id: str,
        shared_id: str,
        *,
        label_for_language: Any = None,
    ) -> int:
        """Turn one entity's EXISTING rows into holdout evidence (in place).

        Adding an entity to the validation set used to write only
        ``validation.yaml``: the table kept showing that entity's regular rows,
        so the operation still read ``update`` and its Run was still offered —
        the new sample was invisible until the next scoring pass, and pressing
        "Add to test set" looked like a no-op. There is no second row set to
        build here: the production rows already carry the proposal, so they are
        re-marked as evidence. ``label_for_language(language)`` supplies the
        frozen label each row's ``current_value`` takes, so a validation row
        reads exactly like one the evaluation pass records.
        """
        rows = self._query(
            "SELECT id, language FROM suggestion WHERE run_id = ? AND shared_id = ? AND is_validation = 0",
            [run_id, shared_id],
        )
        touched = 0
        for row in rows:
            label = label_for_language(row["language"]) if label_for_language is not None else None
            cursor = self._execute(
                """
                UPDATE suggestion
                   SET is_validation = 1, status = ?, discard_reason = NULL, reviewed_at = ?,
                       current_value = COALESCE(?, current_value)
                 WHERE id = ?
                """,
                [
                    SuggestionStatus.PENDING.value,
                    _dt_to_text(datetime.now().astimezone()),
                    _json_or_none(label) if label is not None else None,
                    int(row["id"]),
                ],
            )
            touched += int(cursor.rowcount)
        logger.info("rows marked as validation run={} shared_id={}: {}", run_id, shared_id, touched)
        return touched

    def drop_validation_rows(self, run_id: str, shared_id: str) -> int:
        """Delete one entity's validation rows (it left the holdout without promotion)."""
        cursor = self._execute(
            "DELETE FROM suggestion WHERE run_id = ? AND shared_id = ? AND is_validation = 1",
            [run_id, shared_id],
        )
        logger.info("dropped validation rows run={} shared_id={}: {}", run_id, shared_id, cursor.rowcount)
        return int(cursor.rowcount)

    def set_current_values(self, updates: list[tuple[int, Any, bool | None]]) -> None:
        """Refresh rows' current value in place (bulk).

        ``updates`` carries ``(row id, live value, match)``. ``match=None`` is
        the "nothing to compare" case (a removed value / a new one), matching
        the prediction hydration rule.

        Two callers use it, both describing what Uwazi holds NOW:

        - the revert path, with the value its snapshot restored;
        - the apply path, with the value the Run just wrote. Keeping the
          pre-run value made an applied row read "Current —, Suggestion 2025",
          because the before-state is what the write replaced. The column is
          the entity's current value, and both writers put it back in step.
        """
        if not updates:
            return
        with self._lock:
            self._conn.executemany(
                "UPDATE suggestion SET current_value = ?, match_state = ? WHERE id = ?",
                [
                    (_json_or_none(value), None if match is None else (1 if match else 0), row_id)
                    for row_id, value, match in updates
                ],
            )
            self._conn.commit()

    def record_created_ids(self, run_id: str, created: dict[str, str]) -> int:
        """Point a run's CREATE rows at the sharedIds Uwazi minted for them.

        A create's rows hold the ``dry-created-N`` placeholder the recorder
        stamped. After a Run those entities exist, so the table can show their
        real title and link to their page instead of a placeholder that reads
        like a broken id. Returns how many rows were re-pointed.

        ``created`` maps placeholder → real sharedId; a placeholder the Run
        refused is absent and keeps its placeholder (it can be run again).
        """
        if not created:
            return 0
        touched = 0
        for placeholder, real_id in created.items():
            if not real_id:
                continue
            cursor = self._execute(
                "UPDATE suggestion SET created_shared_id = ? WHERE run_id = ? AND shared_id = ?",
                (real_id, run_id, placeholder),
            )
            touched += int(cursor.rowcount or 0)
        logger.info("create rows re-pointed run={} rows={}", run_id, touched)
        return touched

    def created_shared_id_for(self, run_id: str, shared_id: str) -> str | None:
        """The sharedId Uwazi minted for a CREATE row's placeholder (None when unknown).

        A create's rows keep the recorder's ``dry-created-N`` placeholder as
        ``shared_id``; the real id lives in ``created_shared_id`` once a Run
        minted it. The per-row revert needs the REAL id to delete the entity, so
        it resolves it here (an already-real id resolves to itself when the run
        recorded it as created).
        """
        rows = self._query(
            """
            SELECT created_shared_id FROM suggestion
             WHERE run_id = ?
               AND (shared_id = ? OR created_shared_id = ?)
               AND created_shared_id IS NOT NULL
             LIMIT 1
            """,
            (run_id, shared_id, shared_id),
        )
        return str(rows[0]["created_shared_id"]) if rows else None

    def clear_created_ids(self, run_id: str, shared_ids: list[str]) -> int:
        """Forget the minted ids of CREATE rows whose entity was deleted again.

        Called after a per-row revert deletes the entity a Run created: the row
        goes back to being a proposal, so it must not keep linking to a page
        that no longer exists. Returns how many rows changed.
        """
        if not shared_ids:
            return 0
        placeholders = ", ".join("?" for _ in shared_ids)
        cursor = self._execute(
            f"""
            UPDATE suggestion
               SET created_shared_id = NULL
             WHERE run_id = ?
               AND (shared_id IN ({placeholders}) OR created_shared_id IN ({placeholders}))
               AND created_shared_id IS NOT NULL
            """,
            [run_id, *shared_ids, *shared_ids],
        )
        logger.info("cleared minted ids run={} rows={}", run_id, cursor.rowcount)
        return int(cursor.rowcount)

    def set_status(
        self,
        ids: list[int],
        status: SuggestionStatus,
        reason: str | None = None,
    ) -> None:
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, discard_reason = ?, reviewed_at = ?
             WHERE id IN ({placeholders})
            """,
            [
                status.value,
                reason,
                _dt_to_text(datetime.now().astimezone()),
                *ids,
            ],
        )

    def set_rejected_values(
        self,
        row_id: int,
        rejected: list[str],
        status: SuggestionStatus | None = None,
        reason: str | None = None,
    ) -> None:
        """Persist one row's rejected multiselect labels (and its derived status, when given)."""
        self._execute(
            """
            UPDATE suggestion
               SET rejected_values = ?, status = COALESCE(?, status), discard_reason = ?,
                   reviewed_at = ?
             WHERE id = ?
            """,
            [
                _json_or_none(rejected) if rejected else None,
                None if status is None else status.value,
                reason,
                _dt_to_text(datetime.now().astimezone()),
                row_id,
            ],
        )

    def set_selected_values(
        self,
        row_id: int,
        selected: list[str] | None,
        status: SuggestionStatus | None = None,
        reason: str | None = None,
    ) -> None:
        """Persist one multiselect row's explicit selection; clears the proposal rejections."""
        self._execute(
            """
            UPDATE suggestion
               SET selected_values = ?, rejected_values = NULL, status = COALESCE(?, status),
                   discard_reason = ?, reviewed_at = ?
             WHERE id = ?
            """,
            [
                _json_or_none(selected) if selected is not None else None,
                None if status is None else status.value,
                reason,
                _dt_to_text(datetime.now().astimezone()),
                row_id,
            ],
        )

    def set_status_by_filter(
        self,
        run_id: str,
        f: SuggestionFilter,
        status: SuggestionStatus,
        reason: str | None = None,
    ) -> int:
        where, params = build_where(f, run_id)
        cursor = self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, discard_reason = ?, reviewed_at = ?
             WHERE {where}
            """,
            [status.value, reason, _dt_to_text(datetime.now().astimezone()), *params],
        )
        logger.info("bulk status update: {} row(s) -> {}", cursor.rowcount, status.value)
        return int(cursor.rowcount)

    def reset_statuses(self, run_id: str, ids: list[int]) -> None:
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        now = _dt_to_text(datetime.now().astimezone())
        self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, discard_reason = NULL, reviewed_at = ?,
                   rejected_values = CASE WHEN discard_reason = ? THEN NULL ELSE rejected_values END,
                   selected_values = CASE WHEN discard_reason = ? THEN NULL ELSE selected_values END
             WHERE id IN ({placeholders}) AND status = ?
            """,
            [
                SuggestionStatus.PENDING.value,
                now,
                ALL_VALUES_REJECTED_REASON,
                ALL_VALUES_REJECTED_REASON,
                *ids,
                SuggestionStatus.DISCARDED.value,
            ],
        )

    def discard_by_filter(
        self,
        run_id: str,
        f: SuggestionFilter,
        reason: str | None = None,
    ) -> int:
        """Mark the filter's rows DISCARDED (the ones not written yet); return the count.

        One statement, so the bulk Discard over a whole selection costs a single
        UPDATE rather than a Python loop over ids. The APPLIED rows are left
        alone on purpose: they are already in Uwazi, and a discard says what
        must NOT be executed — un-writing is the revert's job. Flipping them
        would also hide them from the run's revert, which finds its rows by
        that status.
        """
        where, params = build_where(f, run_id)
        cursor = self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, discard_reason = ?, reviewed_at = ?
             WHERE {where} AND status != ?
            """,
            [
                SuggestionStatus.DISCARDED.value,
                reason,
                _dt_to_text(datetime.now().astimezone()),
                *params,
                SuggestionStatus.APPLIED.value,
            ],
        )
        logger.info("discarded {} suggestion row(s) for run={}", cursor.rowcount, run_id)
        return int(cursor.rowcount)

    def restore_by_filter(self, run_id: str, f: SuggestionFilter) -> int:
        """Return the filter's DISCARDED rows to PENDING (undo a discard); return the count.

        The counterpart of :meth:`discard_by_filter`: an operation the operator
        marked as discarded goes back to the review queue. Rows in any other
        status keep theirs, so an undo never resurrects an applied write.
        """
        where, params = build_where(f, run_id)
        cursor = self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, discard_reason = NULL, reviewed_at = ?,
                   rejected_values = CASE WHEN discard_reason = ? THEN NULL ELSE rejected_values END,
                   selected_values = CASE WHEN discard_reason = ? THEN NULL ELSE selected_values END
             WHERE {where} AND status = ?
            """,
            [
                SuggestionStatus.PENDING.value,
                _dt_to_text(datetime.now().astimezone()),
                ALL_VALUES_REJECTED_REASON,
                ALL_VALUES_REJECTED_REASON,
                *params,
                SuggestionStatus.DISCARDED.value,
            ],
        )
        logger.info("restored {} discarded suggestion row(s) for run={}", cursor.rowcount, run_id)
        return int(cursor.rowcount)

    def mark_applied_reverted(self, run_id: str) -> int:
        """Mark the run's APPLIED rows REVERTED after a revert; return the count.

        A revert undid exactly what those rows wrote, so they are runnable again
        and the review table says so instead of leaving them reading "applied".
        EVERY row of the run is marked: one revert undoes the run's whole
        accumulated manifest, across passes. Only
        APPLIED rows move — PENDING/DISCARDED rows were never written,
        and already-REVERTED rows stay REVERTED (idempotent across a repeat).
        """
        cursor = self._execute(
            """
            UPDATE suggestion
               SET status = ?, reviewed_at = ?
             WHERE run_id = ? AND status = ?
            """,
            [
                SuggestionStatus.REVERTED.value,
                _dt_to_text(datetime.now().astimezone()),
                run_id,
                SuggestionStatus.APPLIED.value,
            ],
        )
        logger.info("reverted {} applied suggestion row(s) for run={}", cursor.rowcount, run_id)
        return int(cursor.rowcount)

    def mark_applied_reverted_for(self, run_id: str, shared_ids: list[str]) -> int:
        """Mark APPLIED rows REVERTED for exactly these sharedIds; return the count.

        One per-entity restore rolled back EVERY language row of the entity, so
        all its APPLIED rows move — across languages. A CREATE row names its
        placeholder (``dry-created-N``) while ``created_shared_id`` holds the
        id a Run minted, so a row is matched by EITHER id: deleting the created
        entity must move the rows that recorded it. No sharedIds (an empty
        list) moves nothing.
        """
        if not shared_ids:
            return 0
        placeholders = ", ".join("?" for _ in shared_ids)
        cursor = self._execute(
            f"""
            UPDATE suggestion
               SET status = ?, reviewed_at = ?
             WHERE run_id = ? AND status = ?
               AND (shared_id IN ({placeholders}) OR created_shared_id IN ({placeholders}))
            """,
            [
                SuggestionStatus.REVERTED.value,
                _dt_to_text(datetime.now().astimezone()),
                run_id,
                SuggestionStatus.APPLIED.value,
                *shared_ids,
                *shared_ids,
            ],
        )
        logger.info("reverted {} applied row(s) for {} of run={}", cursor.rowcount, shared_ids, run_id)
        return int(cursor.rowcount)

    def delete_run(self, run_id: str) -> None:
        self._execute("DELETE FROM suggestion WHERE run_id = ?", (run_id,))
        self._execute("DELETE FROM prediction_pass WHERE run_id = ?", (run_id,))
        self._execute("DELETE FROM drift_baseline WHERE run_id = ?", (run_id,))
        self._execute("DELETE FROM drift_state WHERE run_id = ?", (run_id,))

    def rename_run(self, old_id: str, new_id: str) -> None:
        """Re-key every row of ``old_id`` to ``new_id`` (see the port's contract).

        The backup store renames the run's folder; the review table, the pass and
        drift rows live in this shared database and are keyed by ``run_id``.
        Renaming only the folder left the new run's review page empty and the old
        id's rows orphaned. All four tables move together inside one locked
        transaction, so a crash cannot leave half the run on each id.
        """
        if old_id == new_id:
            return
        with self._lock:
            try:
                for table in ("suggestion", "prediction_pass", "drift_baseline", "drift_state"):
                    self._conn.execute(f"UPDATE {table} SET run_id = ? WHERE run_id = ?", (new_id, old_id))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        logger.info("renamed suggestion-store rows run={} -> {}", old_id, new_id)
