"""Isolated unit tests for the script-generation system prompt.

Per ``AGENTS.md``: no mocks/stubs, no network. The system prompt is a module-level
string; these are pure string-presence regression tests so the pinned
``query_entities`` return-access forms, the entity/metadata shape, the
``query_entities_full`` bulk-read contract, the dummy-spec rules, and the
no-op-on-change-prompt instruction cannot be silently dropped by a future
edit. The bugs they prevent:
- the LLM wrote ``res["summary"]["shared_ids"]`` (subscript) when the search
  result is an OBJECT (``res.summary.shared_ids`` - attribute), raising
  ``TypeError: 'AgentEntitySummary' object is not subscriptable``;
- the LLM grouped/deduped by ``d["metadata"]`` (a dict) or
  ``d["metadata"][prop]`` (a list), raising ``TypeError: unhashable type:
  'list'/'dict'`` (metadata values are ALWAYS arrays);
- the LLM put guessed thesaurus labels (``"draft"``, ``"final"``) in the
  dummy_spec, so Uwazi rejected dummy creation and validation could not run.
"""

from uwazi_admin_agent.use_cases.system_prompt import SYSTEM_PROMPT


def test_prompt_lists_random_in_bound_stdlib() -> None:
    """`random` is bound in the exec namespace; the prompt's stdlib list must name it
    so the LLM uses `random.randint/choice` for 'fill with random information'
    creates instead of reaching for `__import__` or a hand-rolled pseudo-random."""
    assert "`random`" in SYSTEM_PROMPT


def test_prompt_pins_datetime_is_the_module() -> None:
    """The bound `datetime` is the MODULE, not the class. The prompt must pin the
    correct idiom (`datetime.datetime.now()`) and call out the WRONG forms that
    raise AttributeError (`datetime.datetime.datetime...`) and the
    module-has-no-`now` form (`datetime.now()`) - the LLM confused both in live
    runs."""
    assert "`datetime` is the MODULE" in SYSTEM_PROMPT
    assert "datetime.datetime.now()" in SYSTEM_PROMPT
    assert "datetime.timedelta(days=3)" in SYSTEM_PROMPT
    assert "datetime.now()" in SYSTEM_PROMPT  # called out as WRONG
    assert "datetime.datetime.datetime.now()" in SYSTEM_PROMPT  # called out as WRONG


def test_prompt_teaches_schema_inspection_before_writing() -> None:
    """The prompt must direct the LLM to inspect the template (property names/types/
    required/thesaurus_name) and thesauri (exact labels) BEFORE writing a
    create/update script - the capability gap that caused guessed property names."""
    assert "SCHEMA INSPECTION FIRST" in SYSTEM_PROMPT
    assert "get_templates_by_names" in SYSTEM_PROMPT
    assert "get_thesauris_by_names" in SYSTEM_PROMPT
    assert "list_templates" in SYSTEM_PROMPT
    assert "list_thesauri" in SYSTEM_PROMPT
    assert "not a valid thesaurus label" in SYSTEM_PROMPT


def test_prompt_has_create_tasks_section() -> None:
    """A CREATE TASKS section must exist and pin the create shape: inspect first,
    build dicts with `metadata` arrays, call `create_entities`, set `result`."""
    assert "CREATE TASKS" in SYSTEM_PROMPT
    assert "create_entities(list_of_dicts, language)" in SYSTEM_PROMPT
    # Create must use inspected property names, never guess.
    assert "not defined in template" in SYSTEM_PROMPT


def test_prompt_pins_search_result_attribute_access() -> None:
    """The prompt must show the correct ATTRIBUTE access form for search modes."""
    assert "res.summary.shared_ids" in SYSTEM_PROMPT
    assert "res.examples" in SYSTEM_PROMPT
    # The ids-only paths (RETURN ACCESS example, CREATE Scenario B) keep
    # teaching the attribute form.
    assert SYSTEM_PROMPT.count("summary.shared_ids") >= 2


def test_prompt_forbids_subscript_on_search_result() -> None:
    """The prompt must explicitly call out the WRONG subscript form that raises
    TypeError, so the LLM stops writing dict-subscript access."""
    assert 'res["summary"]' in SYSTEM_PROMPT
    assert 'res.summary["shared_ids"]' in SYSTEM_PROMPT
    assert "TypeError" in SYSTEM_PROMPT


def test_prompt_pins_by_ids_dict_subscript_access() -> None:
    """``by_ids`` returns a list[dict]; the prompt must show subscript access there
    (the opposite of the search-result object case)."""
    assert 'd["shared_id"]' in SYSTEM_PROMPT
    assert 'd["metadata"]' in SYSTEM_PROMPT
    assert "list[dict]" in SYSTEM_PROMPT


def test_prompt_reinforces_attribute_access_in_merge_sections() -> None:
    """The MERGE TASKS and MULTI-GROUP MERGE recipes must fetch full dicts via
    the ONE-CALL `query_entities_full` (a subscript list[dict]) and must warn
    against the search-then-`by_ids` refetch - the pattern that made bulk
    scripts re-fetch one entity PER HTTP request."""
    assert "query_entities_full(mode='by_text', search_term=<title>)" in SYSTEM_PROMPT
    assert "query_entities_full(mode='by_template', template_name=<T>)" in SYSTEM_PROMPT
    assert "one HTTP request PER" in SYSTEM_PROMPT
    assert "one entity PER HTTP REQUEST" in SYSTEM_PROMPT
    assert "ATTRIBUTE access" in SYSTEM_PROMPT


def test_prompt_declares_query_entities_full_helper() -> None:
    """The sandbox contract must declare `query_entities_full` with its exact
    signature, its three search modes (NOT by_ids), and its list[dict]
    (subscript) return shape - the bulk-read fast path that keeps generated
    scripts from paying the per-id `by_ids` refetch."""
    assert "query_entities_full(mode, language='en', limit=10000, search_term=None," in SYSTEM_PROMPT
    assert 'NOT "by_ids"' in SYSTEM_PROMPT
    assert "PREFER this over search-then-`by_ids`" in SYSTEM_PROMPT
    assert "ONE HTTP REQUEST PER ENTITY" in SYSTEM_PROMPT
    assert 'query_entities_full(mode="by_template", template_name="Judgment")' in SYSTEM_PROMPT


