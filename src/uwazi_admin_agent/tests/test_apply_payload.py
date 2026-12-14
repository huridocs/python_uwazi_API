"""Isolated unit tests for the apply payload grouping (per AGENTS.md).

Pure: literal :class:`Suggestion` lists in, payload dicts out. No mocks, no I/O,
no instance.

The grouping is per (entity, LANGUAGE) because that is what Uwazi stores: a
translation is a separate entity-language row, selected by the write's ``locale``
cookie, and a text property holds ONE value entry on that row. The tests below
therefore state the two rules that a per-language Run depends on — one payload
per row, and one value entry per payload — alongside the per-entity rules.
"""

import pytest

from uwazi_admin_agent.domain.suggestion import TITLE_PROPERTY, Suggestion, SuggestionStatus
from uwazi_admin_agent.use_cases.apply_suggestions_use_case import (
    ApplyRefusedError,
    ApplyWriteError,
    build_apply_creates,
    build_apply_updates,
    effective_value,
    format_write_failures,
    language_groups,
    language_scoped_value,
    metadata_value,
    partition_for_apply,
    payload_units,
    post_apply_current_values,
    pushable_rows,
    refused_identities,
    select_entry_values,
    select_labels,
    stamp_language,
    write_failures,
)


def _s(
    *,
    shared_id: str = "s1",
    language: str | None = None,
    op: str = "update",
    property_name: str | None = "excerpt",
    status: SuggestionStatus = SuggestionStatus.PENDING,
    proposed: object = "new value",
    template_name: str | None = None,
) -> Suggestion:
    return Suggestion(
        run_id="run1",
        shared_id=shared_id,
        language=language,
        op=op,  # type: ignore[arg-type]
        property_name=property_name,
        proposed_value=proposed,
        status=status,
        template_name=template_name,
    )


# --- pushable_rows -----------------------------------------------------------


def test_pushable_accepts_pending_and_reverted_only() -> None:
    rows = [
        _s(shared_id="a", status=SuggestionStatus.PENDING),
        _s(shared_id="b", status=SuggestionStatus.PENDING),
        _s(shared_id="c", status=SuggestionStatus.REVERTED),
        _s(shared_id="d", status=SuggestionStatus.DISCARDED),
        _s(shared_id="e", status=SuggestionStatus.APPLIED),
    ]
    assert [r.shared_id for r in pushable_rows(rows)] == ["a", "b", "c"]


def test_pushable_includes_whole_entity_ops_and_skips_propertyless_updates() -> None:
    rows = [
        _s(shared_id="a", op="delete", property_name=None),
        _s(shared_id="b", op="publish", property_name=None),
        _s(shared_id="c", op="set_publish_status", property_name=None),
        _s(shared_id="d", op="create_relationships", property_name=None),
        _s(shared_id="e", op="update", property_name=None),
        _s(shared_id="f", op="update", property_name="topic"),
    ]
    assert [r.shared_id for r in pushable_rows(rows)] == ["a", "b", "c", "d", "f"]


def test_pushable_honors_a_subset() -> None:
    """A Run's selection is (sharedId, language) pairs, not bare ids."""
    rows = [_s(shared_id="a"), _s(shared_id="b"), _s(shared_id="c")]
    assert [r.shared_id for r in pushable_rows(rows, [("a", None), ("c", None)])] == ["a", "c"]
    assert pushable_rows(rows, []) == []


def test_pushable_selection_is_per_language() -> None:
    """Checking one language of an entity pushes that language only."""
    rows = [_s(shared_id="a", language="es"), _s(shared_id="a", language="en"), _s(shared_id="b")]
    assert [r.language for r in pushable_rows(rows, [("a", "es")])] == ["es"]


def test_pushable_includes_create_rows() -> None:
    rows = [_s(shared_id="dry-created-0", op="create", property_name="title_field")]
    assert [r.shared_id for r in pushable_rows(rows)] == ["dry-created-0"]


# --- effective_value ---------------------------------------------------------


def test_a_row_writes_its_proposal_minus_the_rejected_values() -> None:
    row = _s(proposed=["A", "B"]).model_copy(update={"rejected_values": ["B"]})
    assert effective_value(row) == ["A"]


# --- build_apply_updates -----------------------------------------------------


def test_groups_rows_by_shared_id_into_one_payload() -> None:
    """Scalar proposals become the array envelope; list proposals keep their shape.

    The raw partial-update path bypasses the entity mapper, so a bare scalar has
    to be wrapped here or Uwazi answers ``422 Expected array, received string``.
    """
    updates = build_apply_updates(
        [
            _s(shared_id="s1", property_name="excerpt", proposed="e"),
            _s(shared_id="s1", property_name="topic", proposed=["t"]),
            _s(shared_id="s2", property_name="excerpt", proposed="other"),
        ]
    )
    assert updates == [
        {"shared_id": "s1", "language": None, "metadata": {"excerpt": [{"value": "e"}], "topic": ["t"]}},
        {"shared_id": "s2", "language": None, "metadata": {"excerpt": [{"value": "other"}]}},
    ]


def test_group_order_follows_first_appearance() -> None:
    updates = build_apply_updates(
        [
            _s(shared_id="z", property_name="a"),
            _s(shared_id="a", property_name="b"),
            _s(shared_id="z", property_name="c"),
        ]
    )
    assert [u["shared_id"] for u in updates] == ["z", "a"]


