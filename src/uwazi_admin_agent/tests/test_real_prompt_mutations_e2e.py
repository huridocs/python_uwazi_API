"""Live-model prompt-mutation scenarios (``just real_test``).

A task is created through the production worker path, then the operator asks
for deep changes through the real prompt-improvement flow (clarification +
``regenerate_from_chat``) and through the task settings the review page owns:

- changing the extraction logic several ways in a row;
- changing the entity scope (custom entity-set recipe) and re-planning;
- changing the custom test-set recipe and rebuilding the frozen holdout.

After every mutation the review table reflects the new population/values and the
full prompt conversation is persisted on the task — manifest fields, durable
thread messages/versions, reconstructed chat and CSV export — so no operator
information is lost.
"""

from __future__ import annotations

import asyncio
import csv
import io

import pytest

from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    build_final_prompt_from_chat,
    reconstruct_chat,
)
from uwazi_admin_agent.domain.prompt_validation import QuestionAnswer, build_final_prompt
from uwazi_admin_agent.domain.suggestion import Suggestion
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.drivers.web.run_service import (
    append_prompt_message,
    clarify_prompt,
    ensure_prompt_thread,
    export_tasks_csv,
    get_prompt_thread,
    get_run,
    regenerate_from_chat,
    update_prompt_message_text,
    update_task_scope_text,
    update_validation_config_text,
    validation_store,
)
from uwazi_admin_agent.tests.real_support import (
    REAL_LLM_TIMEOUT_SECONDS,
    bounded,
    check_suite_budget,
    real_generate,
    suite_remaining,
)
from uwazi_admin_agent.tests.scenario_lab import LabConfig, ScenarioLab, ScenarioWorld
from uwazi_api.testing.e2e_guard import require_local_e2e_target

pytestmark = [pytest.mark.e2e, pytest.mark.real]


@pytest.fixture(autouse=True)
def _live_guard() -> None:
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    check_suite_budget()


def _live_timeout() -> float:
    check_suite_budget()
    return max(1.0, min(REAL_LLM_TIMEOUT_SECONDS, suite_remaining()))


async def _chat_mutation(
    world: ScenarioWorld,
    run_id: str,
    request: str,
) -> None:
    """Ask for one modification through the same steps the prompt chat uses.

    Records the operator request as a pending bubble, runs the clarification
    turn on the folded history, records its understanding, folds a deterministic
    answer when the clarification raised questions (the operator's answer is
    part of the request bubble), then regenerates and reconciles the table.
    """
    url = world.url
    user = world.user
    password = world.password
    detail = ensure_prompt_thread(url, run_id, user)
    thread_id = detail.thread.id
    operator = append_prompt_message(
        url,
        thread_id,
        ChatMessage(
            role=ChatRole.OPERATOR,
            text=request,
            status=ChatPromptStatus.PENDING,
            author=user,
        ),
    )
    history = get_prompt_thread(url, thread_id).messages
    prompt = build_final_prompt_from_chat(history)
    understanding = await bounded(
        clarify_prompt(url, prompt, user, password),
        min(240.0, _live_timeout()),
        f"prompt clarification for run {run_id!r}",
    )
    if understanding.summary.strip() or understanding.questions:
        append_prompt_message(
            url,
            thread_id,
            ChatMessage(
                role=ChatRole.ASSISTANT,
                text=(understanding.summary or "").strip(),
                status=ChatPromptStatus.APPLIED,
                questions=list(understanding.questions),
                author="",
            ),
        )
    if understanding.questions and operator.id is not None:
        answers = [
            QuestionAnswer(
                question=question.question,
                custom="Apply the request exactly as written.",
            )
            for question in understanding.questions
        ]
        update_prompt_message_text(url, operator.id, build_final_prompt(request, answers, ""))
    await bounded(
        regenerate_from_chat(url, run_id, thread_id, user, password),
        _live_timeout(),
        f"chat regeneration for run {run_id!r}",
    )


