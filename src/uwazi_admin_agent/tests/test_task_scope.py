"""Isolated tests for the fill task's harness-owned change scope (per AGENTS.md).

Real objects only: literal answers, the real TaskScopeConfig/model, and a tiny
in-memory ``EntityApiPort``. No mocks, no network, no instance.
"""

from __future__ import annotations

import asyncio

import pytest

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.guided_task import (
    GOAL_FILL,
    SCOPE_ALL,
    SCOPE_EMPTY,
    SCOPE_FILTER,
    GuidedAnswers,
    task_scope_config_from_answers,
)
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig, canonicalize_template_names
from uwazi_admin_agent.use_cases.task_scope import resolve_task_scope
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_create import AgentEntityCreate
from uwazi_agent.domain.agent_entity_mutation_result import AgentEntityMutationResult
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary
from uwazi_agent.domain.agent_publish_status import AgentPublishStatus
from uwazi_agent.domain.agent_search_filter import AgentSearchFilter
from uwazi_agent.ports.entity_api_port import EntityApiPort


class InMemoryEntityApi(EntityApiPort):
    """A real (tiny) in-memory instance for scope resolution."""

    def __init__(self, entities: list[AgentEntity], templates: list[str] | None = None) -> None:
        self._entities = list(entities)
        self._templates = list(templates or sorted({entity.template_name for entity in entities}))
        self.by_id_calls: list[list[str]] = []

    async def create_entities(self, entities: list[AgentEntityCreate], language: str) -> list[AgentEntityMutationResult]:
        return [AgentEntityMutationResult(success=True, shared_id=f"new-{index}") for index, _e in enumerate(entities)]

    async def get_entities_by_shared_ids(
        self, shared_ids: list[str], language: str, limit: int = 10000
    ) -> list[AgentEntity]:
        self.by_id_calls.append(list(shared_ids))
        wanted = list(shared_ids)
        by_id = {entity.shared_id: entity for entity in self._entities}
        return [by_id[shared_id] for shared_id in wanted if shared_id in by_id][:limit]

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


def _entity(
    shared_id: str, *, template: str = "T", created: str = "2024-05-01", metadata: dict | None = None
) -> AgentEntity:
    return AgentEntity(
        shared_id=shared_id,
        title=f"Entity {shared_id}",
        template_name=template,
        creation_date=created,
        metadata=metadata or {},
    )


WINDOW = EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")


def test_task_scope_config_maps_all_empty_and_filter_answers() -> None:
    answers_all = GuidedAnswers(
        goal=GOAL_FILL, templates=(" T ", ""), target_property=" states ", target_property_type=" text "
    )
    config_all = task_scope_config_from_answers(answers_all, "es")
    assert config_all.mode == SCOPE_ALL
    assert config_all.template_names == ["T"]
    assert config_all.target_property == "states"
    assert config_all.property_type == "text"
    assert config_all.scope_filter == ""
    assert config_all.selector_explanation == ""
    assert config_all.language == "es"

    answers_empty = GuidedAnswers(goal=GOAL_FILL, entity_scope=SCOPE_EMPTY, templates=("T",), target_property="states")
    config_empty = task_scope_config_from_answers(answers_empty)
    assert config_empty.mode == SCOPE_EMPTY
    assert config_empty.scope_filter == ""
    assert config_empty.selector_explanation == ""

    answers_filter = GuidedAnswers(
        goal=GOAL_FILL,
        entity_scope=SCOPE_FILTER,
        scope_filter="  court is Kigali  ",
        templates=("T",),
        target_property="states",
    )
    config_filter = task_scope_config_from_answers(answers_filter)
    assert config_filter.mode == SCOPE_FILTER
    assert config_filter.scope_filter == "court is Kigali"
    assert config_filter.selector_explanation == "court is Kigali"


def test_all_mode_returns_template_entities_inside_the_date_window() -> None:
    api = InMemoryEntityApi(
        [
            _entity("inside-1", created="2024-02-01"),
            _entity("outside", created="2023-12-31"),
            _entity("inside-2", created="2024-12-31"),
            _entity("other-template", template="Other", created="2024-05-01"),
        ]
    )
    config = TaskScopeConfig(mode="all", template_names=["T"], language="en")

    ids = asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))

    assert ids == ["inside-1", "inside-2"]


def test_empty_mode_returns_only_entities_whose_target_property_is_blank() -> None:
    api = InMemoryEntityApi(
        [
            _entity("blank", metadata={}),
            _entity("filled", metadata={"states": "done"}),
            _entity("blank-list", metadata={"states": []}),
            _entity("blank-space", metadata={"states": "   "}),
            _entity("only-es", metadata={"states": [{"value": "hecho", "language": "es"}]}),
        ]
    )
    config = TaskScopeConfig(mode="empty", template_names=["T"], target_property="states", language="en")

    ids = asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))

    assert ids == ["blank", "blank-list", "blank-space", "only-es"]