def test_prompt_keeps_by_ids_for_known_ids_only() -> None:
    """`by_ids` must stay documented for ids that come from elsewhere (operator-
    named, create results) - not as the bulk refetch of a search's own ids."""
    assert 'dicts = query_entities(mode="by_ids", shared_ids=ids)' in SYSTEM_PROMPT
    assert "ids that come from" in SYSTEM_PROMPT


# --- Entity / metadata shape (Fix A) -----------------------------------------


def test_prompt_states_metadata_values_are_arrays() -> None:
    """`d["metadata"]` is `{prop: [values]}` - every value is a list. The prompt
    must state this so the LLM does not treat a metadata value as a scalar."""
    assert "property_name: [values]" in SYSTEM_PROMPT
    assert "every property's value is an ARRAY (list)" in SYSTEM_PROMPT


def test_prompt_forbids_grouping_by_metadata_dict_or_list() -> None:
    """Grouping by `d["metadata"]` (dict) or `d["metadata"][prop]` (list) raises
    `TypeError: unhashable type`. The prompt must call out both WRONG forms so the
    LLM groups by a scalar (title) instead."""
    assert 'groups.setdefault(d["metadata"], [])' in SYSTEM_PROMPT
    assert "unhashable type: 'dict'" in SYSTEM_PROMPT
    assert 'groups.setdefault(d["metadata"]["document_status"], [])' in SYSTEM_PROMPT
    assert "unhashable type: 'list'" in SYSTEM_PROMPT
    assert 'groups.setdefault(d["title"], [])' in SYSTEM_PROMPT


def test_prompt_teaches_string_key_dedupe() -> None:
    """Deduping value arrays must use a hashable string key (json.dumps), not the
    list/dict itself."""
    assert "json.dumps(v, sort_keys=True" in SYSTEM_PROMPT


def test_prompt_pins_shared_id_is_language_independent() -> None:
    """Uwazi uses ONE `sharedId` for every language row of an entity. The
    clarification agent asked "which shared_id is the English entity and which
    is the Spanish one?", treating the id as language-specific. The contract
    must state the real model so neither agent invents a per-language id."""
    assert "ENTITY / LANGUAGE MODEL" in SYSTEM_PROMPT
    assert "language-INDEPENDENT" in SYSTEM_PROMPT
    assert "ALL carry the SAME `sharedId`" in SYSTEM_PROMPT
    assert "NEVER ask or infer" in SYSTEM_PROMPT
    assert "which sharedId is the English entity" in SYSTEM_PROMPT


def test_prompt_pins_which_properties_are_per_language() -> None:
    """Only the free-text types are stored per language row.

    A script that looped over the instance's languages writing the same
    multiselect into each row produced one recorded change PER LANGUAGE — the
    operator then saw two suboperations for one shared value, and the second
    write replaced the first with the same value. The contract must say which
    types are per-language so the script writes a shared value ONCE.
    """
    assert "WHICH PROPERTIES ARE PER-LANGUAGE" in SYSTEM_PROMPT
    assert "`text` and\n      `richtext`" in SYSTEM_PROMPT
    assert "ONE value that is\n      SHARED by every language row" in SYSTEM_PROMPT
    assert "write it ONCE, in ONE language row" in SYSTEM_PROMPT
    assert "Do NOT loop over the instance's" in SYSTEM_PROMPT


# --- Dummy-spec rules (Fix B) ------------------------------------------------


def test_prompt_requires_exact_labels_when_thesaurus_property_needed() -> None:
    """If a non-simple property is essential, the LLM must discover its exact valid
    value/label from existing entities first - never guess."""
    assert "EXACT valid" in SYSTEM_PROMPT
    assert "never guess" in SYSTEM_PROMPT


def test_prompt_distinguishes_read_and_write_metadata_shapes() -> None:
    """The ENTITY SHAPE (arrays) is the READ shape from by_ids; the WRITE shape for
    single-value properties is a SCALAR. The prompt must say so explicitly so the
    LLM stops wrapping single-value properties in arrays on create/update."""
    assert "ARRAY shape above is the READ shape" in SYSTEM_PROMPT
    assert "METADATA WRITE SHAPE" in SYSTEM_PROMPT


def test_prompt_pins_date_write_shape_is_scalar_not_array() -> None:
    """A `date` property on write takes a SCALAR ISO string; the platform coerces it
    to a numeric timestamp. Wrapping it in an array (`["2020-01-01"]`) leaves the
    string intact and Uwazi rejects it with `must have numeric timestamp values,
    got str` - the exact live failure on create-entities.yaml. The prompt must pin
    the scalar form and call out the WRONG array form with the live error."""
    assert "`date`" in SYSTEM_PROMPT and '"YYYY-MM-DD"' in SYSTEM_PROMPT
    assert "must have numeric timestamp values, got str" in SYSTEM_PROMPT
    assert "do NOT wrap" in SYSTEM_PROMPT and "a single date in an array" in SYSTEM_PROMPT


def test_prompt_pins_select_write_shape_is_scalar_not_array() -> None:
    """A single `select` property on write takes a SCALAR thesaurus label, not
    `["label"]`. The mapper rejects an array."""
    assert "`select`" in SYSTEM_PROMPT
    assert 'SCALAR thesaurus label, NOT `["label"]`' in SYSTEM_PROMPT


def test_prompt_create_tasks_uses_write_shape_not_array_shape() -> None:
    """The CREATE TASKS section must direct the LLM to the WRITE SHAPE (scalars for
    single-value types) and must NOT repeat the old 'every value is an ARRAY'
    instruction for create values (that caused the date failure)."""
    assert "Follow the METADATA WRITE SHAPE" in SYSTEM_PROMPT
    assert 'date`->`"YYYY-MM-DD"` (SCALAR string, NOT `["YYYY-MM-DD"]`' in SYSTEM_PROMPT


# --- No-import contract (import random / import datetime) -------------------