def _assert_prompt_context_persisted(
    world: ScenarioWorld,
    run_id: str,
    *,
    original_prompt: str,
    requests: list[str],
) -> dict[str, str]:
    """Assert every request is durably stored on the task and recovered on reopen."""
    url = world.url
    manifest = world.manifest(run_id)

    assert manifest.prompt == original_prompt, "the task's original prompt must not be rewritten"
    assert manifest.validated_prompt, "the regenerated prompt must be stored on the manifest"
    for request in requests:
        assert request in manifest.validated_prompt, f"request missing from validated_prompt: {request!r}"
    assert "Conversation:" in manifest.validated_prompt

    assert manifest.prompt_thread_id is not None
    assert manifest.prompt_version_id is not None
    detail = get_prompt_thread(url, manifest.prompt_thread_id)
    operators = [message for message in detail.messages if message.role is ChatRole.OPERATOR]
    for request in requests:
        assert any(request in message.text for message in operators), f"request missing from chat thread: {request!r}"
    assert all(message.status is ChatPromptStatus.APPLIED for message in operators)
    assert len(detail.versions) >= len(requests) + 1, "every chat regeneration must create a prompt version"
    latest = detail.versions[-1]
    assert latest.id == manifest.prompt_version_id
    assert latest.validated_prompt == manifest.validated_prompt
    assert latest.message_count == len(detail.messages)

    # Re-opening the chat from the manifest alone recovers every prior request.
    baseline, reconstructed = reconstruct_chat(manifest.prompt, manifest.validated_prompt)
    assert baseline
    recovered = [message for message in reconstructed if message.role is ChatRole.OPERATOR]
    for request in requests:
        assert any(request in message.text for message in recovered), f"request lost on chat reconstruction: {request!r}"
    assert all(message.status is ChatPromptStatus.APPLIED for message in recovered)

    run_detail = get_run(url, run_id)
    assert run_detail.prompt == original_prompt
    assert run_detail.validated_prompt == manifest.validated_prompt

    exported = export_tasks_csv(url, [run_id])
    row = next(csv.DictReader(io.StringIO(exported)))
    assert row["prompt"] == original_prompt
    assert row["validated_prompt"].strip() == manifest.validated_prompt.strip()
    return row


def _update_rows(rows: list[Suggestion], property_name: str) -> list[Suggestion]:
    return [row for row in rows if row.op == "update" and row.property_name == property_name]