def test_title_row_becomes_a_top_level_title_field() -> None:
    updates = build_apply_updates(
        [
            _s(shared_id="s1", property_name=TITLE_PROPERTY, proposed="New Title"),
            _s(shared_id="s1", property_name="excerpt", proposed="e"),
        ]
    )
    assert updates == [
        {"shared_id": "s1", "language": None, "metadata": {"excerpt": [{"value": "e"}]}, "title": "New Title"}
    ]


def test_no_title_key_when_there_is_no_title_row() -> None:
    updates = build_apply_updates([_s(shared_id="s1", property_name="excerpt", proposed="e")])
    assert "title" not in updates[0]


def test_subset_restricts_the_payload() -> None:
    rows = [_s(shared_id="a", property_name="x"), _s(shared_id="b", property_name="x")]
    updates = build_apply_updates(rows, [("b", None)])
    assert [u["shared_id"] for u in updates] == ["b"]


# --- one payload per entity-language ROW --------------------------------------


def test_two_checked_languages_of_one_property_are_two_payloads() -> None:
    """One payload per ROW: Uwazi stores a translation as a separate entity row.

    Merging the two halves into ONE payload carrying a two-entry value list is
    what Uwazi refuses with *"Text Property only accepts a single value."* — the
    review then reported a completed Run over an entity it never changed.
    """
    rows = [
        _s(language="es", proposed=[{"value": "hola", "language": "es"}]),
        _s(language="en", proposed=[{"value": "hello", "language": "en"}]),
    ]

    updates = build_apply_updates(rows, [("s1", "es"), ("s1", "en")])

    assert [(u["shared_id"], u["language"]) for u in updates] == [("s1", "es"), ("s1", "en")]
    assert updates[0]["metadata"]["excerpt"] == [{"value": "hola", "language": "es"}]
    assert updates[1]["metadata"]["excerpt"] == [{"value": "hello", "language": "en"}]


def test_one_checked_language_writes_only_that_language() -> None:
    rows = [
        _s(language="es", proposed=[{"value": "hola", "language": "es"}]),
        _s(language="en", proposed=[{"value": "hello", "language": "en"}]),
    ]

    updates = build_apply_updates(rows, [("s1", "es")])

    assert len(updates) == 1
    assert updates[0]["language"] == "es"
    assert updates[0]["metadata"]["excerpt"] == [{"value": "hola", "language": "es"}]


def test_a_multi_language_proposal_collapses_to_the_rows_own_entry() -> None:
    """A single row carrying both languages still writes ONE entry — its own."""
    rows = [
        _s(
            language="es",
            proposed=[
                {"value": "hola", "language": "es"},
                {"value": "hello", "language": "en"},
            ],
        )
    ]

    updates = build_apply_updates(rows)

    assert updates[0]["metadata"]["excerpt"] == [{"value": "hola", "language": "es"}]


# --- language_scoped_value ----------------------------------------------------


def test_language_scoped_value_keeps_the_languages_own_entry() -> None:
    """The point: writing es must send ONE entry — the entity's en row is another row."""
    value = [{"value": "hello", "language": "en"}, {"value": "hola", "language": "es"}]

    assert language_scoped_value(value, "es") == [{"value": "hola", "language": "es"}]


def test_language_scoped_value_never_widens_a_value_list() -> None:
    assert len(language_scoped_value([{"value": "a", "language": "en"}, {"value": "b", "language": "es"}], "es")) == 1


def test_language_scoped_value_falls_back_to_the_first_entry() -> None:
    """A row naming a language the value does not carry still stores one entry."""
    assert language_scoped_value([{"value": "hello", "language": "en"}], "de") == [{"value": "hello", "language": "en"}]
    assert language_scoped_value([{"value": "hola", "language": "es"}], None) == [{"value": "hola", "language": "es"}]


def test_language_scoped_value_leaves_a_language_independent_value_alone() -> None:
    """A select is not a language list: Uwazi replaces it whole, which is the proposal's meaning."""
    assert language_scoped_value("Open", "es") == [{"value": "Open", "language": "es"}]
    assert language_scoped_value([{"label": "T1", "value": "t1"}], "es") == [{"label": "T1", "value": "t1"}]
    assert language_scoped_value({"label": "S", "url": "u"}, None) == {"label": "S", "url": "u"}


def test_list_values_pass_through_unchanged() -> None:
    payload = [{"value": "t1", "label": "T1"}]
    updates = build_apply_updates([_s(property_name="topic", proposed=payload)])
    assert updates[0]["metadata"]["topic"] == payload


def test_dict_value_is_wrapped_in_the_value_envelope() -> None:
    """A link dict is one value, so the raw payload carries it inside ``[{"value": ...}]``."""
    payload = {"label": "Source", "url": "https://example.org"}
    updates = build_apply_updates([_s(property_name="source_page_url", proposed=payload)])
    assert updates[0]["metadata"]["source_page_url"] == [{"value": payload}]


def test_a_relationship_list_becomes_value_entries() -> None:
    """The raw row stores related ids in ``{"value": <sharedId>}`` entries."""
    updates = build_apply_updates(
        [_s(property_name="related", proposed=["shared-1", "shared-2"])],
        property_types={"related": "relationship"},
    )
    assert updates[0]["metadata"]["related"] == [{"value": "shared-1"}, {"value": "shared-2"}]


def test_a_relationship_read_shape_keeps_only_the_shared_id() -> None:
    payload = [{"shared_id": "shared-1", "title": "One"}]
    updates = build_apply_updates(
        [_s(property_name="related", proposed=payload)],
        property_types={"related": "relationship"},
    )
    assert updates[0]["metadata"]["related"] == [{"value": "shared-1"}]


