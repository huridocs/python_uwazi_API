"""Real segmentation + LLM scenarios.

Segmentation is asynchronous and slow on the local instance: this module uses
two PDFs (the repository's small ``test_document.pdf``) plus entities with no
primary document. It covers:

- mixed entities (segmented documents + missing documents/attachments) stay
  visible in the review table (skipped rows, never a dropped entity);
- a task that reads segmentation and calls the script LLM stops cleanly when it
  exceeds its approved cost budget ("the task is cancelled" at the hard cap);
- a real LLM-authored task that requires segmentation handles mixed entities
  without failing the whole task.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from uwazi_admin_agent.configuration import (
    LLM_ACTIVE_MODEL,
    LLM_PRICE_INPUT_PER_MTOK,
    LLM_PRICE_OUTPUT_PER_MTOK,
)
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice, estimate_tokens
from uwazi_admin_agent.domain.suggestion import PredictionAttemptStatus, SuggestionFilter
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.drivers.web.run_service import current_pass, get_operation_rows, task_scope_to_dict
from uwazi_admin_agent.tests.real_support import (
    REAL_LLM_TIMEOUT_SECONDS,
    REAL_SEGMENTATION_TIMEOUT_SECONDS,
    check_suite_budget,
    real_generate,
)
from uwazi_admin_agent.tests.scenario_lab import FileUpload, LabConfig, ScenarioLab
from uwazi_admin_agent.use_cases.segmentation_tools import page_text, segmentation_to_dict
from uwazi_api.testing.e2e_guard import require_local_e2e_target

pytestmark = [pytest.mark.e2e, pytest.mark.real]

LLM_INSTRUCTION = "Reply with exactly one short word."


@pytest.fixture(autouse=True)
def _live_guard() -> None:
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    check_suite_budget()


@pytest.fixture(scope="module")
def segmented_world() -> Iterator[SimpleNamespace]:
    """Two documents with ready segmentation + two entities without a segmentable document."""
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    check_suite_budget()
    with ScenarioLab(config).world("segmentation") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        pdf = world.pdf_upload(filename=f"{world.namespace}_doc1.pdf").data
        doc1 = world.add_entity(
            title=f"{world.namespace}_doc1",
            metadata={notes: "document-one"},
            files=[world.pdf_upload(filename=f"{world.namespace}_doc1.pdf")],
        )
        doc2 = world.add_entity(
            title=f"{world.namespace}_doc2",
            metadata={notes: "document-two"},
            files=[world.pdf_upload(filename=f"{world.namespace}_doc2.pdf")],
        )
        no_document = world.add_entity(
            title=f"{world.namespace}_no_document",
            metadata={notes: "no-primary-document"},
        )
        attachment_only = world.add_entity(
            title=f"{world.namespace}_attachment_only",
            metadata={notes: "attachment-only"},
            files=[FileUpload(filename=f"{world.namespace}_attachment.pdf", data=pdf, kind="attachment")],
        )
        started = time.monotonic()
        ready = world.wait_for_segmentations(
            [doc1, doc2],
            timeout=REAL_SEGMENTATION_TIMEOUT_SECONDS,
        )
        elapsed = time.monotonic() - started
        first_text = page_text(segmentation_to_dict(ready[doc1]), 1)
        assert first_text.strip(), "the segmented test document has no page-1 text"
        assert world.segmentation_ready(doc1)
        assert not world.segmentation_ready(no_document)
        assert not world.segmentation_ready(attachment_only)
        task_scope = TaskScopeConfig(
            mode="all",
            template_names=[info.template_name],
            target_property=summary,
            property_type="text",
            language=world.default_language,
        )
        yield SimpleNamespace(
            world=world,
            info=info,
            notes=notes,
            summary=summary,
            doc1=doc1,
            doc2=doc2,
            no_document=no_document,
            attachment_only=attachment_only,
            all_ids=[doc1, doc2, no_document, attachment_only],
            task_scope=task_scope,
            task_scope_dict=task_scope_to_dict(task_scope),
            first_text=first_text,
            segmentation_wait_seconds=elapsed,
        )


def test_mixed_segmentation_world_keeps_every_entity_visible_in_the_review_table(
    segmented_world: SimpleNamespace,
) -> None:
    """Documents update, missing-document entities record skipped rows, all entities appear."""
    s = segmented_world
    world = s.world
    script = (
        "def handle(entity, read):\n"
        "    document_text = read.page(1)\n"
        "    if not document_text or not document_text.strip():\n"
        "        return {\n"
        "            'skip': 'no_segmentation',\n"
        "            'detail': 'the primary document has no ready segmentation',\n"
        "            'basis': ['_title'],\n"
        "            'context': '',\n"
        "        }\n"
        "    snippet = ' '.join(document_text.split())[:80]\n"
        "    return {\n"
        f"        'metadata': {{{s.summary!r}: snippet}},\n"
        "        'context': document_text[:200],\n"
        "        'basis': ['_title'],\n"
        "    }\n"
        f"summary = for_each_entity(handle, template_name={s.info.template_name!r},\n"
        f"                           language={world.default_language!r})\n"
        'result = f\'extracted {{summary["recorded"]}}, skipped {{summary["skipped"]}}\'\n'
    )
    run_id = world.new_run(
        script,
        label="seg-mixed",
        prompt="extract page text into summary; skip missing docs",
        task_scope=s.task_scope_dict,
    )

    rows = world.suggestions(run_id)
    by_id: dict[str, list] = {}
    for row in rows:
        by_id.setdefault(row.shared_id, []).append(row)
    assert set(by_id) == set(s.all_ids), (
        f"review table lost entities: missing={sorted(set(s.all_ids) - set(by_id))}, rows={rows}"
    )
    for doc_id in (s.doc1, s.doc2):
        assert any(row.op == "update" and row.property_name == s.summary for row in by_id[doc_id])
    for missing_id in (s.no_document, s.attachment_only):
        assert any(row.op == "skipped" and row.skip_reason == "no_segmentation" for row in by_id[missing_id])

    # The review page's own datastore read must report every entity too.
    operation_rows, total = get_operation_rows(world.url, run_id, SuggestionFilter(limit=100))
    assert total == len(s.all_ids)
    assert {row.shared_id for row in operation_rows} == set(s.all_ids)

    before_missing = {sid: world.raw(sid) for sid in (s.no_document, s.attachment_only)}
    world.apply(run_id)
    assert (world.raw(s.doc1) or {})["metadata"][s.summary]
    assert (world.raw(s.doc2) or {})["metadata"][s.summary]
    for sid, before in before_missing.items():
        assert world.raw(sid) == before, "a skipped row was written to Uwazi"
    world.revert(run_id)
    assert not (world.raw(s.doc1) or {}).get("metadata", {}).get(s.summary)


def test_segmentation_llm_task_is_cancelled_when_it_exceeds_the_cost_budget(
    segmented_world: SimpleNamespace,
) -> None:
    """A segmentation+LLM pass stops at the approved dollar cap, keeping partial rows."""
    s = segmented_world
    world = s.world
    price = LlmPrice(
        model=LLM_ACTIVE_MODEL,
        input_per_mtok=LLM_PRICE_INPUT_PER_MTOK,
        output_per_mtok=LLM_PRICE_OUTPUT_PER_MTOK,
    )
    if not price.configured():
        pytest.skip("the active LLM provider has no configured price; dollar budget cannot be enforced")
    text_excerpt = " ".join(s.first_text.split())[:120]
    est_in = estimate_tokens(f"{LLM_INSTRUCTION}\n\n{text_excerpt}")
    # Reserve enough for ONE pre-checked call and forbid the second: any real
    # reported usage makes the next projected cumulative cost exceed the cap.
    single_projection = (est_in / 1_000_000) * price.input_per_mtok + (est_in / 1_000_000) * price.output_per_mtok
    budget = LlmBudget(max_cost=single_projection + 1e-7, max_requests=20, price=price)

    script = (
        "def handle(entity, read):\n"
        "    document_text = read.page(1)\n"
        "    if not document_text:\n"
        "        return {'skip': 'no_segmentation', 'basis': ['_title']}\n"
        "    excerpt = ' '.join(document_text.split())[:120]\n"
        "    texts = [excerpt]\n"
        f"    answer = llm_map({LLM_INSTRUCTION!r}, texts)[0]\n"
        "    return {\n"
        f"        'metadata': {{{s.summary!r}: str(answer).strip()[:80]}},\n"
        "        'context': excerpt,\n"
        "        'basis': ['_title'],\n"
        "    }\n"
        f"summary = for_each_entity(handle, template_name={s.info.template_name!r},\n"
        f"                           language={world.default_language!r})\n"
        "result = f'used LLM on {{summary[\"recorded\"]}} document(s)'\n"
    )
    before = {sid: world.raw(sid) for sid in s.all_ids}
    run_id = world.new_run(
        script,
        label="seg-budget",
        prompt="summarize each PDF page with the AI",
        task_scope=s.task_scope_dict,
        budget=budget,
    )
    result = current_pass(world.url, run_id)
    assert result is not None
    assert result.status is PredictionAttemptStatus.ABORTED, (
        f"expected the cost cap to abort the pass, got {result.status} error={result.error!r}"
    )
    assert result.error and "budget" in result.error.lower()
    assert result.spent.requests >= 1, "the abort happened before even one real LLM call"
    assert result.spent.requests <= 2, "the pass kept calling the model after exceeding its cap"
    rows = world.suggestions(run_id)
    by_id: dict[str, list] = {}
    for row in rows:
        by_id.setdefault(row.shared_id, []).append(row)
    assert set(by_id) == set(s.all_ids), (
        f"the aborted pass hid scoped entities from the review table: "
        f"missing={sorted(set(s.all_ids) - set(by_id))}, rows={rows}"
    )
    unprocessed = [row for row in rows if row.skip_reason == "budget_exceeded"]
    assert unprocessed, "the entities the pass never reached have no explicit not-processed row"
    assert all(row.op == "skipped" and row.proposed_value for row in unprocessed), (
        "not-processed rows must explain why the task stopped"
    )
    operation_rows, total = get_operation_rows(world.url, run_id, SuggestionFilter(limit=100))
    assert total == len(s.all_ids)
    assert {row.shared_id for row in operation_rows} == set(s.all_ids)
    for sid, raw_before in before.items():
        assert world.raw(sid) == raw_before, "the planning pass mutated Uwazi"


def test_real_llm_segmentation_task_handles_entities_without_segmentation(
    segmented_world: SimpleNamespace,
) -> None:
    """The model-authored script must finish with every entity represented (skips are visible)."""
    s = segmented_world
    world = s.world
    run_id = world.next_run_id("seg-llm")
    world.register_run(run_id)
    price = LlmPrice(
        model=LLM_ACTIVE_MODEL,
        input_per_mtok=LLM_PRICE_INPUT_PER_MTOK,
        output_per_mtok=LLM_PRICE_OUTPUT_PER_MTOK,
    )
    budget = LlmBudget(max_cost=0.25, max_requests=20, price=price) if price.configured() else None
    prompt = (
        f"For every entity in template {s.info.template_name!r}, read the first page of its primary "
        f"document segmentation and write the first 80 characters of that text into property {s.summary!r}. "
        "Some entities in this template have NO primary document (or no ready segmentation): they must be "
        "recorded as skipped with reason 'no_segmentation' instead of crashing the task. Every entity must "
        "appear in the review table either as an update or as skipped."
    )
    asyncio.run(
        real_generate(
            url=world.url,
            run_id=run_id,
            prompt=prompt,
            user=world.user,
            password=world.password,
            budget=budget,
            task_scope=s.task_scope,
            timeout=min(REAL_LLM_TIMEOUT_SECONDS, 420.0),
        )
    )
    rows = world.suggestions(run_id)
    by_id = {row.shared_id for row in rows}
    assert set(s.all_ids).issubset(by_id), (
        f"the LLM segmentation task lost entities from the review table: "
        f"missing={sorted(set(s.all_ids) - by_id)}; script={world.manifest(run_id).script!r}"
    )
