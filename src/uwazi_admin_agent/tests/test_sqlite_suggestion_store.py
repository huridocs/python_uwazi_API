"""Isolated unit tests for the SQLite suggestion store + filter predicate (per AGENTS.md).

Real database on a ``tmp_path`` (local, offline, deterministic), real domain
models, plain assertions. No mocks, no monkeypatching, no network.
"""

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from uwazi_admin_agent.adapters.sqlite_suggestion_store import (
    SqliteSuggestionStore,
    build_where,
    latest_review_activity,
    operation_order_by,
)
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice, LlmUsage
from uwazi_admin_agent.domain.select_values import ALL_VALUES_REJECTED_REASON
from uwazi_admin_agent.domain.suggestion import (
    PredictionAttemptStatus,
    PredictionPass,
    Suggestion,
    SuggestionFilter,
    SuggestionStatus,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PRICE = LlmPrice(model="m", input_per_mtok=0.14, output_per_mtok=0.55)


def _budget() -> LlmBudget:
    return LlmBudget(max_cost=100.0, max_requests=100, price=PRICE)


@pytest.fixture()
def store(tmp_path) -> SqliteSuggestionStore:
    db = SqliteSuggestionStore(tmp_path / "suggestions.db")
    yield db
    db.close()


def _suggestion(
    *,
    shared_id: str = "s1",
    language: str | None = None,
    op: str = "update",
    property_name: str | None = "excerpt",
    status: SuggestionStatus = SuggestionStatus.PENDING,
    match: bool | None = True,
    title: str = "Title",
    run_id: str = "run1",
    proposed: object = "v",
    basis: list[str] | None = None,
    context: str | None = None,
    source_shared_id: str | None = None,
) -> Suggestion:
    return Suggestion(
        run_id=run_id,
        shared_id=shared_id,
        language=language,
        entity_title=title,
        op=op,  # type: ignore[arg-type]
        property_name=property_name,
        proposed_value=proposed,
        current_value="v",
        match=match,
        status=status,
        basis=basis or [],
        context=context,
        source_shared_id=source_shared_id,
        created_at=NOW,
    )


# --- build_where -------------------------------------------------------------


def test_build_where_always_scopes_to_run() -> None:
    sql, params = build_where(SuggestionFilter(), "run1")
    assert sql == "run_id = ?"
    assert params == ["run1"]


def test_build_where_appends_only_set_predicates() -> None:
    sql, params = build_where(
        SuggestionFilter(
            status=[SuggestionStatus.PENDING], op=["update"], property_name="excerpt", match="mismatch", text="foo"
        ),
        "run1",
    )
    assert params == ["run1", "pending", "update", "excerpt", 0, "%foo%", "%foo%"]
    assert "status IN (?)" in sql
    assert "op IN (?)" in sql
    assert "property_name = ?" in sql
    assert "match_state = ?" in sql
    assert "LIKE ?" in sql


def test_build_where_status_selection_uses_an_in_list() -> None:
    sql, params = build_where(SuggestionFilter(status=[SuggestionStatus.PENDING, SuggestionStatus.REVERTED]), "run1")
    assert sql.endswith("status IN (?, ?)")
    assert params == ["run1", "pending", "reverted"]


def test_build_where_the_validate_op_selects_the_holdout_rows() -> None:
    """The Operation filter's "validate" value is the run's holdout evidence."""
    sql, params = build_where(SuggestionFilter(op=["validate"]), "run1")
    assert "is_validation = 1" in sql
    assert params == ["run1"]


def test_build_where_a_regular_op_never_returns_validation_rows() -> None:
    sql, params = build_where(SuggestionFilter(op=["update", "validate"]), "run1")
    assert "is_validation = 0 AND op IN (?)" in sql
    assert params == ["run1", "update"]


def test_build_where_never_inlines_filter_values() -> None:
    """A filter value with SQL syntax stays a bound parameter (no injection)."""
    sql, params = build_where(SuggestionFilter(text="x'; DROP TABLE suggestion; --"), "run1")
    assert "DROP TABLE" not in sql
    assert any("x'; DROP TABLE suggestion; --" in str(value) for value in params)


def test_build_where_omits_limit_and_offset() -> None:
    sql, _ = build_where(SuggestionFilter(limit=5, offset=100), "run1")
    assert "LIMIT" not in sql.upper()
    assert "OFFSET" not in sql.upper()


# --- the run's prediction pass -----------------------------------------------


def test_pass_round_trip(store: SqliteSuggestionStore) -> None:
    pass_row = PredictionPass(
        run_id="run1",
        status=PredictionAttemptStatus.RUNNING,
        budget=_budget(),
        spent=LlmUsage(requests=3, input_tokens=100, output_tokens=50),
        entities_total=42,
        entities_done=7,
        entity_scope=["a", "b"],
        created_at=NOW,
    )
    store.save_pass(pass_row)
    loaded = store.get_pass("run1")
    assert loaded is not None
    assert loaded.status == PredictionAttemptStatus.RUNNING
    assert loaded.budget == _budget()
    assert loaded.spent == LlmUsage(requests=3, input_tokens=100, output_tokens=50)
    assert (loaded.entities_total, loaded.entities_done) == (42, 7)
    assert loaded.entity_scope == ["a", "b"]
    assert loaded.created_at == NOW


def test_whole_instance_pass_has_none_scope(store: SqliteSuggestionStore) -> None:
    store.save_pass(PredictionPass(run_id="run1", budget=_budget(), entity_scope=None))
    loaded = store.get_pass("run1")
    assert loaded is not None and loaded.entity_scope is None


def test_save_pass_overwrites_progress_and_terminal_state(store: SqliteSuggestionStore) -> None:
    store.save_pass(PredictionPass(run_id="run1", budget=_budget(), entities_total=10))
    store.save_pass(
        PredictionPass(
            run_id="run1",
            status=PredictionAttemptStatus.ABORTED,
            budget=_budget(),
            spent=LlmUsage(requests=11),
            entities_total=10,
            entities_done=10,
            error="budget exceeded",
            finished_at=NOW,
        )
    )
    loaded = store.get_pass("run1")
    assert loaded is not None
    assert loaded.status == PredictionAttemptStatus.ABORTED
    assert loaded.entities_done == 10
    assert loaded.error == "budget exceeded"
    assert loaded.finished_at == NOW


def test_get_pass_returns_the_runs_single_row(store: SqliteSuggestionStore) -> None:
    store.save_pass(PredictionPass(run_id="run1", budget=_budget()))
    store.save_pass(PredictionPass(run_id="other", budget=_budget()))
    assert store.get_pass("run1") is not None
    assert store.get_pass("missing") is None


# --- suggestions: upsert + query ---------------------------------------------


def test_add_suggestions_is_idempotent_on_the_identity(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(proposed="first")])
    store.add_suggestions([_suggestion(proposed="second")])
    rows, total = store.query("run1", SuggestionFilter())
    assert total == 1
    assert rows[0].proposed_value == "second"