def test_real_prompt_mutation_changes_extraction_logic_repeatedly() -> None:
    """Three chat mutations in a row each update the review table and persist."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("prompt_extraction") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        seeded: dict[str, tuple[str, str]] = {}
        for index, (title_suffix, notes_value) in enumerate(
            (
                ("one", "alpha beta"),
                ("two", "gamma delta"),
                ("three", "epsilon zeta"),
            )
        ):
            title = f"{world.namespace}_{title_suffix}"
            shared_id = world.add_entity(
                title=title,
                metadata={notes: notes_value, summary: f"old-{index}"},
            )
            seeded[shared_id] = (title, notes_value)
        run_id = world.next_run_id("prompt_extraction")
        world.register_run(run_id)
        original_prompt = (
            f"For every entity in template {info.template_name!r}, set the text property {summary!r} "
            f"to the exact value of the text property {notes!r} on the same entity. "
            "Only update the summary property and produce one suggestion per entity."
        )

        async def scenario() -> None:
            await real_generate(
                url=world.url,
                run_id=run_id,
                prompt=original_prompt,
                user=world.user,
                password=world.password,
                timeout=_live_timeout(),
            )
            initial_rows = _update_rows(world.suggestions(run_id), summary)
            assert {row.shared_id for row in initial_rows} == set(seeded)
            for row in initial_rows:
                assert row.proposed_value == seeded[row.shared_id][1]

            requests: list[str] = []

            upper_request = (
                "Change the extraction logic. From now on, set the text property "
                f"{summary!r} to the value of {notes!r} converted to UPPERCASE (all letters capital). "
                "Ignore the previous rule that copied the value unchanged. "
                "Only update the summary property and produce one suggestion per entity."
            )
            requests.append(upper_request)
            await _chat_mutation(world, run_id, upper_request)
            upper_rows = _update_rows(world.suggestions(run_id), summary)
            assert {row.shared_id for row in upper_rows} == set(seeded)
            assert {row.shared_id: row.proposed_value for row in upper_rows} == {
                shared_id: notes_value.upper() for shared_id, (_title, notes_value) in seeded.items()
            }

            prefix_request = (
                "Change the extraction logic again. From now on, set the text property "
                f"{summary!r} to 'PREFIX: ' followed by the FIRST word of the value of {notes!r} "
                "(the text before the first space). Ignore the earlier uppercase rule. "
                "Only update the summary property and produce one suggestion per entity."
            )
            requests.append(prefix_request)
            await _chat_mutation(world, run_id, prefix_request)
            prefix_rows = _update_rows(world.suggestions(run_id), summary)
            assert {row.shared_id for row in prefix_rows} == set(seeded)
            assert {row.shared_id: row.proposed_value for row in prefix_rows} == {
                shared_id: f"PREFIX: {notes_value.split()[0]}" for shared_id, (_title, notes_value) in seeded.items()
            }

            title_request = (
                "Change the extraction logic once more. Extract from the entity title instead of the notes "
                f"property: set the text property {summary!r} to the entity's exact title. "
                "Ignore every earlier extraction rule. "
                "Only update the summary property and produce one suggestion per entity."
            )
            requests.append(title_request)
            await _chat_mutation(world, run_id, title_request)
            title_rows = _update_rows(world.suggestions(run_id), summary)
            assert {row.shared_id for row in title_rows} == set(seeded)
            assert {row.shared_id: row.proposed_value for row in title_rows} == {
                shared_id: title for shared_id, (title, _notes_value) in seeded.items()
            }

            manifest = world.manifest(run_id)
            assert manifest.plan_kind == "changes"
            assert manifest.script != ""
            row = _assert_prompt_context_persisted(
                world,
                run_id,
                original_prompt=original_prompt,
                requests=requests,
            )
            # The final prompt is the one the last script was generated from.
            assert manifest.validated_prompt is not None
            assert requests[-1] in manifest.validated_prompt
            assert row["validated_prompt"].strip() == manifest.validated_prompt.strip()

        asyncio.run(scenario())


def test_real_prompt_mutation_changes_scope_and_replans_the_table() -> None:
    """Editing the custom entity-set recipe changes the review table's rows."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("prompt_scope") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        keep_ids = [
            world.add_entity(
                title=f"{world.namespace}_keep_{index}",
                metadata={notes: f"keep-note-{index}"},
            )
            for index in range(2)
        ]
        drop_ids = [
            world.add_entity(
                title=f"{world.namespace}_drop_{index}",
                metadata={notes: f"drop-note-{index}"},
            )
            for index in range(2)
        ]
        initial_filter = f"the entities with these shared ids: {keep_ids[0]}, {keep_ids[1]}"
        updated_filter = f"the entities with these shared ids: {drop_ids[0]}, {drop_ids[1]}"
        run_id = world.next_run_id("prompt_scope")
        world.register_run(run_id)
        original_prompt = (
            f"For every entity in template {info.template_name!r}, set the text property {summary!r} "
            f"to the exact value of {notes!r}. Only update the summary property and produce one suggestion per entity."
        )

        async def scenario() -> None:
            await real_generate(
                url=world.url,
                run_id=run_id,
                prompt=original_prompt,
                user=world.user,
                password=world.password,
                timeout=_live_timeout(),
                task_scope=TaskScopeConfig(
                    mode="filter",
                    template_names=[info.template_name],
                    target_property=summary,
                    property_type="text",
                    scope_filter=initial_filter,
                    selector_explanation=initial_filter,
                    language=world.default_language,
                ),
            )
            initial_rows = _update_rows(world.suggestions(run_id), summary)
            assert {row.shared_id for row in initial_rows} == set(keep_ids), (
                "the initial scope filter must limit the table to the keep entities"
            )

            update_task_scope_text(world.url, run_id, updated_filter)
            pending = world.manifest(run_id)
            assert pending.task_scope is not None
            assert pending.task_scope["scope_filter"] == updated_filter
            assert pending.task_scope["selector_code"] == "", "editing the text must drop the old compiled selector"

            request = (
                "The task's entity scope was changed in the task settings. Re-plan for the new scope only, "
                f"keeping the extraction logic unchanged: set {summary!r} to the exact value of {notes!r}. "
                "Only update the summary property and produce one suggestion per entity."
            )
            await _chat_mutation(world, run_id, request)

            rows = world.suggestions(run_id)
            scoped_rows = _update_rows(rows, summary)
            assert {row.shared_id for row in scoped_rows} == set(drop_ids), (
                f"the review table still contains rows outside the new scope: "
                f"{sorted({row.shared_id for row in scoped_rows})}"
            )
            assert not {row.shared_id for row in rows} & set(keep_ids)

            manifest = world.manifest(run_id)
            assert manifest.task_scope is not None
            assert manifest.task_scope["scope_filter"] == updated_filter
            assert manifest.task_scope["selector_code"].strip(), "regeneration must compile the new scope selector"
            assert manifest.validated_prompt is not None and request in manifest.validated_prompt

            row = _assert_prompt_context_persisted(
                world,
                run_id,
                original_prompt=original_prompt,
                requests=[request],
            )
            assert row["scope_filter"] == updated_filter
            assert row["scope_selector_code"].strip()
            assert row["scope_selector_explanation"] == updated_filter

        asyncio.run(scenario())