def test_a_geolocation_pair_becomes_a_value_envelope() -> None:
    updates = build_apply_updates(
        [_s(property_name="location", proposed=[40.7, -74.0])],
        property_types={"location": "geolocation"},
    )
    assert updates[0]["metadata"]["location"] == [{"value": {"lat": 40.7, "lon": -74.0, "label": ""}}]


def test_a_clear_proposal_becomes_an_empty_array() -> None:
    """Every metadata key is an array in Uwazi; clearing means ``[]``, not ``null``.

    Sending ``None`` is refused (``422 Expected array, received null`` on the
    per-entity write, a retried 500 on the bulk endpoint), so the payload
    boundary expresses the clear the way the schema does.
    """
    updates = build_apply_updates([_s(property_name="date_published", proposed=None)])
    assert updates[0]["metadata"]["date_published"] == []


def test_metadata_value_always_returns_uwazis_array_shape() -> None:
    assert metadata_value(None, None) == []
    assert metadata_value(None, "es") == []
    assert metadata_value("Published", None) == [{"value": "Published"}]
    assert metadata_value(0, None) == [{"value": 0}]
    assert metadata_value({"label": "S", "url": "u"}, None) == [{"value": {"label": "S", "url": "u"}}]
    assert metadata_value([], "es") == []
    assert metadata_value([{"label": "T1", "value": "t1"}], "es") == [{"label": "T1", "value": "t1"}]
    assert metadata_value([{"value": "hola", "language": "es"}], "es") == [{"value": "hola", "language": "es"}]
    assert metadata_value("hola", "es") == [{"value": "hola", "language": "es"}]


def test_a_text_value_without_a_language_is_still_wrapped_in_an_array() -> None:
    """The regression: a text row filed under the language-agnostic group.

    The row language is optional, but the array envelope is not: Uwazi refuses
    a bare string with ``422 Expected array, received string``.
    """
    updates = build_apply_updates([_s(property_name="summary", proposed="A paragraph")])
    assert updates[0]["metadata"]["summary"] == [{"value": "A paragraph"}]


def test_a_created_entities_clear_proposal_also_becomes_an_empty_array() -> None:
    creates = build_apply_creates(
        [
            _s(
                shared_id="dry-created-0",
                op="create",
                property_name="date_published",
                proposed=None,
                template_name="DOCUMENT",
            )
        ]
    )
    assert creates[0]["metadata"]["date_published"] == []


def test_a_create_without_a_title_row_gets_a_fallback_title() -> None:
    """Uwazi refuses a create whose title is empty (422 "at least 1 character(s)").

    The fallback must NOT leak the recorder's ``dry-created-N`` placeholder into
    the created entity's name — an instance full of "Rec dry-created-227"
    entities is exactly what that produced.
    """
    creates = build_apply_creates(
        [_s(shared_id="dry-created-3", op="create", property_name="summary", proposed="s", template_name="REPORT")]
    )
    assert creates[0]["title"] == "REPORT 1"
    assert "dry-created" not in creates[0]["title"]


def test_the_fallback_title_names_the_template_and_position_only() -> None:
    from uwazi_admin_agent.use_cases.apply_suggestions_use_case.payloads import create_fallback_title

    assert create_fallback_title("REPORT", 2) == "REPORT 3"
    assert create_fallback_title("", 0) == "Entity 1"


def test_build_apply_updates_skips_everything_unpushable() -> None:
    rows = [
        _s(shared_id="a", status=SuggestionStatus.DISCARDED),
        _s(shared_id="b", op="delete", property_name=None),
    ]
    # A discarded row never pushes and a whole-entity op carries no property
    # row, so the update-payload grouping yields nothing pushable of its own.
    assert build_apply_updates(rows) == []


def test_build_apply_updates_on_empty_input() -> None:
    assert build_apply_updates([]) == []


def test_metadata_key_order_follows_row_order() -> None:
    updates = build_apply_updates(
        [
            _s(shared_id="s1", property_name="zebra"),
            _s(shared_id="s1", property_name="alpha"),
        ]
    )
    assert list(updates[0]["metadata"]) == ["zebra", "alpha"]


# --- create rows are NOT update payloads ---------------------------------------


def test_create_rows_never_become_update_payloads() -> None:
    """A create's sharedId is a ``dry-created-N`` placeholder Uwazi has never seen.

    Enriching an update payload reads that entity's raw to resolve its template,
    so a create reaching this grouping aborted the whole Run with
    ``get_raw_by_shared_id(dry-created-0) failed (404)`` before a single entity was
    created. Creates are grouped by :func:`build_apply_creates` only.
    """
    rows = [
        _s(shared_id="dry-created-0", op="create", property_name="excerpt", proposed="e", template_name="DOCUMENT"),
        _s(
            shared_id="dry-created-0",
            op="create",
            property_name=TITLE_PROPERTY,
            proposed="Created",
            template_name="DOCUMENT",
        ),
        _s(shared_id="dry-created-1", op="create", property_name="excerpt", proposed="f", template_name="DOCUMENT"),
    ]
    assert build_apply_updates(rows) == []
    assert build_apply_creates(rows) == [
        {
            "title": "Created",
            "template_name": "DOCUMENT",
            "metadata": {"excerpt": [{"value": "e"}]},
            "language": None,
            "source_shared_id": "dry-created-0",
        },
        {
            # The fallback names the template and position, never the recorder's
            # placeholder (which used to become the entity's stored title).
            "title": "DOCUMENT 2",
            "template_name": "DOCUMENT",
            "metadata": {"excerpt": [{"value": "f"}]},
            "language": None,
            "source_shared_id": "dry-created-1",
        },
    ]