def test_a_different_property_is_a_different_row(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(property_name="a"), _suggestion(property_name="b")])
    _rows, total = store.query("run1", SuggestionFilter())
    assert total == 2


def test_a_different_run_is_a_different_row(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(run_id="run1"), _suggestion(run_id="run2")])
    _rows, total = store.query("run1", SuggestionFilter())
    assert total == 1
    _rows, total2 = store.query("run2", SuggestionFilter())
    assert total2 == 1


def test_upsert_preserves_operator_review_state(store: SqliteSuggestionStore) -> None:
    """A re-run refreshes the proposal but must not un-discard a decision."""
    store.add_suggestions([_suggestion(proposed="v1")])
    rows, _ = store.query("run1", SuggestionFilter())
    store.set_status([1], SuggestionStatus.DISCARDED, reason="wrong")
    store.add_suggestions([_suggestion(proposed="v2")])
    refreshed = store.query("run1", SuggestionFilter())[0]
    assert refreshed[0].proposed_value == "v2"  # proposal refreshed
    assert refreshed[0].status == SuggestionStatus.DISCARDED  # decision preserved
    assert refreshed[0].discard_reason == "wrong"
    assert rows[0].status == SuggestionStatus.PENDING


def test_query_paginates_with_a_full_filter_total(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(shared_id=f"s{n:03d}") for n in range(60)])
    first, total = store.query("run1", SuggestionFilter(limit=25, offset=0))
    second, _ = store.query("run1", SuggestionFilter(limit=25, offset=25))
    last, _ = store.query("run1", SuggestionFilter(limit=25, offset=50))
    assert total == 60
    assert [len(first), len(second), len(last)] == [25, 25, 10]
    assert first[0].shared_id == "s000"
    assert second[0].shared_id == "s025"
    assert last[-1].shared_id == "s059"


def test_query_filters_by_status_op_property_match_and_text(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="a1", property_name="x", match=True, title="Alpha"),
            _suggestion(shared_id="a2", property_name="x", match=False, title="Beta"),
            _suggestion(shared_id="a3", property_name="y", match=None, title="Gamma"),
            _suggestion(shared_id="a4", op="delete", property_name=None, match=None, title="Delta"),
        ]
    )
    assert store.query("run1", SuggestionFilter(property_name="x"))[1] == 2
    assert store.query("run1", SuggestionFilter(match="mismatch"))[1] == 1
    assert store.query("run1", SuggestionFilter(match="exact"))[1] == 1
    assert store.query("run1", SuggestionFilter(match="new"))[1] == 2  # a3 + a4 (NULL match_state)
    assert store.query("run1", SuggestionFilter(op=["delete"]))[1] == 1
    assert store.query("run1", SuggestionFilter(text="beta"))[1] == 1  # title LIKE, case-insensitive
    assert store.query("run1", SuggestionFilter(text="a4"))[1] == 1  # shared_id LIKE


def test_query_reports_rows_with_match_verdicts(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(match=False), _suggestion(shared_id="s2", property_name="z", match=None)])
    rows, _ = store.query("run1", SuggestionFilter())
    verdicts = {row.shared_id + str(row.property_name): row.match for row in rows}
    assert verdicts == {"s1excerpt": False, "s2z": None}


# --- operations: modified column + sorting -----------------------------------


def test_operation_order_by_whitelists_the_sort_and_ties_on_first_id() -> None:
    assert operation_order_by("modified", True) == "modified_sort IS NULL, modified_sort DESC, first_id ASC"
    assert operation_order_by("title", False) == "title_sort ASC, first_id ASC"
    assert operation_order_by("unknown", False) == "first_id ASC"
    assert operation_order_by("recorded", True) == "first_id DESC"


def test_latest_review_activity_counts_only_operator_actions() -> None:
    """The Modified column shows when someone ACTED, never when a row was recorded."""
    reviewed = _suggestion().model_copy(
        update={
            "created_at": datetime(2026, 1, 1, 9, tzinfo=timezone.utc),
            "reviewed_at": datetime(2026, 1, 1, 11, tzinfo=timezone.utc),
        }
    )
    unreviewed = _suggestion().model_copy(update={"created_at": datetime(2026, 1, 1, 12, tzinfo=timezone.utc)})

    assert latest_review_activity([reviewed, unreviewed]) == reviewed.reviewed_at
    assert latest_review_activity([reviewed]) == reviewed.reviewed_at
    assert latest_review_activity([unreviewed]) is None
    assert latest_review_activity([]) is None


def test_operations_orders_by_modified_newest_first(store: SqliteSuggestionStore) -> None:
    older = _suggestion(shared_id="older").model_copy(
        update={"created_at": datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)}
    )
    newer = _suggestion(shared_id="newer").model_copy(
        update={"created_at": datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)}
    )
    reviewed = _suggestion(shared_id="reviewed").model_copy(
        update={
            "created_at": datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
            "reviewed_at": datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        }
    )
    store.add_suggestions([older, newer, reviewed])

    newest, total = store.operations("run1", SuggestionFilter(sort_by="modified", sort_desc=True))
    oldest, _ = store.operations("run1", SuggestionFilter(sort_by="modified", sort_desc=False))

    assert total == 3
    assert [row.shared_id for row in newest] == ["reviewed", "newer", "older"]
    assert [row.shared_id for row in oldest] == ["older", "newer", "reviewed"]
    assert newest[0].modified_at == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def test_operations_orders_by_title_over_the_whole_set(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="b", title="Beta"),
            _suggestion(shared_id="a", title="Alpha"),
        ]
    )

    rows, _ = store.operations("run1", SuggestionFilter(sort_by="title", sort_desc=False))

    assert [row.shared_id for row in rows] == ["a", "b"]