def test_filter_mode_keeps_selector_order_and_filters_template_and_dates() -> None:
    api = InMemoryEntityApi(
        [
            _entity("a", created="2024-05-01"),
            _entity("b", created="2024-05-01"),
            _entity("c", template="Other", created="2024-05-01"),
            _entity("d", created="2022-05-01"),
            _entity("e", created="2024-05-01"),
        ]
    )
    code = "result = ['b', {'shared_id': 'c'}, 'd', 'a']\n"
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        target_property="states",
        scope_filter="whatever",
        selector_code=code,
        language="en",
    )

    ids = asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))

    assert ids == ["b", "a"]


def test_filter_mode_reuses_entities_the_selector_already_read() -> None:
    api = InMemoryEntityApi(
        [
            _entity("a", template="T", created="2024-05-01"),
            _entity("b", template="T", created="2022-05-01"),
            _entity("c", template="Other", created="2024-05-01"),
        ]
    )
    code = 'docs = query_entities_full(mode="by_template", template_name="T")\nresult = [d["shared_id"] for d in docs]\n'
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        target_property="states",
        scope_filter="whatever",
        selector_code=code,
        language="en",
    )

    ids = asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))

    assert ids == ["a"]
    assert api.by_id_calls == []


def test_filter_mode_fetches_unread_ids_in_bounded_chunks() -> None:
    entities = [_entity(f"e-{index:03d}") for index in range(120)]
    api = InMemoryEntityApi(entities)
    selector_ids = list(reversed([entity.shared_id for entity in entities]))
    code = f"result = {selector_ids!r}\n"
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        target_property="states",
        scope_filter="whatever",
        selector_code=code,
        language="en",
    )

    ids = asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))

    assert ids == selector_ids
    assert len(api.by_id_calls) == 3
    assert all(len(call) <= 50 for call in api.by_id_calls)
    assert sorted(sid for call in api.by_id_calls for sid in call) == sorted(selector_ids)


def test_template_names_are_canonicalized_case_insensitively() -> None:
    assert canonicalize_template_names(
        ["Document", " document ", "OTHER", "Other"],
        ["DOCUMENT", "OTHER"],
    ) == ["DOCUMENT", "OTHER"]


def test_unknown_template_names_raise_with_the_available_list() -> None:
    with pytest.raises(ValueError, match="unknown template"):
        canonicalize_template_names(["Documnt"], ["DOCUMENT", "Case"])
    with pytest.raises(ValueError, match="available templates: DOCUMENT, Case"):
        canonicalize_template_names(["Nope"], ["DOCUMENT", "Case"])
    assert canonicalize_template_names([], ["DOCUMENT"]) == []


def test_a_case_variant_template_still_resolves_the_filter_scope() -> None:
    api = InMemoryEntityApi([_entity("a", template="DOCUMENT"), _entity("b", template="Case")])
    config = TaskScopeConfig(
        mode="filter",
        template_names=["Document"],
        scope_filter="all",
        selector_code="result = ['a', 'b']",
    )
    ids = asyncio.run(resolve_task_scope(api, config, all_template_names=["DOCUMENT", "Case"]))
    assert ids == ["a"]


def test_filter_mode_raises_on_a_failing_selector() -> None:
    api = InMemoryEntityApi([_entity("a")])
    config = TaskScopeConfig(mode="filter", template_names=["T"], selector_code="raise ValueError('boom')", language="en")

    with pytest.raises(ValueError, match="the task scope selector failed"):
        asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))


def test_filter_mode_returns_empty_for_an_empty_selector_result() -> None:
    api = InMemoryEntityApi([_entity("a")])
    config = TaskScopeConfig(mode="filter", template_names=["T"], selector_code="result = []\n", language="en")

    assert asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW)) == []


def test_filter_mode_without_selector_code_raises() -> None:
    api = InMemoryEntityApi([_entity("a")])
    config = TaskScopeConfig(mode="filter", template_names=["T"], selector_code="  ", language="en")

    with pytest.raises(ValueError, match="filter task scope has no selector code"):
        asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))


def test_empty_mode_without_target_property_raises() -> None:
    api = InMemoryEntityApi([_entity("a")])
    config = TaskScopeConfig(mode="empty", template_names=["T"], target_property="", language="en")

    with pytest.raises(ValueError, match="empty task scope needs a target property"):
        asyncio.run(resolve_task_scope(api, config, entity_dates=WINDOW))


def test_a_scope_with_no_template_raises() -> None:
    api = InMemoryEntityApi([_entity("a")])
    config = TaskScopeConfig(mode="all", template_names=[], language="en")

    with pytest.raises(ValueError, match="task scope has no template"):
        asyncio.run(resolve_task_scope(api, config, all_template_names=[], entity_dates=WINDOW))


def test_all_template_names_are_used_when_no_template_was_chosen() -> None:
    api = InMemoryEntityApi(
        [
            _entity("t-one", template="T1", created="2024-05-01"),
            _entity("t-two", template="T2", created="2024-05-01"),
        ]
    )
    config = TaskScopeConfig(mode="all", template_names=[], language="en")

    ids = asyncio.run(resolve_task_scope(api, config, all_template_names=["T1", "T2"], entity_dates=WINDOW))

    assert ids == ["t-one", "t-two"]