def test_update_and_create_rows_group_into_disjoint_payload_sets() -> None:
    """One reviewed set carrying both ops writes each exactly once."""
    rows = [
        _s(shared_id="s1", op="update", property_name="excerpt"),
        _s(shared_id="dry-created-0", op="create", property_name="excerpt", template_name="DOCUMENT"),
        _s(
            shared_id="dry-created-0",
            op="create",
            property_name=TITLE_PROPERTY,
            proposed="Created",
            template_name="DOCUMENT",
        ),
    ]
    assert [u["shared_id"] for u in build_apply_updates(rows)] == ["s1"]
    assert build_apply_creates(rows) == [
        {
            "title": "Created",
            "template_name": "DOCUMENT",
            "metadata": {"excerpt": [{"value": "new value"}]},
            "language": None,
            "source_shared_id": "dry-created-0",
        }
    ]


def test_create_rows_become_one_payload_per_language() -> None:
    rows = [
        _s(
            shared_id="dry-created-0",
            op="create",
            language="es",
            proposed=[{"value": "hola", "language": "es"}],
            template_name="DOCUMENT",
        ),
        _s(
            shared_id="dry-created-0",
            op="create",
            language="en",
            proposed=[{"value": "hello", "language": "en"}],
            template_name="DOCUMENT",
        ),
    ]
    creates = build_apply_creates(rows, [("dry-created-0", "es"), ("dry-created-0", "en")])
    assert [(c["language"], c["metadata"]["excerpt"]) for c in creates] == [
        ("es", [{"value": "hola", "language": "es"}]),
        ("en", [{"value": "hello", "language": "en"}]),
    ]


def test_a_create_without_a_template_is_refused() -> None:
    rows = [_s(shared_id="dry-created-0", op="create", property_name="excerpt")]
    with pytest.raises(ApplyRefusedError):
        build_apply_creates(rows)


# --- the row's language reaches the written value ------------------------------


def test_a_scalar_value_is_written_with_the_row_language() -> None:
    """A bare text value must carry the language it is approved for.

    Uwazi keeps text as a single ``{"value": ...}`` entry on the entity-language
    ROW the write targets, so writing the bare scalar — or a value list tagged
    with another language — would land the wrong text on the row.
    """
    updates = build_apply_updates(
        [_s(shared_id="elfd96ccepk", property_name="document_ref", proposed="A/HRC/37/NGO/92 ES", language="es")]
    )
    assert updates[0]["metadata"]["document_ref"] == [{"value": "A/HRC/37/NGO/92 ES", "language": "es"}]


def test_a_value_that_names_its_own_language_is_not_restamped() -> None:
    rows = [
        _s(
            shared_id="s1",
            language="es",
            proposed=[{"value": "hola", "language": "es"}],
        )
    ]
    assert build_apply_updates(rows)[0]["metadata"]["excerpt"] == [{"value": "hola", "language": "es"}]


def test_a_language_agnostic_row_is_wrapped_without_a_language_tag() -> None:
    """A select/date/link has no language, but it still needs the array envelope."""
    updates = build_apply_updates([_s(property_name="document_status", proposed="Published")])
    assert updates[0]["metadata"]["document_status"] == [{"value": "Published"}]


def test_a_non_string_value_is_never_stamped() -> None:
    updates = build_apply_updates([_s(property_name="pages", proposed=42, language="es")])
    assert updates[0]["metadata"]["pages"] == [{"value": 42}]


def test_a_language_agnostic_value_is_never_stamped() -> None:
    assert stamp_language(None, "es") is None
    assert stamp_language("x", None) == [{"value": "x"}]
    assert stamp_language(["a", "b"], "es") == ["a", "b"]
    assert stamp_language({"label": "t", "url": "u"}, "es") == {"label": "t", "url": "u"}


def test_the_title_is_never_stamped() -> None:
    """The entity title is one string on the row, not a per-language entry."""
    updates = build_apply_updates([_s(property_name=TITLE_PROPERTY, proposed="New", language="es")])
    assert updates[0]["title"] == "New"
    assert "metadata" in updates[0]


def test_two_languages_of_one_property_write_two_payloads() -> None:
    """Checked ``es`` + ``en``: one payload each, targeting one entity row each."""
    rows = [
        _s(shared_id="s1", language="es", property_name="document_ref", proposed="hola"),
        _s(shared_id="s1", language="en", property_name="document_ref", proposed="hello"),
    ]
    updates = build_apply_updates(rows, [("s1", "es"), ("s1", "en")])
    assert [(u["language"], u["metadata"]["document_ref"]) for u in updates] == [
        ("es", [{"value": "hola", "language": "es"}]),
        ("en", [{"value": "hello", "language": "en"}]),
    ]


def test_the_same_language_twice_keeps_the_last_value() -> None:
    rows = [
        _s(shared_id="s1", language="es", property_name="a", proposed="first"),
        _s(shared_id="s1", language="es", property_name="a", proposed="second"),
    ]
    updates = build_apply_updates(rows)
    assert updates[0]["metadata"]["a"] == [{"value": "second", "language": "es"}]


def test_a_created_entities_value_is_written_with_its_language() -> None:
    creates = build_apply_creates(
        [
            _s(
                shared_id="dry-created-0",
                op="create",
                property_name="document_ref",
                proposed="hola",
                language="es",
                template_name="DOCUMENT",
            )
        ]
    )
    assert creates[0]["metadata"]["document_ref"] == [{"value": "hola", "language": "es"}]