def test_prompt_forbids_importing_bound_modules_with_example() -> None:
    """The LLM wrote `import random` at the top of the emitted script even though
    the bound modules are already injected and the static gate rejects import
    lines before exec. The prompt must call out the concrete WRONG `import random`
    / `import datetime` lines and require ZERO import lines."""
    assert "import random" in SYSTEM_PROMPT  # the WRONG example
    assert "import datetime" in SYSTEM_PROMPT
    assert "the static gate rejects the script before it runs" in SYSTEM_PROMPT
    assert "ZERO `import` lines" in SYSTEM_PROMPT


# --- Dummy-spec excludes date-family; create-task needs >=1 dummy -----------


def test_prompt_has_extraction_tasks_section() -> None:
    """An EXTRACTION TASKS section must exist and pin the sample-derived shape:
    author via the tool, embed VERBATIM, per-entity fetch, decode, unmatched ->
    untouched."""
    for token in (
        "EXTRACTION TASKS",
        "author_html_extractor",
        "VERBATIM",
        "get_entity_files",
        "get_file_bytes",
        "htmlextract",
        "extract(html, ctx)",
    ):
        assert token in SYSTEM_PROMPT, token


def test_prompt_extraction_leaves_unmatched_untouched() -> None:
    """`extract` returning None must leave the entity untouched (hard rule 3)."""
    assert "LEAVE THE ENTITY UNTOUCHED" in SYSTEM_PROMPT


def test_prompt_extraction_reports_match_counts() -> None:
    """`result` must report scanned/fetched/matched/unmatched/missing counts so a
    low match rate is visible before execute."""
    assert "missing-files" in SYSTEM_PROMPT
    assert "unmatched" in SYSTEM_PROMPT


def test_prompt_pins_htmlextract_import_is_wrong() -> None:
    """The prompt must call out `import html` as WRONG (raises ImportError)."""
    assert "import html" in SYSTEM_PROMPT


def test_prompt_documents_file_helper_validation_noop() -> None:
    """The prompt must state that the file-fetch path is live-only (dummies carry
    no files; validation uses literal HTML strings)."""
    assert "dummies carry no files" in SYSTEM_PROMPT.lower() or "dummies carry no uploaded files" in SYSTEM_PROMPT


def test_prompt_documents_non_html_limitation() -> None:
    """KNOWN LIMITATIONS must cover non-HTML files and URL attachments."""
    assert "NON-HTML" in SYSTEM_PROMPT
    assert SYSTEM_PROMPT.count("URL ATTACHMENTS") >= 2


def test_prompt_no_longer_skips_relationship_properties() -> None:
    """The old CREATE TASKS rule told the LLM to SKIP relationship properties for a
    generic 'create with random info' prompt, leaving every relationship property
    empty on a live 'fill all properties' run. That blanket SKIP must be gone."""
    assert "SKIP relationship properties" not in SYSTEM_PROMPT
    assert "relationships were not created" not in SYSTEM_PROMPT


def test_prompt_inspection_exposes_relationship_target_fields() -> None:
    """`get_templates_by_names` populates `related_template_name` +
    `relationship_type_name` for relationship properties; the SCHEMA INSPECTION block
    must name them so the LLM knows which template each relationship prop points at."""
    assert "related_template_name" in SYSTEM_PROMPT
    assert "relationship_type_name" in SYSTEM_PROMPT


def test_prompt_teaches_in_metadata_relationship_fill_not_create_relationships() -> None:
    """Filling a template's relationship PROPERTY must use the in-metadata write path
    (`metadata[rel_prop] = ["sid", ...]`), not `create_relationships` (which is for
    connections NOT tied to a property)."""
    assert "IN-METADATA" in SYSTEM_PROMPT
    assert 'metadata[rel_prop] = ["sid", ...]' in SYSTEM_PROMPT
    assert "NOT tied to a property" in SYSTEM_PROMPT


def test_prompt_teaches_scenario_a_reads_minted_shared_ids_from_results() -> None:
    """Scenario A must collect the just-created shared_ids from the create_entities
    result list (`r["shared_id"]` for successful `r`), not assume any pre-populated
    variable."""
    assert 'r["shared_id"]' in SYSTEM_PROMPT
    assert 'r["success"]' in SYSTEM_PROMPT


def test_prompt_teaches_scenario_a_small_subset_and_pool_guard() -> None:
    """The random subset per entity must be small (capped via min(5, len(pool)-1))
    and the script must guard len(pool) < 2 (can't wire to others)."""
    assert "random.sample(pool, k)" in SYSTEM_PROMPT
    assert "min(5, len(pool))" in SYSTEM_PROMPT
    assert "len(pool) < 2" in SYSTEM_PROMPT


def test_prompt_teaches_scenario_b_cross_template_query_existing() -> None:
    """Scenario B (related_template_name != the created template) queries the
    related template's existing entities via by_template and sets the subset in the
    CREATE metadata directly (one-phase)."""
    assert "Scenario B" in SYSTEM_PROMPT
    assert "CROSS-TEMPLATE TO EXISTING" in SYSTEM_PROMPT
    assert 'mode="by_template"' in SYSTEM_PROMPT
    assert "directly in the CREATE dict" in SYSTEM_PROMPT


def test_prompt_teaches_scenario_b_empty_pool_guard() -> None:
    """Scenario B must guard an empty pool (leave unset + flag) and never
    `random.sample([], k)` (raises ValueError)."""
    assert "EMPTY" in SYSTEM_PROMPT
    assert "ValueError: sample larger than population" in SYSTEM_PROMPT


def test_prompt_declares_the_parallel_bulk_helpers() -> None:
    """The sandbox contract must declare the three parallel WRITE helpers with the
    same contracts as their sequential twins, so bulk scripts use them instead of
    hand-rolling chunked sequential loops."""
    assert "PARALLEL BULK HELPERS" in SYSTEM_PROMPT
    assert "update_entities_parallel(entities_dicts, language='en')" in SYSTEM_PROMPT
    assert "create_entities_parallel(entities_dicts, language='en')" in SYSTEM_PROMPT
    assert "create_relationships_parallel(relationships_dicts, language='en')" in SYSTEM_PROMPT