def test_operations_status_sort_groups_by_the_badge_words(store: SqliteSuggestionStore) -> None:
    """The Status column sorts the words the operator READS, not the raw status.

    Holdout evidence and display-only outcomes are stored as ordinary rows
    (``pending`` or their own op), but the table shows "validation", "info",
    "matched" and "not processed" for them. Bucketing by the raw status lumps
    them into "pending", so a Status click re-ordered exactly the rows the
    operator watches in an arbitrary way — the words on the badge must be the
    sort. Ascending is the lifecycle: work remaining, outcomes, evidence,
    display-only noise; a group's tie-break stays the recorded order.
    """
    holdout_a = _suggestion(shared_id="holdout-a", match=None, proposed=None).model_copy(update={"is_validation": True})
    holdout_b = _suggestion(shared_id="holdout-a", language="es", match=None, proposed=None).model_copy(
        update={"is_validation": True}
    )
    store.add_suggestions(
        [
            _suggestion(shared_id="discarded", status=SuggestionStatus.DISCARDED),
            _suggestion(shared_id="applied", status=SuggestionStatus.APPLIED),
            holdout_a,
            holdout_b,
            _suggestion(shared_id="info", op="info", match=None, proposed=None),
            _suggestion(shared_id="matched", op="matched", match=True),
            _suggestion(shared_id="pending"),
        ]
    )

    rows, total = store.operations("run1", SuggestionFilter(sort_by="status"))

    assert total == 6  # holdout-a's two language rows are ONE operation
    # pending work first, then applied/discarded outcomes, then validation,
    # then the display-only words; within a word, recorded (id) order.
    assert [row.shared_id for row in rows] == [
        "pending",
        "applied",
        "discarded",
        "holdout-a",
        "matched",
        "info",
    ]

    lowered, _total = store.operations("run1", SuggestionFilter(sort_by="status", sort_desc=True))

    assert [row.shared_id for row in lowered] == list(reversed([row.shared_id for row in rows]))


def test_get_entity_returns_only_that_entity(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", property_name="a"),
            _suggestion(shared_id="s1", property_name="b"),
            _suggestion(shared_id="s2", property_name="a"),
        ]
    )
    rows = store.get_entity("run1", "s1")
    assert [r.property_name for r in rows] == ["a", "b"]


# --- status transitions ------------------------------------------------------


def test_set_status_marks_selected_rows_only(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(shared_id="s1"), _suggestion(shared_id="s2")])
    rows, _ = store.query("run1", SuggestionFilter())
    store.set_status([rows[0].id or 1], SuggestionStatus.PENDING)  # type: ignore[attr-defined]
    after = store.query("run1", SuggestionFilter())[0]
    assert after[0].status == SuggestionStatus.PENDING
    assert after[0].reviewed_at is not None
    assert after[1].status == SuggestionStatus.PENDING


def test_set_status_records_the_status_and_its_reason(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion()])
    store.set_status([1], SuggestionStatus.DISCARDED, reason="not applicable")
    row = store.query("run1", SuggestionFilter())[0][0]
    assert row.status == SuggestionStatus.DISCARDED
    assert row.discard_reason == "not applicable"


def test_set_status_by_filter_returns_the_affected_count(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(shared_id=f"s{n}") for n in range(5)])
    affected = store.set_status_by_filter("run1", SuggestionFilter(), SuggestionStatus.DISCARDED, "no")
    assert affected == 5
    assert store.counts("run1")["discarded"] == 5


def test_set_status_by_filter_honors_the_filter(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="a", property_name="x", match=False),
            _suggestion(shared_id="b", property_name="y", match=True),
        ]
    )
    affected = store.set_status_by_filter("run1", SuggestionFilter(match="mismatch"), SuggestionStatus.DISCARDED, "mismatch")
    assert affected == 1
    counts = store.counts("run1")
    assert counts["discarded"] == 1
    assert counts["pending"] == 1
    discarded = store.query("run1", SuggestionFilter(status=[SuggestionStatus.DISCARDED]))[0]
    assert discarded[0].discard_reason == "mismatch"


def test_reset_statuses_undoes_discard_only(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(shared_id="a"), _suggestion(shared_id="b")])
    first_rows, _ = store.query("run1", SuggestionFilter())
    store.set_status([first_rows[0].id or 1], SuggestionStatus.DISCARDED, reason="x")  # type: ignore[attr-defined]
    store.set_status([first_rows[1].id or 2], SuggestionStatus.PENDING)  # type: ignore[attr-defined]
    store.reset_statuses("run1", [first_rows[0].id or 1, first_rows[1].id or 2])  # type: ignore[attr-defined]
    after = store.query("run1", SuggestionFilter())[0]
    assert after[0].status == SuggestionStatus.PENDING
    assert after[0].discard_reason is None
    assert after[1].status == SuggestionStatus.PENDING  # accept is not undone here


# --- projections -------------------------------------------------------------


def test_property_names_are_distinct_and_sorted(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(property_name="zebra"),
            _suggestion(shared_id="s2", property_name="alpha"),
            _suggestion(shared_id="s3", property_name="alpha"),
            _suggestion(shared_id="s4", op="delete", property_name=None),
        ]
    )
    assert store.property_names("run1") == ["alpha", "zebra"]


def test_op_status_counts_group_the_run_rows(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update"),
            _suggestion(shared_id="s2", op="update"),
            _suggestion(shared_id="s3", op="delete", property_name=None),
            _suggestion(shared_id="s4", op="update", status=SuggestionStatus.DISCARDED),
        ]
    )
    counts = store.op_status_counts("run1")
    assert counts["op"] == {"update": 3, "delete": 1}
    assert counts["status"] == {"pending": 3, "discarded": 1}
    # Another run's rows never leak into this run's option counts.
    empty = store.op_status_counts("run2")
    assert empty["op"] == {} and empty["status"] == {}


