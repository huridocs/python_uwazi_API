"""Isolated tests for per-entity validation scoring and strict isolation (per AGENTS.md).

Real objects only: an in-memory ``EntityApiPort``, the real dry-run namespace and
the real ``ValidationEvaluationUseCase``. No mocks, no network, no instance.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone

from uwazi_admin_agent.domain.validation import VALIDATION_CUSTOM, ValidationSet, label_key
from uwazi_admin_agent.ports.llm_runtime_port import LlmBatchResult, LlmCallResult, LlmRuntimePort
from uwazi_admin_agent.use_cases.evaluate_validation_use_case import ValidationEvaluationUseCase
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_create import AgentEntityCreate
from uwazi_agent.domain.agent_entity_mutation_result import AgentEntityMutationResult
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary
from uwazi_agent.domain.agent_publish_status import AgentPublishStatus
from uwazi_agent.domain.agent_search_filter import AgentSearchFilter
from uwazi_agent.ports.entity_api_port import EntityApiPort

NOW = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)


class InMemoryEntityApi(EntityApiPort):
    """A real (tiny) in-memory instance for scoring."""

    def __init__(self, entities: list[AgentEntity], by_ids_delay: float = 0.0) -> None:
        self._entities = list(entities)
        self._by_ids_delay = by_ids_delay
        self._by_ids_lock = threading.Lock()
        self.active_by_ids = 0
        self.max_active_by_ids = 0

    async def create_entities(self, entities: list[AgentEntityCreate], language: str) -> list[AgentEntityMutationResult]:
        return [AgentEntityMutationResult(success=True, shared_id=f"new-{index}") for index, _e in enumerate(entities)]

    async def get_entities_by_shared_ids(
        self, shared_ids: list[str], language: str, limit: int = 10000
    ) -> list[AgentEntity]:
        with self._by_ids_lock:
            self.active_by_ids += 1
            self.max_active_by_ids = max(self.max_active_by_ids, self.active_by_ids)
        try:
            if self._by_ids_delay:
                await asyncio.sleep(self._by_ids_delay)
            wanted = list(shared_ids)
            by_id = {entity.shared_id: entity for entity in self._entities}
            return [by_id[shared_id] for shared_id in wanted if shared_id in by_id][:limit]
        finally:
            with self._by_ids_lock:
                self.active_by_ids -= 1

    async def search_entities_by_text(
        self, search_term: str, template_name: str | None, language: str, limit: int
    ) -> AgentEntitySearchResult:
        matched = [entity for entity in self._entities if search_term in (entity.title or "")]
        return self._result(matched, limit)

    async def get_entities_by_template(
        self, template_name: str, language: str, limit: int, start_from: int = 0
    ) -> AgentEntitySearchResult:
        matched = [entity for entity in self._entities if entity.template_name == template_name]
        return self._result(matched[start_from : start_from + limit], limit)

    async def search_entities_by_filter(
        self,
        template_name: str,
        filters: list[AgentSearchFilter],
        language: str,
        limit: int,
        published: bool | None = None,
        start_from: int = 0,
    ) -> AgentEntitySearchResult:
        matched = [entity for entity in self._entities if entity.template_name == template_name]
        return self._result(matched[start_from : start_from + limit], limit)

    async def update_entities(self, updates: list[AgentEntity], language: str) -> list[AgentEntityMutationResult]:
        return [AgentEntityMutationResult(success=True, shared_id=u.shared_id) for u in updates]

    async def delete_entities_by_shared_ids(self, shared_ids: list[str]) -> list[AgentEntityMutationResult]:
        return [AgentEntityMutationResult(success=True, shared_id=sid) for sid in shared_ids]

    async def set_entities_publish_status(self, shared_ids: list[str], published: bool) -> list[AgentEntityMutationResult]:
        return [AgentEntityMutationResult(success=True, shared_id=sid) for sid in shared_ids]

    async def get_publish_status(self, shared_ids: list[str], language: str) -> list[AgentPublishStatus]:
        return [AgentPublishStatus(shared_id=sid, published=True) for sid in shared_ids]

    def _result(self, matched: list[AgentEntity], limit: int) -> AgentEntitySearchResult:
        capped = matched[:limit]
        result = AgentEntitySearchResult(
            summary=AgentEntitySummary(
                count=len(capped),
                shared_ids=[e.shared_id for e in capped],
                sample_titles=[e.title or "" for e in capped[:3]],
            ),
            examples=capped[:3],
        )
        result._all_entities = capped
        return result


class RecordingRuntime(LlmRuntimePort):
    """A real runtime that counts calls (the deny-all budget must never reach it)."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, instruction: str, text: str) -> LlmCallResult:
        self.calls += 1
        return LlmCallResult(output=f"{instruction}:{text}")

    async def map_batch(self, instruction: str, items: list[str]) -> LlmBatchResult:
        self.calls += 1
        return LlmBatchResult(outputs=[f"{instruction}:{item}" for item in items])