def test_prompt_declares_the_parallel_bulk_read_helpers() -> None:
    """The two bulk READ helpers must be declared with their DICT return shapes
    (subscript, not attribute) — the shape the extraction idiom reads."""
    assert "get_entity_files_parallel(shared_ids, language=None)" in SYSTEM_PROMPT
    assert "get_file_bytes_parallel(filenames)" in SYSTEM_PROMPT
    assert "`{shared_id: [file dicts]}`" in SYSTEM_PROMPT
    assert "`{filename: bytes_or_None}`" in SYSTEM_PROMPT


def test_prompt_teaches_auto_throttle_not_manual_concurrency() -> None:
    """The prompt must tell the LLM the helpers auto-throttle (back off toward 1 on
    complaints, climb back to 4) and that the script passes the WHOLE list in ONE
    call — never manages concurrency or chunking itself."""
    assert "AUTO-THROTTLE" in SYSTEM_PROMPT
    assert "pass the WHOLE list in ONE call" in SYSTEM_PROMPT
    assert "backs off toward 1" in SYSTEM_PROMPT
    assert "climbs back toward 4" in SYSTEM_PROMPT


def test_prompt_keeps_plain_helpers_for_server_side_bulk_ops() -> None:
    """delete/publish have no `_parallel` variant (server-side bulk); the prompt
    must say so so the LLM does not invent nonexistent helpers. move_files is the
    exception since the multi-target mover shipped: it now HAS a `_parallel`
    sibling, and the prompt must point the single-target form at it."""
    assert "Keep the PLAIN helpers" in SYSTEM_PROMPT
    assert "no `_parallel` variant exists for them" in SYSTEM_PROMPT
    assert "`move_files_to_entity` stays the SINGLE-target form" in SYSTEM_PROMPT


def test_prompt_extraction_recipe_uses_the_parallel_helpers() -> None:
    """The EXTRACTION TASKS recipe must fetch files through the bulk helpers (one
    call per pass, not per entity) and apply updates in ONE parallel call."""
    assert "get_entity_files_parallel(shared_ids, language)" in SYSTEM_PROMPT
    assert 'get_file_bytes_parallel([f["filename"] for f in html_files])' in SYSTEM_PROMPT
    assert "update_entities_parallel(updates, language)" in SYSTEM_PROMPT


def test_prompt_declares_the_parallel_file_move_helper() -> None:
    """The parallel file-move helper must be declared with its moves-list shape,
    per-move result dicts, and the one-move-per-target ValueError guard — the
    contract merge scripts batch against instead of looping the sequential
    helper group by group."""
    assert "move_files_to_entity_parallel(moves, language='en')" in SYSTEM_PROMPT
    assert '{"from_shared_ids": [<source ids>], "to_shared_id": <target id>}' in SYSTEM_PROMPT
    assert '{"to_shared_id": ..., "moved": N, "failed": M, "skipped": K}' in SYSTEM_PROMPT
    assert "at most ONE move per call" in SYSTEM_PROMPT
    assert "raises ValueError" in SYSTEM_PROMPT


def test_prompt_teaches_the_file_move_skips_duplicate_files() -> None:
    """Both move helpers must teach that a file whose bytes are already on the
    target is SKIPPED (counted in `skipped`), not re-uploaded — merging N
    duplicate entities that share the same files must leave ONE copy of each
    unique file, not N (the live multiplication incident: a merged target came
    out with the same document 4 times, 1 English + 3 Spanish copies)."""
    assert "A file whose BYTES" in SYSTEM_PROMPT
    assert "SKIPPED as a duplicate" in SYSTEM_PROMPT
    assert "multiply their shared files" in SYSTEM_PROMPT
    assert "`skipped`" in SYSTEM_PROMPT


def test_prompt_merge_recipe_moves_files_through_the_parallel_helper() -> None:
    """MERGE TASKS step 4 must move files via the parallel helper (a single-group
    merge is ONE move) and keep the update -> move -> delete ordering pinned —
    the ordering the revert semantics (target snapshot pre-move, source bytes
    captured pre-delete) rely on."""
    assert 'move_files_to_entity_parallel([{"from_shared_ids": [<source ids>],' in SYSTEM_PROMPT
    assert "a single-group merge is ONE" in SYSTEM_PROMPT
    assert "update target metadata -> move files -> delete sources" in SYSTEM_PROMPT
    assert "before moving its files (its bytes are torn down on delete)" in SYSTEM_PROMPT


def test_prompt_merge_recipe_does_not_duplicate_the_row_with_an_info_summary() -> None:
    """A successful merge must not add an explanatory info row.

    The merge operation already shows the target's property changes, the moved
    files and the source deletes, so an ``add_info`` restating them is noise —
    and the conversion drops it anyway. Info stays only for kept failures/skips.
    """
    assert "Do NOT call `add_info` for a successful merge" in SYSTEM_PROMPT
    assert "a plain info row would be dropped anyway" in SYSTEM_PROMPT
    assert "`keep=True` info row ONLY for a failure/skip" in SYSTEM_PROMPT


def test_prompt_file_only_append_is_a_move_without_a_merge_or_info_row() -> None:
    """An "add A's files to B" task must be ONE runnable copy row.

    The move is its own review row; calling update_entities (no metadata change),
    delete_entities (the source must stay) or add_info (restating the copy)
    would either do unrequested work or hide the only runnable operation.
    """
    assert "FILE-ONLY APPEND" in SYSTEM_PROMPT
    assert "is a file copy, never a merge" in SYSTEM_PROMPT
    assert "the move itself becomes a runnable review\nrow" in SYSTEM_PROMPT


def test_prompt_teaches_move_plus_delete_is_one_operation_without_a_target_write() -> None:
    """A merge may skip the target write when the metadata is already identical.

    The copy and the source deletes are still ONE atomic operation, never two
    independently runnable rows: running a delete alone would lose the files.
    """
    assert "NO-OP TARGET METADATA" in SYSTEM_PROMPT
    assert "with or without a target write" in SYSTEM_PROMPT
    assert "running a delete alone would\ndestroy the source's bytes before they are copied" in SYSTEM_PROMPT
    assert "whether or not the target metadata also changes" in SYSTEM_PROMPT