def test_shared_ids_projection_honors_the_filter_and_ignores_paging(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(shared_id=f"s{n}", property_name="x") for n in range(60)])
    ids = store.shared_ids("run1", SuggestionFilter(match="mismatch"))
    assert ids == []  # none mismatched
    only_three = store.shared_ids("run1", SuggestionFilter(limit=3, offset=0))
    assert len(only_three) == 60  # paging is ignored: this is a projection


def test_selection_rows_runnable_only_excludes_non_runnable_statuses(store: SqliteSuggestionStore) -> None:
    """Whole-result selection may only include parts a Run can still write."""
    store.add_suggestions(
        [
            _suggestion(shared_id="pending", status=SuggestionStatus.PENDING),
            _suggestion(shared_id="reverted", status=SuggestionStatus.REVERTED),
            _suggestion(shared_id="applied", status=SuggestionStatus.APPLIED),
            _suggestion(shared_id="discarded", status=SuggestionStatus.DISCARDED),
            _suggestion(shared_id="info", op="info", property_name=None),
        ]
    )

    every = store.selection_rows("run1", SuggestionFilter())
    runnable = store.selection_rows("run1", SuggestionFilter(), runnable_only=True)

    assert {ref[1] for ref in every} == {
        "pending",
        "reverted",
        "applied",
        "discarded",
    }
    assert {ref[1] for ref in runnable} == {"pending", "reverted"}


def test_selection_rows_runnable_only_skips_a_reverted_recreating_op(store: SqliteSuggestionStore) -> None:
    """A reverted delete/merge names an old sharedId its undo re-created."""
    store.add_suggestions(
        [
            _suggestion(shared_id="update-reverted", status=SuggestionStatus.REVERTED),
            _suggestion(
                shared_id="delete-reverted",
                op="delete",
                property_name=None,
                status=SuggestionStatus.REVERTED,
            ),
            _suggestion(
                shared_id="merge-reverted",
                op="update_and_delete",
                property_name=None,
                status=SuggestionStatus.REVERTED,
            ),
            _suggestion(shared_id="delete-pending", op="delete", property_name=None),
        ]
    )

    runnable = store.selection_rows("run1", SuggestionFilter(), runnable_only=True)

    assert {ref[1] for ref in runnable} == {"update-reverted", "delete-pending"}


def test_sync_removes_a_reverted_delete_and_inserts_the_recreated_entity(store: SqliteSuggestionStore) -> None:
    """A recreated entity arrives under its NEW sharedId; the old row is deleted."""
    old = _suggestion(
        shared_id="OLD",
        op="delete",
        property_name=None,
        status=SuggestionStatus.REVERTED,
    )
    store.add_suggestions([old])

    store.reconcile_suggestions(
        "run1",
        [_suggestion(shared_id="NEW", op="delete", property_name=None)],
    )

    rows = store.query("run1", SuggestionFilter())[0]
    assert {(row.shared_id, row.status) for row in rows} == {("NEW", SuggestionStatus.PENDING)}


def test_sync_returns_a_reverted_merge_to_pending_with_fresh_sources(store: SqliteSuggestionStore) -> None:
    """Syncing re-reads a reverted merge from Uwazi, so it may run again."""
    old = _suggestion(
        shared_id="T",
        op="update_and_delete",
        property_name="a",
        proposed="same",
        status=SuggestionStatus.REVERTED,
    ).model_copy(update={"merge_source_ids": ["OLD-SOURCE"]})
    store.add_suggestions([old])

    store.reconcile_suggestions(
        "run1",
        [
            _suggestion(shared_id="T", op="update_and_delete", property_name="a", proposed="same").model_copy(
                update={"merge_source_ids": ["NEW-SOURCE"]}
            )
        ],
    )

    row = store.get_entity("run1", "T")[0]
    assert row.status is SuggestionStatus.PENDING
    assert row.merge_source_ids == ["NEW-SOURCE"]


def test_shared_ids_filters_by_property(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="a", property_name="x"),
            _suggestion(shared_id="b", property_name="y"),
            _suggestion(shared_id="c", property_name="x"),
        ]
    )
    assert store.shared_ids("run1", SuggestionFilter(property_name="x")) == ["a", "c"]


def test_counts_groups_by_status_and_match(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="a", match=True),
            _suggestion(shared_id="b", match=False),
            _suggestion(shared_id="c", match=None),
            _suggestion(shared_id="d", op="delete", property_name=None, match=None),
        ]
    )
    rows, _ = store.query("run1", SuggestionFilter())
    store.set_status([rows[0].id or 1], SuggestionStatus.PENDING)  # type: ignore[attr-defined]
    store.set_status([rows[1].id or 2], SuggestionStatus.DISCARDED)  # type: ignore[attr-defined]
    counts = store.counts("run1")
    assert counts["total"] == 4
    assert counts["discarded"] == 1
    assert counts["pending"] == 3
    assert counts["match_exact"] == 1
    assert counts["match_mismatch"] == 1
    assert counts["match_new"] == 2


def test_counts_on_an_empty_set(store: SqliteSuggestionStore) -> None:
    counts = store.counts("run1")
    assert counts["total"] == 0
    assert counts["pending"] == 0


def test_counts_report_entities_not_property_rows(store: SqliteSuggestionStore) -> None:
    """The cards must agree with the table below them, which holds one row per entity.

    One entity with 17 property rows is ONE entity: counting rows made the header
    read "Total 17" above a table showing a single entity.
    """
    store.add_suggestions(
        [_suggestion(shared_id="dry-created-0", property_name=f"p{n}") for n in range(17)]
        + [_suggestion(shared_id="s2", property_name="p0")]
    )
    counts = store.counts("run1")
    assert counts["total"] == 2
    assert counts["pending"] == 2