def _entity(shared_id: str, *, created: str = "2024-05-01", metadata: dict | None = None) -> AgentEntity:
    return AgentEntity(
        shared_id=shared_id,
        title=f"Entity {shared_id}",
        template_name="T",
        creation_date=created,
        metadata=metadata if metadata is not None else {"states": ["old"]},
    )


def _validation(shared_ids: list[str]) -> ValidationSet:
    return ValidationSet(
        run_id="run-1",
        property_name="states",
        property_type="multiselect",
        template_names=["T"],
        shared_ids=list(shared_ids),
        labels={label_key(shared_id, "en"): ["old"] for shared_id in shared_ids},
        mode=VALIDATION_CUSTOM,
        created_at=NOW,
    )


HANDLER_SCRIPT = (
    "def handler(entity, read):\n"
    "    return {'metadata': {'states': ['proposed']}}\n"
    "\n"
    "for_each_entity(handler, template_name='T')\n"
)


def test_a_disjoint_test_entity_is_scored_by_the_script_and_not_a_placeholder() -> None:
    api = InMemoryEntityApi([_entity("A"), _entity("B"), _entity("C"), _entity("D")])
    validation = _validation(["B"])
    use_case = ValidationEvaluationUseCase(entity_api=api, entity_repository=None, file_repository=None)

    asyncio.run(use_case.evaluate(HANDLER_SCRIPT, validation))

    assert use_case.last_rows is not None
    assert {row.shared_id for row in use_case.last_rows} == {"B"}
    row = use_case.last_rows[0]
    assert row.is_validation is True
    assert row.proposed_value == ["proposed"]
    assert row.current_value == ["old"]


def test_other_test_entities_are_never_visible_to_a_peers_pass() -> None:
    """During B's pass the template read sees B + non-test C only, never test peer D."""
    api = InMemoryEntityApi([_entity("B"), _entity("C"), _entity("D")])
    validation = _validation(["B", "D"])
    script = (
        "def handler(entity, read):\n"
        "    found = query_entities_full(mode='by_template', template_name='T')\n"
        "    ids = sorted(d['shared_id'] for d in found)\n"
        "    leaked = 'states' in (entity.get('metadata') or {})\n"
        "    return {'metadata': {'states': ['LEAK'] if leaked else ids}}\n"
        "\n"
        "for_each_entity(handler, template_name='T')\n"
    )
    use_case = ValidationEvaluationUseCase(entity_api=api, entity_repository=None, file_repository=None)

    asyncio.run(use_case.evaluate(script, validation))

    rows = {row.shared_id: row for row in (use_case.last_rows or [])}
    assert set(rows) == {"B", "D"}
    assert rows["B"].proposed_value == ["B", "C"]
    assert rows["D"].proposed_value == ["C", "D"]


def test_a_script_with_its_own_newest_gate_still_scores_the_held_out_entity() -> None:
    """The harness-scoped retry rescues a script that re-selects the population."""
    api = InMemoryEntityApi(
        [
            _entity("B", created="2024-05-01", metadata={"states": ["old"], "document_type": ["x"]}),
            _entity("C", created="2025-05-01", metadata={"states": ["old"], "document_type": ["x"]}),
        ]
    )
    validation = _validation(["B"])
    script = (
        "def handle(entity, read):\n"
        "    if entity.get('shared_id') != PREFER:\n"
        "        return {'skip': 'iteration_cap', 'detail': 'waiting for newest reference'}\n"
        "    return {'metadata': {'states': ['proposed']}}\n"
        "\n"
        "found = query_entities(mode='by_filter', template_name='T',\n"
        "                       filters=[{'property_name': 'document_type', 'values': ['x']}], limit=3)\n"
        "best = None\n"
        "for example in found.examples:\n"
        "    if example.get('shared_id') and (best is None or str(example.get('creation_date') or '') > best[0]):\n"
        "        best = (str(example.get('creation_date') or ''), example.get('shared_id'))\n"
        "PREFER = best[1] if best else None\n"
        "for_each_entity(handle, template_name='T')\n"
    )
    use_case = ValidationEvaluationUseCase(entity_api=api, entity_repository=None, file_repository=None)

    asyncio.run(use_case.evaluate(script, validation))

    assert use_case.last_rows is not None
    assert [(row.shared_id, row.proposed_value) for row in use_case.last_rows] == [("B", ["proposed"])]


def test_held_out_passes_overlap_and_rows_keep_the_frozen_order() -> None:
    """Three isolated passes run at once; the score order stays the set order."""
    api = InMemoryEntityApi([_entity("A"), _entity("B"), _entity("C")], by_ids_delay=0.05)
    validation = _validation(["A", "B", "C"])
    script = (
        "def handler(entity, read):\n"
        "    return {'metadata': {'states': [entity['shared_id']]}}\n"
        "\n"
        "for_each_entity(handler, template_name='T')\n"
    )
    use_case = ValidationEvaluationUseCase(
        entity_api=api,
        entity_repository=None,
        file_repository=None,
        max_parallel=3,
    )

    asyncio.run(use_case.evaluate(script, validation))

    assert api.max_active_by_ids == 3
    assert use_case.last_rows is not None
    assert [row.shared_id for row in use_case.last_rows] == ["A", "B", "C"]