def test_prompt_says_plain_info_rows_are_dropped_beside_changes() -> None:
    """A change plan must explain itself; info is only for cross-entity notes.

    The review conversion drops plain info rows whenever the same script records
    changes, so the model is told not to add a summary row and to report per-entity
    skips with ``record_skipped`` instead of an info paragraph.
    """
    assert "add_info(title, children=None, keep=False)" in SYSTEM_PROMPT
    assert "info rows are DROPPED automatically" in SYSTEM_PROMPT
    assert "record_skipped(shared_id, reason, title=''" in SYSTEM_PROMPT
    assert "`add_info(..., keep=True)` ONLY for a cross-entity summary" in SYSTEM_PROMPT


def test_prompt_requires_the_failed_input_on_every_skip_record() -> None:
    """A skip without provenance hides the text that failed.

    The extended signature takes ``basis``/``context``; the metadata-source recipe
    and the extraction steps must ask for one of them on the same call, otherwise
    the row shows only the failure sentence and the entity window loads a document
    the task never read.
    """
    assert (
        "record_skipped(shared_id, reason, title='', template_name=None, detail=None, basis=None, context=None)"
        in SYSTEM_PROMPT
    )
    assert "`basis=[<source property>, ...]`" in SYSTEM_PROMPT
    assert "`context=<exact passage>`" in SYSTEM_PROMPT
    assert "`record_skipped(..., basis=[prop])`" in SYSTEM_PROMPT
    assert "`context=<the passage you read>`" in SYSTEM_PROMPT


def test_prompt_multi_group_merge_batches_the_three_bulk_calls() -> None:
    """MULTI-GROUP MERGE must collect per-group work in the discovery loop and
    then apply the whole merge as ONE update_entities_parallel call, ONE
    move_files_to_entity_parallel call, and ONE delete_entities call — in that
    exact order."""
    assert "Collect ONLY" in SYSTEM_PROMPT
    assert "update_entities_parallel(all_target_updates, language)" in SYSTEM_PROMPT
    assert "move_files_to_entity_parallel(all_moves, language)" in SYSTEM_PROMPT
    assert "delete_entities(all_source_ids)" in SYSTEM_PROMPT
    assert "Never delete a source before its group's move completed." in SYSTEM_PROMPT


def test_prompt_declares_the_dedupe_files_helper() -> None:
    """The cleanup helper must be declared with its shared_ids contract, the
    per-entity result shape (duplicates/deleted/failed/kept_cited), and the
    one-entity-per-call ValueError guard — mirroring the move helper's
    declaration style so bulk cleanup scripts batch into ONE call."""
    assert "dedupe_entity_files_parallel(shared_ids, language=None)" in SYSTEM_PROMPT
    assert '{"shared_id": ..., "duplicates": N, "deleted": M,' in SYSTEM_PROMPT
    assert '"kept_cited": J}' in SYSTEM_PROMPT
    assert "at most ONCE per call" in SYSTEM_PROMPT
    assert "duplicated id raises ValueError" in SYSTEM_PROMPT


def test_prompt_teaches_dedupe_kind_separation_and_keep_first() -> None:
    """Documents and attachments must dedupe SEPARATELY (same bytes in the
    document slot vs. an attachment slot are different rows), and the keeper
    is the FIRST copy in the raw order — the pinned keep-rule."""
    assert "Documents and attachments dedupe" in SYSTEM_PROMPT
    assert "the FIRST copy in the entity's raw order is the" in SYSTEM_PROMPT


def test_prompt_teaches_dedupe_never_deletes_unconfirmable_or_last_copies() -> None:
    """The no-loss contract: only byte-identical duplicates are deleted; a
    same-named but different file is KEPT, unfetchable bytes are KEPT, and
    every delete leaves a byte-identical survivor on the same entity."""
    assert "Only byte-identical duplicates are ever deleted" in SYSTEM_PROMPT
    assert "a file whose bytes cannot be fetched is" in SYSTEM_PROMPT
    assert "every delete leaves a byte-identical survivor on" in SYSTEM_PROMPT


def test_prompt_teaches_cleanup_keeps_cited_copies() -> None:
    """Uwazi tears down connections citing a deleted file (files.delete →
    connections.delete); the prompt must teach that a relationship-cited
    duplicate is NEVER deleted but kept and counted — a leftover duplicate is
    cosmetic, a torn-down reference is a loss."""
    assert "A copy that one of the entity's relationships cites is" in SYSTEM_PROMPT
    assert "counted in `kept_cited`" in SYSTEM_PROMPT
    assert "operator may need to rewire those by hand" in SYSTEM_PROMPT


def test_prompt_declares_the_explicit_file_deletion_helper() -> None:
    """The explicit deletion helper must be declared with its deletions
    contract (precise file_id form + name convenience), the per-entity
    result shape (requested/deleted/failed/refused/refusals), the cited
    refusal, and the ambiguity refusal with candidates — never a guess."""
    assert "delete_entity_files_parallel(deletions, language=None)" in SYSTEM_PROMPT
    assert '{"shared_id": ..., "file_id": ...}' in SYSTEM_PROMPT
    assert '"refused": J' in SYSTEM_PROMPT
    assert "REFUSED by default" in SYSTEM_PROMPT
    assert "REFUSED with the candidate file ids" in SYSTEM_PROMPT


def test_prompt_has_file_deletion_tasks_recipe() -> None:
    """FILE DELETION TASKS must exist and pin the no-guessing workflow:
    discover via get_entity_files(_parallel), build explicit file_id
    deletions, ONE delete call, and an honest result reporting failures AND
    refusals — plus the dry-run-first review of delete_file + refuse_file
    records."""
    assert "FILE DELETION TASKS" in SYSTEM_PROMPT
    assert 'NEVER guess which file is "the primary document"' in SYSTEM_PROMPT
    assert "FOUR same-named document rows" in SYSTEM_PROMPT
    assert "delete_entity_files_parallel(\n   deletions, language)" in SYSTEM_PROMPT
    assert "op refuse_file" in SYSTEM_PROMPT
    assert "honest summary: files deleted, FAILED deletes, and" in SYSTEM_PROMPT