# --- partition_for_apply -------------------------------------------------------


def test_partition_property_rows_vs_whole_entity_rows() -> None:
    rows = [
        _s(shared_id="u", status=SuggestionStatus.PENDING),  # update+property -> property path
        _s(shared_id="d", op="delete", property_name=None),  # whole-entity op -> script path
        _s(shared_id="p", op="publish", property_name=None),  # whole-entity op -> script path
        _s(shared_id="x", status=SuggestionStatus.DISCARDED, property_name="k"),  # discarded: not pushable
    ]
    property_rows, whole_entity_rows = partition_for_apply(rows)
    assert [r.shared_id for r in property_rows] == ["u"]
    assert [r.shared_id for r in whole_entity_rows] == ["d", "p"]


def test_partition_keeps_reverted_rows_in_both_paths() -> None:
    rows = [
        _s(shared_id="u", status=SuggestionStatus.REVERTED),
        _s(shared_id="d", status=SuggestionStatus.REVERTED, op="delete", property_name=None),
    ]
    property_rows, whole_entity_rows = partition_for_apply(rows)
    assert [r.shared_id for r in property_rows] == ["u"]
    assert [r.shared_id for r in whole_entity_rows] == ["d"]


def test_partition_sends_every_create_to_the_script_path() -> None:
    """A create's sharedId is the dry-created-N placeholder: only the apply
    script's create mode (TARGET_SHARED_ID None) can write it."""
    rows = [
        _s(shared_id="dry-created-0", op="create", property_name="title_field"),
        _s(shared_id="dry-created-1", op="create", property_name=None),
    ]
    property_rows, whole_entity_rows = partition_for_apply(rows)
    assert property_rows == []
    assert [r.shared_id for r in whole_entity_rows] == ["dry-created-0", "dry-created-1"]


def test_partition_honors_the_subset() -> None:
    rows = [_s(shared_id="a"), _s(shared_id="b"), _s(shared_id="d", op="delete", property_name=None)]
    property_rows, whole_entity_rows = partition_for_apply(rows, [("a", None), ("d", None)])
    assert [r.shared_id for r in property_rows] == ["a"]
    assert [r.shared_id for r in whole_entity_rows] == ["d"]


def test_partition_empty_selection() -> None:
    assert partition_for_apply([]) == ([], [])
    rows = [_s(shared_id="a")]
    assert partition_for_apply(rows, []) == ([], [])


def test_partition_ignores_applied_rows() -> None:
    rows = [_s(shared_id="a", status=SuggestionStatus.APPLIED)]
    assert partition_for_apply(rows) == ([], [])


# --- write_failures: the read that makes a refusal visible --------------------


UPLOAD_422 = "Error uploading entity 422 {&#34;prettyMessage&#34;: &#34;/: Text Property only accepts a single value.&#34;}"


def test_write_failures_reports_a_refused_update() -> None:
    """A ``success=False`` result is the only trace of a write Uwazi rejected.

    Ignoring it is what let a 422 be reported to the operator as a completed Run
    over an entity that was never changed.
    """
    results = [{"shared_id": "ok", "success": True}, {"shared_id": "hq6qzufxwud", "success": False, "error": UPLOAD_422}]

    assert write_failures(results) == [{"shared_id": "hq6qzufxwud", "error": UPLOAD_422}]


def test_write_failures_reads_the_publish_summary_shape() -> None:
    summary = {
        "success_count": 1,
        "failure_count": 1,
        "rate_limited": [],
        "permission_denied": [],
        "not_found": [],
        "errors": [{"shared_id": "a", "error": "not found"}],
    }
    assert write_failures(summary) == [{"shared_id": "a", "error": "not found"}]


def test_write_failures_counts_a_summary_without_error_rows() -> None:
    assert write_failures({"success_count": 1, "failure_count": 2, "errors": []}) == [
        {"shared_id": "", "error": "2 entity/entities could not be updated"}
    ]


def test_write_failures_attributes_a_refused_create_to_its_placeholder() -> None:
    """Uwazi mints no sharedId on failure, so the placeholder is the only identity."""
    results = [{"shared_id": "", "success": False, "error": "boom"}]

    assert write_failures(results, ["dry-created-3"]) == [{"shared_id": "dry-created-3", "error": "boom"}]


def test_write_failures_is_empty_for_a_clean_result() -> None:
    assert write_failures([{"shared_id": "a", "success": True}]) == []
    assert write_failures({"success_count": 3, "failure_count": 0, "errors": []}) == []
    assert write_failures([]) == []
    assert write_failures(None) == []


def test_write_failures_trims_uwazis_response_body() -> None:
    """Uwazi returns the whole JSON validation dump; a toast cannot show it."""
    failure = write_failures([{"shared_id": "a", "success": False, "error": "x" * 1000}])[0]

    assert failure["error"].endswith("…")
    assert len(failure["error"]) < 500


def test_write_failures_falls_back_to_the_error_code() -> None:
    assert write_failures([{"shared_id": "a", "success": False, "error_code": "RATE_LIMITED"}])[0]["error"] == (
        "RATE_LIMITED"
    )


# --- format_write_failures / ApplyWriteError ----------------------------------


def test_format_write_failures_names_each_refused_write() -> None:
    message = format_write_failures([{"shared_id": "a", "error": "boom"}])

    assert "1 write(s) refused by Uwazi" in message
    assert "a: boom" in message


def test_format_write_failures_caps_the_listing() -> None:
    failures = [{"shared_id": f"s{i}", "error": "boom"} for i in range(5)]

    message = format_write_failures(failures)

    assert "(+2 more)" in message
    assert "s4" not in message