def test_counts_count_an_entity_once_per_status(store: SqliteSuggestionStore) -> None:
    """Many rows in one status are one entity in that status."""
    store.add_suggestions([_suggestion(shared_id="a", property_name=f"p{n}") for n in range(17)])
    store.set_status_by_filter("run1", SuggestionFilter(), SuggestionStatus.DISCARDED, "no")
    counts = store.counts("run1")
    assert counts["discarded"] == 1
    assert counts["pending"] == 0
    assert counts["total"] == 1


def test_counts_treat_languages_as_separate_entities(store: SqliteSuggestionStore) -> None:
    """A translation task is one entity PER LANGUAGE — the table's row identity."""
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", language="en"),
            _suggestion(shared_id="s1", language="es"),
            _suggestion(shared_id="s1", language=None),  # the language-independent group
        ]
    )
    counts = store.counts("run1")
    assert counts["total"] == 3
    assert counts["pending"] == 3


def test_counts_report_a_group_in_each_status_it_spans(store: SqliteSuggestionStore) -> None:
    """Accepting one property of an entity leaves the group in BOTH cards.

    This is what picking that status in the filter dropdown shows, so a card and
    the table under it always agree.
    """
    store.add_suggestions(
        [
            _suggestion(shared_id="a", property_name="kept"),
            _suggestion(shared_id="a", property_name="taken"),
        ]
    )
    page, _ = store.query("run1", SuggestionFilter())
    store.set_status([page[1].id or 0], SuggestionStatus.DISCARDED)  # type: ignore[attr-defined]
    counts = store.counts("run1")
    assert counts["total"] == 1
    assert counts["pending"] == 1
    assert counts["discarded"] == 1


# --- deletion ----------------------------------------------------------------


def test_delete_run_removes_suggestions_and_the_pass_row(store: SqliteSuggestionStore) -> None:
    store.save_pass(PredictionPass(run_id="run1", budget=_budget()))
    store.add_suggestions([_suggestion(run_id="run1"), _suggestion(run_id="run2")])
    store.delete_run("run1")
    assert store.query("run1", SuggestionFilter())[1] == 0
    assert store.get_pass("run1") is None
    assert store.query("run2", SuggestionFilter())[1] == 1


# --- legacy migration ---------------------------------------------------------


# The suggestion table as an older build created it: no ``template_name``, no
# ``language``. Written out literally here so the migration is exercised against
# the real historical shape (not a current-schema table with columns dropped).
_LEGACY_SCHEMA = """
CREATE TABLE suggestion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    shared_id TEXT NOT NULL,
    entity_title TEXT NOT NULL DEFAULT '',
    op TEXT NOT NULL,
    property_name TEXT,
    proposed_value TEXT,
    current_value TEXT,
    match_state INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    discard_reason TEXT,
    reviewed_at TEXT,
    created_at TEXT
);

CREATE UNIQUE INDEX suggestion_identity
    ON suggestion (run_id, attempt, shared_id, op, ifnull(property_name, ''));
"""