def test_prompt_pins_file_kind_terminology_mapping() -> None:
    """The live "supporting files" incident (an "all supporting files" prompt
    deleted primary + supporting): the prompt must PIN the operator's words to
    the file dicts' `kind` — "primary document(s)" = the documents array =
    kind "document"; "supporting file(s)" = uploaded attachments = kind
    "attachment" — in both the get_entity_files declaration and FILE DELETION
    TASKS, so a class-naming prompt can never target the wrong kind."""
    assert '"primary document(s)" = the entity\'s `documents`' in SYSTEM_PROMPT
    assert '`kind == "document"`' in SYSTEM_PROMPT
    assert "entity's UPLOADED attachments = file dicts with" in SYSTEM_PROMPT
    assert '`kind == "attachment"`' in SYSTEM_PROMPT
    assert '"document" = a PRIMARY document' in SYSTEM_PROMPT  # get_entity_files declaration
    assert '"attachment" = a SUPPORTING file' in SYSTEM_PROMPT


def test_prompt_teaches_class_deletion_by_kind_filter() -> None:
    """When the operator names a CLASS ("remove all the supporting files of
    entity X"), the script must filter the discovery BY kind and build the
    deletions ONLY from that kind — the worked example pins the exact
    comprehension the incident prompt needed, and the red-flag sentence says
    what the confusion looks like."""
    assert "CLASS DELETIONS" in SYSTEM_PROMPT
    assert "filter the discovery BY\n`kind`" in SYSTEM_PROMPT
    assert 'for f in files if f["kind"] == "attachment"' in SYSTEM_PROMPT
    assert "must NEVER mix kinds" in SYSTEM_PROMPT
    assert "exactly the class confusion the" in SYSTEM_PROMPT


def test_prompt_requires_per_kind_result_breakdown() -> None:
    """The result summary must break the deleted count down PER KIND so the
    operator sees WHICH class was hit — the reviewability backstop that would
    have exposed the "supporting files" run deleting documents."""
    assert "down PER KIND (documents vs attachments)" in SYSTEM_PROMPT
    assert "(3 attachments, 1 document)" in SYSTEM_PROMPT


def test_prompt_has_cleanup_tasks_recipe() -> None:
    """CLEANUP TASKS must exist with the discover-then-one-call shape:
    query_entities_full collects all_ids, ONE dedupe_entity_files_parallel
    call cleans them, and result reports kept/deleted per the counters — no
    hand-rolled duplicate detection in the script (the helper decides by
    exact bytes)."""
    assert "CLEANUP TASKS" in SYSTEM_PROMPT
    assert "dedupe_entity_files_parallel(all_ids," in SYSTEM_PROMPT
    assert "the helper decides per entity by exact bytes" in SYSTEM_PROMPT
    assert "clean entity is a safe no-op for it" in SYSTEM_PROMPT
    assert "deleted 58 redundant" in SYSTEM_PROMPT  # the honest-summary example


def test_prompt_flags_v2_text_reference_residual_risk() -> None:
    """V2 text references to a deleted duplicate are torn down with it and are
    not visible to the script — the residual risk the dry-run review covers;
    the limitation must stay pinned so it is not silently dropped."""
    assert "V2 text references to a" in SYSTEM_PROMPT
    assert "NOT visible to the script" in SYSTEM_PROMPT


def test_prompt_documents_the_llm_helpers() -> None:
    """Prediction passes must batch LLM work through `llm_map`; the prompt must
    forbid `llm_complete`, document the one-output-per-input contract, and pin
    the clean-halt budget rule so the LLM does not retry after the budget stops
    the pass."""
    assert "llm_complete(instruction, text) — FORBIDDEN" in SYSTEM_PROMPT
    assert "llm_map(instruction, items)" in SYSTEM_PROMPT
    assert "ONE OUTPUT PER" in SYSTEM_PROMPT
    assert "ALWAYS batch this way" in SYSTEM_PROMPT
    assert "never once per entity" in SYSTEM_PROMPT
    assert "one-item literal list" in SYSTEM_PROMPT
    assert "BUDGET (CRITICAL)" in SYSTEM_PROMPT
    assert "never retry inside a loop" in SYSTEM_PROMPT
    assert "the pass STOPS" in SYSTEM_PROMPT


def test_prompt_explains_subset_scoping_via_discovery() -> None:
    """A subset prediction pass works by filtering discovery results, so the
    prompt must say so — otherwise a script with hardcoded ids is unknowingly
    unscopable and the operator's cost estimate is wrong."""
    assert "records only that slice's rows" in SYSTEM_PROMPT


def test_prompt_isolates_per_entity_failures() -> None:
    """One entity's failure must not abort the whole pass. The prompt must pin
    the per-entity try/except pattern, forbid an untranslated fallback, keep the
    batched write outside the loop, and require a skipped row per failure."""
    assert "PER-ENTITY FAILURE ISOLATION" in SYSTEM_PROMPT
    assert "one bad entity must NOT lose the whole pass" in SYSTEM_PROMPT
    assert 'record_skipped(d["shared_id"], "extraction_error"' in SYSTEM_PROMPT
    assert "NEVER fall back to the" in SYSTEM_PROMPT
    assert "Do NOT wrap discovery" in SYSTEM_PROMPT
    assert "must propagate" in SYSTEM_PROMPT  # LLM budget halts are not entity failures


# --- textmatch / dateparse boundaries; strategy benchmark --------------------


def test_prompt_documents_the_textmatch_namespace() -> None:
    """A generated script calls `textmatch.*` by bare name; the prompt must list the
    members and the 0..100 scale, or the LLM hand-rolls normalisation (and calls
    `rapidfuzz` directly, which is not bound)."""
    for token in (
        "textmatch",
        "textmatch.wratio",
        "textmatch.rank",
        "textmatch.best",
        "score_cutoff",
    ):
        assert token in SYSTEM_PROMPT, token