def test_a_test_entity_outside_the_manifest_date_window_still_scores() -> None:
    """Validation evaluation has no task date-scope filter."""
    api = InMemoryEntityApi([_entity("B", created="2022-05-01")])
    validation = _validation(["B"])
    use_case = ValidationEvaluationUseCase(entity_api=api, entity_repository=None, file_repository=None)

    asyncio.run(use_case.evaluate(HANDLER_SCRIPT, validation))

    assert use_case.last_rows is not None
    assert [(row.shared_id, row.proposed_value) for row in use_case.last_rows] == [("B", ["proposed"])]


def test_a_partition_scanning_script_still_scores_the_held_out_entity() -> None:
    """A scan that exceeds the read budget must not crash and lose the proposal."""
    api = InMemoryEntityApi([_entity("B"), _entity("C"), _entity("D"), _entity("E")])
    validation = ValidationSet(
        run_id="run-1",
        property_name="states",
        property_type="multiselect",
        template_names=["T"],
        shared_ids=["B"],
        labels={label_key("B", "en"): ["proposed"]},
        mode=VALIDATION_CUSTOM,
        created_at=NOW,
    )
    script = """
seen = set()
updates = []
part_errors = []
for label in ["a", "b", "c"]:
    try:
        batch = query_entities_full(
            mode="by_filter",
            template_name="T",
            filters=[{"property_name": "document_type", "values": [label]}],
            limit=1000,
        )
    except Exception as exc:
        part_errors.append(str(exc))
        continue
    for d in batch:
        sid = d.get("shared_id")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        updates.append({"shared_id": sid, "metadata": {"states": ["proposed"]}})
if updates:
    update_entities(updates)
result = f"seen={len(seen)} errors={len(part_errors)}"
"""
    use_case = ValidationEvaluationUseCase(
        entity_api=api,
        entity_repository=None,
        file_repository=None,
        max_read_entities=3,
    )

    score = asyncio.run(use_case.evaluate(script, validation))

    assert score.judged == 1
    assert score.value == 1.0
    assert use_case.last_rows is not None
    assert [(row.shared_id, row.proposed_value) for row in use_case.last_rows] == [("B", ["proposed"])]


def test_an_uncaught_read_budget_stop_reports_the_real_error() -> None:
    api = InMemoryEntityApi([_entity("B"), _entity("C"), _entity("D"), _entity("E")])
    validation = _validation(["B"])
    script = (
        "first = query_entities_full(mode='by_template', template_name='T', limit=1000)\n"
        "second = query_entities_full(mode='by_template', template_name='T', limit=1000)\n"
        "result = len(first) + len(second)\n"
    )
    use_case = ValidationEvaluationUseCase(
        entity_api=api,
        entity_repository=None,
        file_repository=None,
        max_read_entities=3,
    )

    asyncio.run(use_case.evaluate(script, validation))

    assert use_case.last_rows is not None
    context = use_case.last_rows[0].context or ""
    assert "read budget of 3 entities exhausted" in context
    assert "RuntimeError" in context
    assert "'str' object has no attribute" not in context


def test_a_script_error_leaves_remaining_entities_with_the_stop_note() -> None:
    api = InMemoryEntityApi([_entity("B"), _entity("D")])
    validation = _validation(["B", "D"])
    use_case = ValidationEvaluationUseCase(entity_api=api, entity_repository=None, file_repository=None)

    asyncio.run(use_case.evaluate("raise ValueError('boom')\n", validation))

    rows = use_case.last_rows or []
    assert len(rows) == 2
    for row in rows:
        assert row.proposed_value is None
        assert row.is_validation is True
        assert "stopped with an error" in (row.context or "")
        assert "boom" in (row.context or "")


def test_budget_exhaustion_leaves_remaining_entities_with_the_stop_note() -> None:
    api = InMemoryEntityApi([_entity("B"), _entity("D")])
    validation = _validation(["B", "D"])
    runtime = RecordingRuntime()
    use_case = ValidationEvaluationUseCase(
        entity_api=api,
        entity_repository=None,
        file_repository=None,
        llm_runtime=runtime,
    )
    script = "out = llm_map('do it', ['text', 'text2'])\nresult = out\n"

    asyncio.run(use_case.evaluate(script, validation))

    assert runtime.calls == 0
    rows = use_case.last_rows or []
    assert len(rows) == 2
    for row in rows:
        assert row.proposed_value is None
        assert "stopped" in (row.context or "")