def test_apply_write_error_carries_the_failures_and_reads_as_one_line() -> None:
    error = ApplyWriteError([{"shared_id": "a", "error": "boom"}])

    assert error.failures == [{"shared_id": "a", "error": "boom"}]
    assert "a: boom" in str(error)
    assert error.executed is True


def test_apply_write_error_says_when_nothing_was_written() -> None:
    """The UI must not call a pass with no writable row "partially applied"."""
    assert ApplyWriteError([{"shared_id": "a", "error": "boom"}], executed=False).executed is False


# --- language_groups: one write call per entity-language row -------------------


def test_language_groups_splits_the_call_per_language() -> None:
    """``locale`` picks the ROW, so both halves of a translation need two calls."""
    payloads = [
        {"shared_id": "s1", "language": "es"},
        {"shared_id": "s1", "language": "en"},
        {"shared_id": "s2", "language": "es"},
    ]

    groups = language_groups(payloads, "en")

    assert [language for language, _batch in groups] == ["es", "en"]
    assert [p["shared_id"] for p in groups[0][1]] == ["s1", "s2"]
    assert [p["shared_id"] for p in groups[1][1]] == ["s1"]


def test_language_groups_falls_back_to_the_run_default_and_stamps_it() -> None:
    """The entity models declare ``language`` as a plain string, so it must be set."""
    groups = language_groups([{"shared_id": "s1"}, {"shared_id": "s2", "language": None}], "en")

    assert [language for language, _batch in groups] == ["en"]
    assert groups[0][1][0]["language"] == "en"


def test_language_groups_on_empty_input() -> None:
    assert language_groups([], "en") == []


# --- multiselect rejected values ---------------------------------------------


def test_effective_value_subtracts_rejected_labels() -> None:
    row = _s(
        property_name="keywords",
        proposed=["A", "B"],
    )
    row = row.model_copy(update={"rejected_values": ["B"]})
    assert effective_value(row) == ["A"]


def test_effective_value_untouched_without_rejections() -> None:
    row = _s(proposed=["A", "B"])
    assert effective_value(row) == ["A", "B"]


def test_effective_value_never_filters_non_string_entries() -> None:
    # A relationship list of dicts must never lose an entry because a rejected
    # label collision could not happen — only str entries are ever filtered.
    row = _s(property_name="link", proposed=[{"value": "u1"}])
    row = row.model_copy(update={"rejected_values": ["u1"]})
    assert effective_value(row) == [{"value": "u1"}]


def test_apply_updates_write_multiselect_accepted_labels_as_uuids() -> None:
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Alpha", "Beta"],
    )
    row = row.model_copy(update={"rejected_values": ["Beta"]})
    updates = build_apply_updates(
        [row],
        property_types={"keywords": "multiselect"},
        select_value_ids={("Case", "keywords"): {"Alpha": "u1", "Beta": "u2"}},
    )
    assert updates == [
        {
            "shared_id": "s1",
            "language": None,
            "metadata": {"keywords": [{"value": "u1"}]},
            "template_name": "Case",
        }
    ]


def test_apply_updates_write_all_accepted_labels_when_none_rejected() -> None:
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Alpha", "Beta"],
    )
    updates = build_apply_updates(
        [row],
        property_types={"keywords": "multiselect"},
        select_value_ids={("Case", "keywords"): {"Alpha": "u1", "Beta": "u2"}},
    )
    assert updates[0]["metadata"]["keywords"] == [{"value": "u1"}, {"value": "u2"}]


def test_apply_updates_empty_accepted_list_clears_the_property() -> None:
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Alpha"],
    )
    row = row.model_copy(update={"rejected_values": ["Alpha"]})
    updates = build_apply_updates(
        [row],
        property_types={"keywords": "multiselect"},
        select_value_ids={("Case", "keywords"): {"Alpha": "u1"}},
    )
    assert updates[0]["metadata"]["keywords"] == []


def test_apply_updates_raise_from_the_thesaurus_lookup() -> None:
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Alpha"],
    )
    with pytest.raises(ApplyRefusedError) as err:
        build_apply_updates(
            [row],
            property_types={"keywords": "multiselect"},
            select_value_ids={},
        )
    assert "thesaurus" in str(err.value)


def test_apply_updates_unknown_label_is_refused() -> None:
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Omega"],
    )
    with pytest.raises(ApplyRefusedError) as err:
        build_apply_updates(
            [row],
            property_types={"keywords": "multiselect"},
            select_value_ids={("Case", "keywords"): {"Alpha": "u1"}},
        )
    assert "Omega" in str(err.value)


def test_a_grouped_stored_value_is_written_by_its_uuid() -> None:
    """A stored grouped value carries the UUID: a translated label must not matter."""
    row = _s(
        shared_id="s1",
        property_name="document_type",
        template_name="Case",
        proposed=[{"value": "u3", "label": "Comunicado", "parent": {"value": "g1", "label": "Naciones Unidas"}}],
    )
    updates = build_apply_updates(
        [row],
        property_types={"document_type": "select"},
        select_value_ids={("Case", "document_type"): {"United Nations: Statement": "u3", "Statement": "u3"}},
    )
    assert updates[0]["metadata"]["document_type"] == [{"value": "u3"}]


def test_select_entry_values_keeps_the_group_and_uuid() -> None:
    row = _s(
        property_name="document_type",
        proposed=[{"value": "u3", "label": "Comunicado", "parent": {"label": "Naciones Unidas"}}],
    )
    assert select_entry_values(row) == [("Comunicado", "u3", "Naciones Unidas")]