def test_prompt_documents_the_dateparse_namespace_and_its_refusal() -> None:
    """The date helper must be documented WITH its refusal semantics: a generic
    fuzzy parser invents dates out of prose, and a fabricated date is a real write."""
    for token in (
        "dateparse",
        "dateparse.parse",
        "dateparse.find",
        "LEAVE THE ENTITY UNTOUCHED",
        "FABRICATED",
    ):
        assert token in SYSTEM_PROMPT, token


def test_prompt_names_textmatch_and_dateparse_as_bound_stdlib() -> None:
    """Both namespaces are in `_STDLIB`; the prompt's 'also bound' list must not
    imply only `htmlextract` exists (the LLM would try `import rapidfuzz`)."""
    assert "`textmatch` and `dateparse`" in SYSTEM_PROMPT


def test_prompt_has_document_extraction_section() -> None:
    """Segmentation-based extraction must be documented as its own source: a PDF's
    text is NOT a supporting file, so `get_entity_files` will never see it."""
    for token in (
        "DOCUMENT EXTRACTION",
        "get_segmentation(",
        "get_segmentation_parallel",
        'seg["paragraphs"]',
    ):
        assert token in SYSTEM_PROMPT, token


def test_prompt_guards_page_caps_and_evidence_grounding() -> None:
    """Generated scripts must not widen a capped read or accept scattered tokens as a quote."""
    assert 'never fall back to `seg["text"]` or another whole-document text' in SYSTEM_PROMPT
    assert "An entity with nothing in the capped slice is" in SYSTEM_PROMPT
    assert "accept the\n       quote only when it actually occurs in the source text" in SYSTEM_PROMPT
    assert "Never treat scattered keyword tokens as proof" in SYSTEM_PROMPT
    assert "every selected value must keep its own supporting passage" in SYSTEM_PROMPT


def test_prompt_pins_the_verbatim_segment_labels() -> None:
    """`p["type"]` is Uwazi's wire LABEL ("Section header"), not its enum id.

    A live run filtered every paragraph on `{"text", "title", "section_header",
    "list"}`, kept ZERO paragraphs on documents whose segmentations were ready,
    and reported all of their entities as `no_segmentation`. The prompt must
    name the labels the API actually returns and forbid inventing one.
    """
    assert '"Section header"' in SYSTEM_PROMPT
    assert '"List item"' in SYSTEM_PROMPT
    assert "never assume a document contains a given type" in SYSTEM_PROMPT
    # And the skip reason must not be reused for a filter that kept nothing.
    assert "that is `no_match`" in SYSTEM_PROMPT


def test_prompt_offers_the_strategy_benchmark_with_the_mismatch_rule() -> None:
    """The generation agent must know it can MEASURE a strategy, and must prefer
    zero mismatches over coverage (a wrong value is written; a missing one is not)."""
    for token in (
        "benchmark_extractor",
        "known values",
        "mismatched",
        "accuracy",
    ):
        assert token in SYSTEM_PROMPT, token


def test_prompt_enforces_plan_kind_and_rejects_info_only_change_plans() -> None:
    """The intent declaration is what makes the review table checkable.

    The reported failure: a change request whose per-entity work failed became
    ONE info row, and the pass accepted it as a completed plan. The prompt must
    declare `plan_kind`, forbid standing in for a change with `add_info`, and say
    an uncomputable change plan must FAIL instead of faking a table.
    """
    assert "DECLARE THE PLAN KIND" in SYSTEM_PROMPT
    assert '`"changes"`' in SYSTEM_PROMPT
    assert '`"query"`' in SYSTEM_PROMPT
    assert "records ONLY `add_info` rows is REJECTED" in SYSTEM_PROMPT
    assert "DO NOT fake a plan with a summary row" in SYSTEM_PROMPT
    assert 'A `plan_kind="changes"` plan with no change row and no' in SYSTEM_PROMPT


def test_prompt_documents_explicit_no_work_evidence_for_empty_change_plans() -> None:
    """An empty target set is accepted only with explicit record_no_work evidence."""
    assert "record_no_work(title, detail=None)" in SYSTEM_PROMPT
    assert "A genuinely EMPTY change is NOT a failure" in SYSTEM_PROMPT
    assert "That explicit evidence is ACCEPTED" in SYSTEM_PROMPT
    assert "`record_no_work` row is REJECTED as a failed generation" in SYSTEM_PROMPT
    assert "A `changes` plan with no change row, no skipped/matched row and no" in SYSTEM_PROMPT


def test_prompt_query_example_uses_the_real_query_entities_full_contract() -> None:
    """`query_entities_full` requires `mode` and returns list[dict].

    The documented example used `query_entities_full(text=...)["examples"]`,
    which raises TypeError on the first read of a query plan (and the `examples`
    shape belongs to `query_entities`).
    """
    assert 'query_entities_full(mode="by_text", search_term="budget")' in SYSTEM_PROMPT
    assert 'query_entities_full(text="budget")["examples"]' not in SYSTEM_PROMPT
    assert 'never read `["examples"]`' in SYSTEM_PROMPT


def test_prompt_extraction_recipe_does_not_fetch_entities_twice() -> None:
    """The per-entity ctx comes from the dict the discovery loop already holds.

    The recipe referenced an unbound `sid` and told the model to refetch via
    `by_ids` (one HTTP request per entity), contradicting its own bulk-read rule.
    """
    assert 'files_by_id[d["shared_id"]]' in SYSTEM_PROMPT
    assert "NOT a `by_ids`" in SYSTEM_PROMPT


def test_prompt_treats_an_explicit_entity_limit_as_binding() -> None:
    """A "only the first 5" prompt must record at most 5 changes.

    The reported run asked for 5 entities and planned 448: the limit reached the
    prompt but the contract never said it was binding, so the model treated it as
    context. A scope decision is not a hint.
    """
    assert "AN EXPLICIT LIMIT IN THE PROMPT IS BINDING" in SYSTEM_PROMPT
    assert "dicts[:5]" in SYSTEM_PROMPT
    assert "A limit is NOT a filter" in SYSTEM_PROMPT