def test_real_prompt_mutation_rebuilds_the_test_set_and_scores_the_new_holdout() -> None:
    """Changing the custom test-set text rebuilds the frozen holdout on regeneration."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("prompt_test_set") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        notes_values = ("alpha-note", "bravo-note", "charlie-note", "delta-note")
        ids = [
            world.add_entity(
                title=f"{world.namespace}_case_{index}",
                metadata={notes: notes_values[index], summary: f"old-label-{index}"},
            )
            for index in range(4)
        ]
        first_set = [ids[0], ids[1]]
        second_set = [ids[2], ids[3]]
        initial_explanation = f"the entities with these shared ids: {first_set[0]}, {first_set[1]}"
        updated_explanation = f"the entities with these shared ids: {second_set[0]}, {second_set[1]}"
        run_id = world.next_run_id("prompt_test_set")
        world.register_run(run_id)
        original_prompt = (
            f"For every entity in template {info.template_name!r}, set the text property {summary!r} "
            f"to the exact value of {notes!r}. Only update the summary property and produce one suggestion per entity."
        )

        async def scenario() -> None:
            await real_generate(
                url=world.url,
                run_id=run_id,
                prompt=original_prompt,
                user=world.user,
                password=world.password,
                timeout=_live_timeout(),
                validation_config=ValidationConfig(
                    mode="custom",
                    property_name=summary,
                    property_type="text",
                    template_names=[info.template_name],
                    sample_size=2,
                    selector_explanation=initial_explanation,
                    language=world.default_language,
                ),
            )
            initial_set = validation_store(world.url, run_id).load_set()
            assert initial_set is not None
            assert set(initial_set.shared_ids) == set(first_set)
            initial_manifest = world.manifest(run_id)
            assert initial_manifest.validation_config is not None
            assert initial_manifest.validation_config["selector_explanation"] == initial_explanation
            assert initial_manifest.validation_config["selector_code"].strip()

            known_ids = set(ids)
            initial_rows = world.suggestions(run_id)
            assert {row.shared_id for row in initial_rows if row.is_validation} == set(first_set)
            assert {row.shared_id for row in initial_rows if not row.is_validation and row.shared_id in known_ids} == set(
                ids
            ) - set(first_set)

            update_validation_config_text(world.url, run_id, updated_explanation)
            edited = world.manifest(run_id)
            assert edited.validation_config is not None
            assert edited.validation_config["selector_explanation"] == updated_explanation
            assert edited.validation_config["selector_code"] == ""
            assert edited.validation_config["shared_ids"] == []
            still_old = validation_store(world.url, run_id).load_set()
            assert still_old is not None and set(still_old.shared_ids) == set(first_set)

            request = (
                "Keep the extraction logic exactly as it is: set the summary property to the exact value "
                "of notes. Apply the updated test-set description saved in the task settings and rebuild the "
                "test set from it."
            )
            await _chat_mutation(world, run_id, request)

            new_set = validation_store(world.url, run_id).load_set()
            assert new_set is not None
            assert set(new_set.shared_ids) == set(second_set), (
                f"the edited test-set description was not rebuilt: {new_set.shared_ids}"
            )
            assert new_set.property_name == summary
            assert new_set.selector_explanation == updated_explanation
            assert new_set.selector_code.strip()
            score = validation_store(world.url, run_id).load_score()
            assert score is not None, "the rebuilt test set was not scored"
            assert score.set_version == new_set.version

            rows = world.suggestions(run_id)
            validation_rows = [row for row in rows if row.is_validation]
            production_rows = [row for row in rows if not row.is_validation and row.shared_id in known_ids]
            assert {row.shared_id for row in validation_rows} == set(second_set)
            assert {row.shared_id for row in production_rows} == set(ids) - set(second_set)
            assert all(row.property_name == summary for row in validation_rows)

            manifest = world.manifest(run_id)
            assert manifest.validation_config is not None
            assert manifest.validation_config["selector_explanation"] == updated_explanation
            assert manifest.validation_config["selector_code"] == new_set.selector_code
            assert set(manifest.validation_config["shared_ids"]) == set(second_set)
            assert manifest.validated_prompt is not None and request in manifest.validated_prompt

            # A LATER regeneration that does not touch the recipe must keep the
            # same frozen holdout and labels instead of re-sampling.
            second_request = (
                "Now change only the extraction logic: set the summary property to the notes value "
                "converted to UPPERCASE. Keep the current test set exactly as it is."
            )
            await _chat_mutation(world, run_id, second_request)
            kept_set = validation_store(world.url, run_id).load_set()
            assert kept_set is not None
            assert kept_set.shared_ids == new_set.shared_ids
            assert kept_set.labels == new_set.labels
            assert kept_set.version == new_set.version
            assert kept_set.selector_explanation == updated_explanation
            assert kept_set.selector_code == new_set.selector_code
            re_scored = validation_store(world.url, run_id).load_score()
            assert re_scored is not None and re_scored.set_version == kept_set.version
            rows_after = world.suggestions(run_id)
            assert {row.shared_id for row in rows_after if row.is_validation} == set(second_set)
            assert {row.shared_id for row in rows_after if not row.is_validation and row.shared_id in known_ids} == set(
                ids
            ) - set(second_set)
            for row in _update_rows(
                [row for row in rows_after if not row.is_validation and row.shared_id in known_ids], summary
            ):
                assert row.proposed_value == notes_values[ids.index(row.shared_id)].upper()
            manifest = world.manifest(run_id)
            assert manifest.validation_config is not None
            assert manifest.validation_config["selector_explanation"] == updated_explanation
            assert manifest.validation_config["selector_code"] == new_set.selector_code

            row = _assert_prompt_context_persisted(
                world,
                run_id,
                original_prompt=original_prompt,
                requests=[request, second_request],
            )
            assert row["test_set_selector_explanation"] == updated_explanation
            assert row["test_set_selector_code"] == new_set.selector_code
            exported_ids = [item.strip() for item in row["test_set_shared_ids"].split(";") if item.strip()]
            assert set(exported_ids) == set(second_set)
            assert second_request in row["validated_prompt"]

        asyncio.run(scenario())