def test_an_unresolvable_row_is_skipped_and_the_others_still_build() -> None:
    """One bad value must not abort the Run: the rest become payloads.

    The two problematic rows of the reported extract task refused the WHOLE
    apply even though only they were wrong. In ``problems`` mode the failure is
    attributed to its own row and every resolvable row still writes.
    """
    rows = [
        _s(shared_id="s1", property_name="keywords", template_name="Case", proposed=["Omega"]),
        _s(shared_id="s2", property_name="keywords", template_name="Case", proposed=["Alpha"]),
        _s(shared_id="s1", property_name="excerpt", proposed="kept"),
    ]
    problems: list[dict] = []
    updates = build_apply_updates(
        rows,
        property_types={"keywords": "multiselect"},
        select_value_ids={("Case", "keywords"): {"Alpha": "u1"}},
        problems=problems,
    )
    assert [update["shared_id"] for update in updates] == ["s1", "s2"]
    assert updates[0]["metadata"] == {"excerpt": [{"value": "kept"}]}
    assert updates[1]["metadata"] == {"keywords": [{"value": "u1"}]}
    assert len(problems) == 1
    assert problems[0]["shared_id"] == "s1"
    assert "Omega" in problems[0]["error"]


def test_a_payload_left_empty_by_a_skipped_row_is_not_emitted() -> None:
    rows = [_s(shared_id="s1", property_name="keywords", template_name="Case", proposed=["Omega"])]
    problems: list[dict] = []
    assert (
        build_apply_updates(
            rows,
            property_types={"keywords": "multiselect"},
            select_value_ids={("Case", "keywords"): {"Alpha": "u1"}},
            problems=problems,
        )
        == []
    )
    assert len(problems) == 1


def test_refused_identities_splits_by_entity_and_by_row() -> None:
    """A write refusal keeps the whole entity PENDING; a problem keeps ONE row."""
    failures = [{"shared_id": "s1", "error": "422"}]
    problems = [{"shared_id": "s2", "row_id": 7, "error": "unknown label"}]
    assert refused_identities(failures, problems) == ({"s1"}, {7})


def test_apply_updates_unknown_property_type_keeps_previous_behaviour() -> None:
    # The types lookup unwired (no type known): the row keeps its recorded
    # value shape — there is nothing to detect a select from.
    row = _s(shared_id="s1", property_name="keywords", proposed=["Alpha", "Beta"])
    updates = build_apply_updates([row], property_types=None, select_value_ids=None)
    assert updates[0]["metadata"]["keywords"] == ["Alpha", "Beta"]


# --- the explicit multiselect selection --------------------------------------


def test_select_labels_prefers_the_selection_then_the_proposal() -> None:
    row = _s(property_name="keywords", proposed=["Alpha", "Beta"])
    row = row.model_copy(update={"rejected_values": ["Beta"], "selected_values": ["Gamma"]})
    assert select_labels(row) == ["Gamma"]
    plain = _s(property_name="keywords", proposed=["Alpha", "Beta"]).model_copy(update={"rejected_values": ["Beta"]})
    assert select_labels(plain) == ["Alpha"]


def test_apply_updates_write_an_operator_added_and_drop_a_removed_label() -> None:
    # The proposal was Alpha+Beta; the operator replaced it with Alpha alone plus
    # the catalog value Gamma, which the script never proposed.
    row = _s(
        shared_id="s1",
        property_name="keywords",
        template_name="Case",
        proposed=["Alpha", "Beta"],
    )
    row = row.model_copy(update={"selected_values": ["Alpha", "Gamma"]})
    updates = build_apply_updates(
        [row],
        property_types={"keywords": "multiselect"},
        select_value_ids={("Case", "keywords"): {"Alpha": "u1", "Beta": "u2", "Gamma": "u3"}},
    )
    assert updates[0]["metadata"]["keywords"] == [{"value": "u1"}, {"value": "u3"}]


# --- relationship targets and single-value selects ----------------------------


def test_apply_updates_write_a_relationship_as_target_ids() -> None:
    """A relationship stores ``[{"value": <sharedId>}]``; the proposal is used as-is."""
    row = _s(property_name="related", proposed=[{"value": "a"}, {"value": "b"}])
    updates = build_apply_updates([row], property_types={"related": "relationship"})
    assert updates[0]["metadata"]["related"] == [{"value": "a"}, {"value": "b"}]


def test_apply_updates_write_the_operators_relationship_selection() -> None:
    """Adding a target and dropping a proposed one writes exactly the new set."""
    row = _s(property_name="related", proposed=[{"value": "a"}, {"value": "b"}])
    row = row.model_copy(update={"selected_values": ["a", "c"]})
    updates = build_apply_updates([row], property_types={"related": "relationship"})
    assert updates[0]["metadata"]["related"] == [{"value": "a"}, {"value": "c"}]


def test_apply_updates_drop_a_rejected_relationship_target() -> None:
    row = _s(property_name="related", proposed=[{"value": "a"}, {"value": "b"}])
    row = row.model_copy(update={"rejected_values": ["b"]})
    updates = build_apply_updates([row], property_types={"related": "relationship"})
    assert updates[0]["metadata"]["related"] == [{"value": "a"}]