def test_prompt_forbids_script_side_population_gates_for_fill_tasks() -> None:
    """The harness owns a fill task's population; the script must not re-select it.

    A generated keywords script built a ``PREFER`` newest-per-layout map and a
    per-layout quota/``iteration_cap`` guard. In production the harness narrows
    discovery to its scoped population, but isolated validation evaluates one
    held-out entity at a time: the gate skipped 9 of 10 held-out entities and
    scored the run 0. The prompt must make the harness-owned population
    authoritative over quota/ranking wording in the task text.
    """
    assert "HARNESS-OWNED POPULATION" in SYSTEM_PROMPT
    assert "DO NOT RE-SELECT OR QUOTA-GATE" in SYSTEM_PROMPT
    assert "`PREFER`/rank map" in SYSTEM_PROMPT
    assert "iteration_cap" in SYSTEM_PROMPT
    assert "one held-out entity at a time" in SYSTEM_PROMPT
    assert "the harness population" in SYSTEM_PROMPT


def test_prompt_keeps_a_row_whose_proposed_value_equals_the_current_one() -> None:
    """A matching value is still a proposal row.

    The operator is asked "do you want a suggestion as well?" for the entities
    whose value already matches, so the script must be able to record those
    rows: skipping them silently would make the answered question a no-op.
    """
    assert "A ROW WHOSE PROPOSED VALUE EQUALS THE CURRENT VALUE IS STILL A ROW" in SYSTEM_PROMPT
    assert "Do NOT skip an entity because the value you would propose is already" in SYSTEM_PROMPT
    assert "records a row for EVERY entity in the set, matching ones" in SYSTEM_PROMPT


def test_prompt_scopes_the_skip_to_an_explicit_operator_request() -> None:
    """Skipping the matching rows is allowed ONLY when the operator asked for
    the differing ones — that is a scope decision about WHICH ROWS to propose,
    not a decision about overwriting a value (the script never overwrites)."""
    assert "Skip such a row ONLY when the operator explicitly asked for" in SYSTEM_PROMPT
    assert "only the ones that differ" in SYSTEM_PROMPT
    assert "the script never overwrites anything — it proposes" in SYSTEM_PROMPT


def test_prompt_teaches_the_optional_basis_provenance_key() -> None:
    """A value inferred from the entity's own data states its source, so the
    review window can show those properties instead of the PDF."""
    assert "'basis': ['_title', 'document_ref']" in SYSTEM_PROMPT
    assert "PROVENANCE (`basis`)" in SYSTEM_PROMPT


def test_prompt_teaches_the_context_key() -> None:
    """A value read from ONE passage sends that passage with the write, so the
    review table can show it under the change row."""
    assert "'context'" in SYSTEM_PROMPT
    assert "SOURCE CONTEXT" in SYSTEM_PROMPT


def test_prompt_states_a_multivalue_proposal_is_the_complete_set() -> None:
    """Uwazi REPLACES a property's list on write, so a proposal is the whole set.

    The clarification agent used to ask what should happen to existing links
    "when this runs" — an apply-time question — because the contract never said
    that the proposal IS the final set.
    """
    assert "A MULTI-VALUE PROPOSAL IS THE COMPLETE SET" in SYSTEM_PROMPT
    assert "Uwazi replaces the property's" in SYSTEM_PROMPT
    assert "current + extracted" in SYSTEM_PROMPT


def test_prompt_covers_classification_and_metadata_extraction_contract() -> None:
    """Task prompts stay minimal; the system prompt must own the contract for
    select/multiselect/relationship classification, metadata-source extraction,
    default document strategy, and blank fallback."""
    assert "CLASSIFICATION & METADATA-EXTRACTION TASKS" in SYSTEM_PROMPT
    assert "NEVER invent an entity or pass titles" in SYSTEM_PROMPT
    assert "do NOT call `get_entity_files*` or `get_segmentation*`" in SYSTEM_PROMPT
    assert "determine the optimal extraction strategy" in SYSTEM_PROMPT
    assert "leave the suggestion\n  blank" in SYSTEM_PROMPT


def test_prompt_reserves_discovery_helpers_for_write_only_and_query_tasks() -> None:
    """A read-then-write pass MUST use for_each_entity at every size.

    HARD RULE 2 used to tell the model to "discover your target set with
    query_entities / query_entities_full" unconditionally, which contradicted
    the streaming rule below it: the generated extraction script discovered
    with query_entities_full and was refused by the materialisation gate on its
    very first planning pass.
    """
    assert "READ-THEN-WRITE over discovered entities" in SYSTEM_PROMPT
    assert "It owns discovery AND the per-entity reads" in SYSTEM_PROMPT
    assert "REFUSED by the static gate at ANY size" in SYSTEM_PROMPT
    assert "WRITE-ONLY or QUERY tasks" in SYSTEM_PROMPT


def test_prompt_scopes_direct_document_reads_to_operator_named_ids() -> None:
    """Direct get_page_text/get_segmentation is only safe for a FIXED id list.

    A read of ids returned by a discovery helper is exactly the shape the
    materialisation gate refuses; the prompt must not offer it as the small-scope
    alternative any more.
    """
    assert "ONLY when the operator's prompt NAMES the ids" in SYSTEM_PROMPT
    assert "never on ids returned by a discovery helper" in SYSTEM_PROMPT


def test_prompt_tells_the_reader_for_each_entity_is_not_only_for_huge_scopes() -> None:
    assert "USE THIS for EVERY read-then-write" in SYSTEM_PROMPT
    assert "not only huge ones" in SYSTEM_PROMPT


def test_prompt_documents_the_any_filter_as_has_a_value() -> None:
    """Uwazi's ``values=["any"]`` is the server-side "has a value" operator.

    Without it a script that needs the entities already carrying a value scans a
    whole template and post-filters in Python, which silently truncates at the
    10 000-entity window.
    """
    assert 'values=["any"]' in SYSTEM_PROMPT
    assert "HAS a value" in SYSTEM_PROMPT
    assert "select`/`multiselect`/`relationship`" in SYSTEM_PROMPT
    # The empty-value operator it complements must stay documented.
    assert 'values=["missing"]' in SYSTEM_PROMPT