def _legacy_db(path) -> None:
    """Build a pre-``language`` database holding one suggestion row."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO suggestion (run_id, attempt, shared_id, op, property_name, proposed_value) "
            "VALUES ('run1', 1, 's1', 'update', 'title', '\"v\"')"
        )
        conn.commit()
    finally:
        conn.close()


def test_store_opens_a_legacy_database_and_adds_the_missing_columns(tmp_path) -> None:
    """A pre-``language`` database migrates on construction instead of failing.

    The indexes name the migrated columns, so they must be created after the
    ALTERs: the reverse order aborts with "no such column: language", which took
    the whole runtime (and with it the wizard's validation step) down.
    """
    path = tmp_path / "legacy.db"
    _legacy_db(path)

    store = SqliteSuggestionStore(path)
    try:
        columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(suggestion)")}  # noqa: SLF001
        assert {"template_name", "language", "selected_values", "basis", "context"} <= columns
        indexes = {
            row["name"]
            for row in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")  # noqa: SLF001
        }
        assert {"suggestion_identity", "suggestion_review", "suggestion_entity_language"} <= indexes
        # The legacy row survives, and reads NULL for both added columns — which
        # is exactly the language-independent group the grouped queries expect.
        rows, total = store.query("run1", SuggestionFilter())
        assert total == 1
        assert rows[0].shared_id == "s1"
        assert rows[0].language is None
        assert rows[0].template_name is None
    finally:
        store.close()


def test_the_attempt_migration_keeps_only_the_newest_attempt_per_run(tmp_path) -> None:
    """A pre-attempt-removal database becomes ONE live table per run.

    The old shape kept one row set per attempt; the live table is the newest
    attempt's rows, and the older ones are dropped. The ``attempt`` column and
    the ``prediction_attempt`` table are gone afterwards.
    """
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO suggestion (run_id, attempt, shared_id, op, property_name, proposed_value) "
            "VALUES ('run1', 1, 'old', 'update', 'title', '\"v\"')"
        )
        conn.execute(
            "INSERT INTO suggestion (run_id, attempt, shared_id, op, property_name, proposed_value) "
            "VALUES ('run1', 2, 'new', 'update', 'title', '\"v\"')"
        )
        conn.execute(
            "CREATE TABLE prediction_attempt ("
            "run_id TEXT NOT NULL, attempt INTEGER NOT NULL, status TEXT NOT NULL, "
            "budget TEXT NOT NULL, spent TEXT NOT NULL, entities_total INTEGER NOT NULL DEFAULT 0, "
            "entities_done INTEGER NOT NULL DEFAULT 0, entity_scope TEXT, error TEXT, "
            "created_at TEXT, finished_at TEXT, PRIMARY KEY (run_id, attempt))"
        )
        conn.execute(
            "INSERT INTO prediction_attempt (run_id, attempt, status, budget, spent) VALUES ('run1', 1, 'completed', ?, ?)",
            (json.dumps(_budget().model_dump(mode="json")), json.dumps(LlmUsage().model_dump(mode="json"))),
        )
        conn.execute(
            "INSERT INTO prediction_attempt (run_id, attempt, status, budget, spent) VALUES ('run1', 2, 'completed', ?, ?)",
            (json.dumps(_budget().model_dump(mode="json")), json.dumps(LlmUsage().model_dump(mode="json"))),
        )
        conn.commit()
    finally:
        conn.close()

    store = SqliteSuggestionStore(path)
    try:
        columns = {row["name"] for row in store._conn.execute("PRAGMA table_info(suggestion)")}  # noqa: SLF001
        assert "attempt" not in columns
        tables = {
            row["name"]
            for row in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")  # noqa: SLF001
        }
        assert "prediction_attempt" not in tables
        assert "prediction_pass" in tables
        rows, total = store.query("run1", SuggestionFilter())
        assert total == 1
        assert rows[0].shared_id == "new"
        assert store.get_pass("run1") is not None
    finally:
        store.close()


def test_ensure_schema_is_idempotent_on_a_migrated_database(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    _legacy_db(path)
    store = SqliteSuggestionStore(path)
    try:
        store.ensure_schema()
        store.ensure_schema()
        assert store.query("run1", SuggestionFilter())[1] == 1
    finally:
        store.close()


# --- multiselect rejected_values ---------------------------------------------


def _multiselect(
    *,
    proposed: list[str] | None = None,
    **kwargs: object,
) -> Suggestion:
    kwargs.setdefault("property_name", "keywords")
    return _suggestion(proposed=proposed or ["A", "B"], **kwargs)  # type: ignore[arg-type]


def _row_of(store: SqliteSuggestionStore, run_id: str = "run1") -> Suggestion:
    rows, _total = store.query(run_id, SuggestionFilter())
    assert rows, "expected one row"
    return rows[0]


def test_set_rejected_values_persists_labels_and_status(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect()])
    store.set_rejected_values(1, ["B"], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    row = _row_of(store)
    assert row.rejected_values == ["B"]
    assert row.status is SuggestionStatus.DISCARDED
    assert row.discard_reason == ALL_VALUES_REJECTED_REASON


def test_set_rejected_values_keeps_status_when_none(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect()])
    store.set_rejected_values(1, ["B"], None, None)
    row = _row_of(store)
    assert row.rejected_values == ["B"]
    assert row.status is SuggestionStatus.PENDING
    assert row.discard_reason is None


def test_set_status_keeps_the_value_level_choices(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(), _multiselect(shared_id="s2", property_name="other", proposed=["C"])])
    rows, _total = store.query("run1", SuggestionFilter())
    ids = [row.id for row in rows]
    store.set_rejected_values(ids[1], ["B"])
    store.set_status([ids[1]], SuggestionStatus.APPLIED)
    fresh, _total = store.query("run1", SuggestionFilter())
    by_id = {row.id: row for row in fresh}
    assert by_id[ids[1]].rejected_values == ["B"]


def test_restore_by_filter_clears_only_sentinel_rejections(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _multiselect(shared_id="sentinel"),
            _multiselect(shared_id="manual", property_name="other", proposed=["C"]),
        ]
    )
    rows, _total = store.query("run1", SuggestionFilter())
    by_id = {row.shared_id: row for row in rows}
    store.set_rejected_values(by_id["sentinel"].id or 1, ["B"], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    store.set_rejected_values(by_id["manual"].id or 2, [], SuggestionStatus.DISCARDED, "the operator refused this whole row")
    store.restore_by_filter("run1", SuggestionFilter())
    fresh, _total = store.query("run1", SuggestionFilter())
    after = {row.shared_id: row for row in fresh}
    assert after["sentinel"].rejected_values == []
    assert after["sentinel"].status is SuggestionStatus.PENDING
    # An explicit operator discard keeps the value-level choices the operator made.
    assert after["manual"].rejected_values == []
    assert after["manual"].status is SuggestionStatus.PENDING


def test_reset_statuses_clears_only_sentinel_rejections(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(shared_id="sentinel"), _multiselect(shared_id="manual")])
    rows, _total = store.query("run1", SuggestionFilter())
    by_id = {row.shared_id: row for row in rows}
    store.set_rejected_values(by_id["sentinel"].id or 1, ["B"], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    store.set_rejected_values(
        by_id["manual"].id or 2, ["A"], SuggestionStatus.DISCARDED, "the operator refused this whole row"
    )
    store.reset_statuses("run1", [by_id["sentinel"].id or 1, by_id["manual"].id or 2])
    fresh, _total = store.query("run1", SuggestionFilter())
    after = {row.shared_id: row for row in fresh}
    assert after["sentinel"].rejected_values == []
    assert after["manual"].rejected_values == ["A"]


def test_reconcile_keeps_rejections_for_a_same_proposal(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_rejected_values(1, ["B"])
    summary = store.reconcile_suggestions("run1", [_multiselect(proposed=["A", "B"])])
    row = _row_of(store)
    assert row.rejected_values == ["B"]
    assert summary.refreshed == 0


def test_reconcile_clears_rejections_and_resets_sentinel_discard_on_a_changed_proposal(
    store: SqliteSuggestionStore,
) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_rejected_values(1, ["A", "B"], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    summary = store.reconcile_suggestions("run1", [_multiselect(proposed=["A", "C"])])
    row = _row_of(store)
    assert row.rejected_values == []
    # The synthetic discard only meant "nothing left to keep": the new proposal
    # goes back into review.
    assert row.status is SuggestionStatus.PENDING
    assert row.discard_reason is None
    assert summary.refreshed == 1


def test_reconcile_keeps_a_real_discard_on_a_changed_proposal(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_rejected_values(1, ["A", "B"], SuggestionStatus.DISCARDED, "the operator refused this whole row")
    store.reconcile_suggestions("run1", [_multiselect(proposed=["A", "C"])])
    row = _row_of(store)
    assert row.rejected_values == []
    assert row.status is SuggestionStatus.DISCARDED
    assert row.discard_reason == "the operator refused this whole row"


def test_add_suggestions_over_existing_identity_keeps_stored_rejections(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_rejected_values(1, ["B"])
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    row = _row_of(store)
    assert row.rejected_values == ["B"]


# --- multiselect selected_values + basis -------------------------------------


def test_selected_values_distinguishes_none_from_empty(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(), _multiselect(shared_id="s2", property_name="other")])
    rows, _total = store.query("run1", SuggestionFilter())
    by_shared = {row.shared_id: row for row in rows}
    store.set_selected_values(by_shared["s1"].id or 1, ["A"])
    store.set_selected_values(by_shared["s2"].id or 2, [])
    fresh, _total = store.query("run1", SuggestionFilter())
    after = {row.shared_id: row for row in fresh}
    assert after["s1"].selected_values == ["A"]
    assert after["s2"].selected_values == []
    assert after["s1"].status is SuggestionStatus.PENDING


def test_set_selected_values_clears_proposal_rejections(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect()])
    store.set_rejected_values(1, ["B"])
    store.set_selected_values(1, ["A", "C"])
    row = _row_of(store)
    assert row.selected_values == ["A", "C"]
    assert row.rejected_values == []


def test_clearing_the_selection_restores_none(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect()])
    store.set_selected_values(1, ["A"])
    store.set_selected_values(1, None)
    assert _row_of(store).selected_values is None


def test_set_status_keeps_the_explicit_selection(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(), _multiselect(shared_id="s2", property_name="other")])
    rows, _total = store.query("run1", SuggestionFilter())
    ids = [row.id for row in rows]
    store.set_selected_values(ids[0], ["A"])
    store.set_selected_values(ids[1], ["A"])
    store.set_status([ids[1]], SuggestionStatus.APPLIED)
    fresh, _total = store.query("run1", SuggestionFilter())
    by_id = {row.id: row for row in fresh}
    assert by_id[ids[0]].selected_values == ["A"]
    assert by_id[ids[1]].selected_values == ["A"]


def test_reconcile_keeps_the_selection_for_a_same_proposal(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_selected_values(1, ["C"])
    summary = store.reconcile_suggestions("run1", [_multiselect(proposed=["A", "B"])])
    assert _row_of(store).selected_values == ["C"]
    assert summary.refreshed == 0


def test_reconcile_clears_the_selection_on_a_changed_proposal(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(proposed=["A", "B"])])
    store.set_selected_values(1, ["A"])
    store.reconcile_suggestions("run1", [_multiselect(proposed=["A", "C"])])
    assert _row_of(store).selected_values is None


def test_restore_by_filter_clears_the_selection_only_for_the_sentinel_discard(
    store: SqliteSuggestionStore,
) -> None:
    store.add_suggestions([_multiselect(shared_id="sentinel"), _multiselect(shared_id="manual", property_name="other")])
    rows, _total = store.query("run1", SuggestionFilter())
    by_shared = {row.shared_id: row for row in rows}
    store.set_selected_values(by_shared["sentinel"].id or 1, [], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    store.set_selected_values(
        by_shared["manual"].id or 2, ["A"], SuggestionStatus.DISCARDED, "the operator refused this whole row"
    )
    store.restore_by_filter("run1", SuggestionFilter())
    fresh, _total = store.query("run1", SuggestionFilter())
    after = {row.shared_id: row for row in fresh}
    assert after["sentinel"].selected_values is None
    # A real operator discard keeps the selection they made.
    assert after["manual"].selected_values == ["A"]


def test_reset_statuses_clears_the_selection_only_for_the_sentinel_discard(
    store: SqliteSuggestionStore,
) -> None:
    store.add_suggestions([_multiselect(shared_id="sentinel"), _multiselect(shared_id="manual", property_name="other")])
    rows, _total = store.query("run1", SuggestionFilter())
    by_shared = {row.shared_id: row for row in rows}
    ids = [by_shared["sentinel"].id or 1, by_shared["manual"].id or 2]
    store.set_selected_values(ids[0], [], SuggestionStatus.DISCARDED, ALL_VALUES_REJECTED_REASON)
    store.set_selected_values(ids[1], ["A"], SuggestionStatus.DISCARDED, "the operator refused this whole row")
    store.reset_statuses("run1", ids)
    fresh, _total = store.query("run1", SuggestionFilter())
    after = {row.shared_id: row for row in fresh}
    assert after["sentinel"].selected_values is None
    assert after["manual"].selected_values == ["A"]


def test_basis_persists_and_reconcile_refreshes_a_changed_one(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(basis=["_title"])])
    assert _row_of(store).basis == ["_title"]
    summary = store.reconcile_suggestions("run1", [_multiselect(basis=["_title", "document_ref"])])
    assert _row_of(store).basis == ["_title", "document_ref"]
    assert summary.refreshed == 1


def test_context_persists_and_reads_back(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(context="the paragraph")])

    assert _row_of(store).context == "the paragraph"


def test_a_row_without_context_reads_back_context_free(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect()])

    assert _row_of(store).context is None


def test_context_refreshes_on_a_reconcile(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_multiselect(context="the old paragraph")])

    summary = store.reconcile_suggestions("run1", [_multiselect(context="the new paragraph")])

    assert _row_of(store).context == "the new paragraph"
    assert summary.refreshed == 1


# --- source_shared_id (create provenance) -------------------------------------


def test_the_create_source_shared_id_survives_the_store_round_trip(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(op="create", shared_id="dry-created-0", source_shared_id="src1")])
    rows, _ = store.query("run1", SuggestionFilter())
    assert rows[0].source_shared_id == "src1"


def test_a_refresh_updates_the_create_source(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_suggestion(op="create", shared_id="dry-created-0", source_shared_id="src1")])
    store.reconcile_suggestions(
        "run1",
        [_suggestion(op="create", shared_id="dry-created-0", source_shared_id="src2")],
    )
    rows, _ = store.query("run1", SuggestionFilter())
    assert rows[0].source_shared_id == "src2"


# --- summary_counts (the review header line) ---------------------------------


def test_summary_counts_info_rows_are_neither_suggestions_nor_entities(store: SqliteSuggestionStore) -> None:
    """An info-only table read "2 suggestions · 1 entities" before this.

    An info row's sharedId is synthetic (``info-0``/``plan-summary``) and its
    text is not a proposal, so neither figure may count it.
    """
    store.add_suggestions(
        [
            _suggestion(shared_id="info-0", op="info", property_name=None, proposed="Scope truncated"),
            _suggestion(shared_id="info-0", op="info", property_name=None, proposed="detail"),
        ]
    )
    assert store.summary_counts("run1", SuggestionFilter(limit=1000)) == (0, 0)


def test_summary_counts_separates_proposals_from_outcome_entities(store: SqliteSuggestionStore) -> None:
    """A skipped row names a real entity but is not a suggestion.

    ``s1`` proposes an update; ``s2`` is excluded. The header must read
    "1 suggestion · 2 entities", never "2 suggestions".
    """
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update", proposed="2025"),
            _suggestion(shared_id="s2", op="skipped", property_name=None, proposed=None, match=None),
        ]
    )
    assert store.summary_counts("run1", SuggestionFilter(limit=1000)) == (1, 2)


def test_summary_counts_never_counts_holdout_rows_as_suggestions(store: SqliteSuggestionStore) -> None:
    """Validation rows are score evidence: they are not work the operator can run."""
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update", proposed="2025").model_copy(update={"is_validation": True}),
        ]
    )
    assert store.summary_counts("run1", SuggestionFilter(limit=1000)) == (0, 1)


def test_summary_counts_follows_the_filter(store: SqliteSuggestionStore) -> None:
    """Both figures describe the FILTERED rows (the line is under a filter bar)."""
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update", proposed="2025"),
            _suggestion(shared_id="s2", op="skipped", property_name=None, proposed=None, match=None),
        ]
    )
    skipped_only = SuggestionFilter(op=["skipped"], limit=1000)
    assert store.summary_counts("run1", skipped_only) == (0, 1)
    updates_only = SuggestionFilter(op=["update"], limit=1000)
    assert store.summary_counts("run1", updates_only) == (1, 1)


# --- display status (issues #27/#28) -----------------------------------------


def test_display_status_filter_uses_the_badge_not_the_stored_status(store: SqliteSuggestionStore) -> None:
    """A skipped row is STORED pending but BADGES "excluded".

    Filtering "pending" returned it, so the Status filter claimed there was
    runnable work while every visible badge said the row was excluded.
    """
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update", proposed="v"),
            _suggestion(shared_id="s2", op="skipped", property_name=None, proposed=None, match=None),
        ]
    )
    pending, pending_total = store.query("run1", SuggestionFilter(display_status=["pending"], limit=100))
    assert [row.shared_id for row in pending] == ["s1"]
    assert pending_total == 1

    excluded, excluded_total = store.query("run1", SuggestionFilter(display_status=["excluded"], limit=100))
    assert [row.shared_id for row in excluded] == ["s2"]
    assert excluded_total == 1


def test_display_status_filter_selects_matched_rows_and_never_validation(store: SqliteSuggestionStore) -> None:
    matched = _suggestion(shared_id="s3", op="matched", proposed="v")
    holdout = _suggestion(shared_id="s4", op="update", proposed="v").model_copy(update={"is_validation": True})
    store.add_suggestions([matched, holdout])

    rows, total = store.query("run1", SuggestionFilter(display_status=["matched"], limit=100))
    assert total == 1
    assert rows[0].shared_id == "s3"

    # The holdout row is display-status "validate", never a lifecycle status.
    rows, total = store.query("run1", SuggestionFilter(display_status=["pending"], limit=100))
    assert total == 0


def test_op_status_counts_reports_the_badge_words(store: SqliteSuggestionStore) -> None:
    store.add_suggestions(
        [
            _suggestion(shared_id="s1", op="update", proposed="v"),
            _suggestion(shared_id="s2", op="skipped", property_name=None, proposed=None, match=None),
            _suggestion(shared_id="s3", op="matched", proposed="v"),
        ]
    )
    counts = store.op_status_counts("run1")
    assert counts["status"] == {"pending": 1, "excluded": 1, "matched": 1}
    assert "skipped" not in counts["status"]


# --- entity-date filters (issue #31) -----------------------------------------


def _dated(shared_id: str, *, created: int | None, modified: int | None):
    return _suggestion(shared_id=shared_id).model_copy(
        update={"entity_created_ms": created, "entity_modified_ms": modified}
    )


def test_created_date_range_filters_rows_server_side(store: SqliteSuggestionStore) -> None:
    from uwazi_admin_agent.domain.entity_dates import date_range_ms

    day_5 = date_range_ms("2026-01-05")
    day_8 = date_range_ms("2026-01-08")
    store.add_suggestions(
        [
            _dated("on-day-5", created=day_5[0], modified=day_5[0]),
            _dated("on-day-8", created=day_8[0], modified=day_8[0]),
            _dated("legacy", created=None, modified=None),
        ]
    )
    rows, total = store.query(
        "run1",
        SuggestionFilter(created_from_ms=day_5[0], created_to_ms=day_5[1], limit=100),
    )
    assert [row.shared_id for row in rows] == ["on-day-5"]
    assert total == 1

    # A one-ended range ("added after 6 January") keeps the later row only.
    rows, total = store.query("run1", SuggestionFilter(created_from_ms=day_5[1] + 1, limit=100))
    assert [row.shared_id for row in rows] == ["on-day-8"]


def test_modified_date_range_filters_rows_server_side(store: SqliteSuggestionStore) -> None:
    from uwazi_admin_agent.domain.entity_dates import date_range_ms

    day_5 = date_range_ms("2026-01-05")
    store.add_suggestions(
        [
            _dated("a", created=day_5[0], modified=day_5[0]),
            _dated("b", created=day_5[0], modified=day_5[1] + 1),
            _dated("c", created=day_5[0], modified=None),
        ]
    )
    rows, total = store.query(
        "run1",
        SuggestionFilter(modified_from_ms=day_5[0], modified_to_ms=day_5[1], limit=100),
    )
    assert [row.shared_id for row in rows] == ["a"]
    assert total == 1


def test_the_date_columns_round_trip_through_the_store(store: SqliteSuggestionStore) -> None:
    store.add_suggestions([_dated("s1", created=1000, modified=2000)])
    row = store.query("run1", SuggestionFilter(limit=10))[0][0]
    assert row.entity_created_ms == 1000
    assert row.entity_modified_ms == 2000