def test_apply_updates_write_only_one_value_for_a_select() -> None:
    """An explicit multi-pick on a single-valued select collapses to its first value."""
    row = _s(property_name="topic", template_name="Case", proposed=["Alpha"])
    row = row.model_copy(update={"selected_values": ["Beta", "Gamma"]})
    updates = build_apply_updates(
        [row],
        property_types={"topic": "select"},
        select_value_ids={("Case", "topic"): {"Alpha": "u1", "Beta": "u2", "Gamma": "u3"}},
    )
    assert updates[0]["metadata"]["topic"] == [{"value": "u2"}]


def test_apply_creates_write_the_relationship_selection() -> None:
    row = _s(
        shared_id="dry-created-0",
        op="create",
        property_name="related",
        proposed=[{"value": "a"}],
        template_name="Case",
    )
    row = row.model_copy(update={"selected_values": ["x", "y"]})
    creates = build_apply_creates([row], property_types={"related": "relationship"})
    # A create runs through the entity mapper, which wraps the ids itself.
    assert creates[0]["metadata"]["related"] == ["x", "y"]


def test_apply_units_total_does_not_count_creates_twice() -> None:
    """A create row rides two payload shapes: ``build_apply_creates`` writes it,
    and ``partition_for_apply`` reports it in ``whole_entity_rows`` (its sharedId
    is a placeholder, so it cannot ride the update path). The denominator counted
    BOTH, so a create-only selection's toast read "6060 suboperations" while the
    pass ended at the correct 3030."""
    from uwazi_admin_agent.use_cases.apply_suggestions_use_case import apply_units_total

    rows = [
        _s(shared_id="dry-created-0", op="create", property_name="summary", proposed="s", template_name="DOCUMENT"),
        _s(shared_id="dry-created-0", op="create", property_name=TITLE_PROPERTY, proposed="T", template_name="DOCUMENT"),
    ]
    creates = build_apply_creates(rows)
    _property_rows, whole = partition_for_apply(rows)
    assert len(whole) == 2  # both create rows are reported as whole-entity rows

    total = apply_units_total([], creates, whole)

    assert total == sum(payload_units(create) for create in creates) == 2


def test_apply_units_total_still_counts_other_whole_entity_rows() -> None:
    from uwazi_admin_agent.use_cases.apply_suggestions_use_case import apply_units_total

    rows = [
        _s(shared_id="dry-created-0", op="create", property_name="summary", proposed="s", template_name="DOCUMENT"),
        _s(shared_id="s1", op="delete", property_name=None, proposed=None),
    ]
    creates = build_apply_creates(rows)
    _property_rows, whole = partition_for_apply(rows)

    total = apply_units_total([], creates, whole)

    # The create payload is counted by ITS OWN units (the metadata row plus the
    # generated fallback title — exactly what _write advances), and the delete
    # row adds one. The create row is NOT counted again as a whole-entity row.
    assert total == sum(payload_units(create) for create in creates) + 1 == 3


# --- post_apply_current_values (issue #26) -----------------------------------
#
# After a write lands, Uwazi holds the written value. The review row's CURRENT
# column reads current_value, so it must be updated to what the Run wrote; the
# old code kept the pre-run value and an applied row displayed "Current —,
# Suggestion 2025".


def test_post_apply_current_values_writes_the_payload_value() -> None:
    row = _s(shared_id="s1", language="en", property_name="year", proposed="2025")
    row = row.model_copy(update={"id": 7})
    payload = {"shared_id": "s1", "language": "en", "metadata": {"year": [{"value": "2025", "language": "en"}]}}
    assert post_apply_current_values([row], [payload]) == [(7, [{"value": "2025", "language": "en"}], True)]


def test_post_apply_current_values_reads_the_rows_own_language() -> None:
    row_en = _s(shared_id="s1", language="en", property_name="notes", proposed="hello").model_copy(update={"id": 1})
    row_fr = _s(shared_id="s1", language="fr", property_name="notes", proposed="bonjour").model_copy(update={"id": 2})
    payloads = [
        {"shared_id": "s1", "language": "en", "metadata": {"notes": [{"value": "hello", "language": "en"}]}},
        {"shared_id": "s1", "language": "fr", "metadata": {"notes": [{"value": "bonjour", "language": "fr"}]}},
    ]
    values = post_apply_current_values([row_en, row_fr], payloads)
    assert values == [
        (1, [{"value": "hello", "language": "en"}], True),
        (2, [{"value": "bonjour", "language": "fr"}], True),
    ]


def test_post_apply_current_values_uses_labels_for_select_rows() -> None:
    """The payload carries thesaurus uuids; the Current cell must stay readable."""
    row = _s(shared_id="s1", language=None, property_name="document_type", proposed=["Treaty"]).model_copy(update={"id": 3})
    payload = {"shared_id": "s1", "language": "en", "metadata": {"document_type": [{"value": "uuid-1"}]}}
    assert post_apply_current_values([row], [payload], {"document_type": "select"}) == [(3, ["Treaty"], True)]


def test_post_apply_current_values_skips_creates_and_whole_entity_rows() -> None:
    create_row = _s(shared_id="dry-created-1", op="create", property_name="year", proposed="2025").model_copy(
        update={"id": 4}
    )
    delete_row = _s(shared_id="s1", op="delete", property_name=None).model_copy(update={"id": 5})
    assert post_apply_current_values([create_row, delete_row], []) == []


def test_post_apply_current_values_uses_the_payload_title_for_a_title_row() -> None:
    row = _s(shared_id="s1", language=None, property_name=TITLE_PROPERTY, proposed="New title").model_copy(update={"id": 6})
    payload = {"shared_id": "s1", "language": "en", "title": "New title", "metadata": {}}
    assert post_apply_current_values([row], [payload]) == [(6, "New title", True)]
