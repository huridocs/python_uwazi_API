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
from uwazi_admin_agent.use_cases.source_checks import SourcePreconditionChecker, declared_read_languages
from uwazi_admin_agent.use_cases.task_scope import (
    TaskScopeDiagnostics,
    describe_empty_task_scope,
    resolve_task_scope,
)
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_create import AgentEntityCreate
from uwazi_agent.domain.agent_entity_mutation_result import AgentEntityMutationResult
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary
from uwazi_agent.domain.agent_publish_status import AgentPublishStatus
from uwazi_agent.domain.agent_search_filter import AgentSearchFilter
from uwazi_agent.ports.entity_api_port import EntityApiPort
from uwazi_api.domain.exceptions import SegmentationNotFoundError


class _InMemoryRawEntityRepository:
    def __init__(self, raws: dict[str, dict]) -> None:
        self._raws = raws

    async def get_raw_by_shared_id(self, shared_id: str, language: str | None = None) -> dict:
        raw = self._raws.get(shared_id)
        if raw is None:
            raise RuntimeError(f"Entity not found for sharedId={shared_id}")
        return raw


class _InMemorySegmentationRepository:
    def __init__(self, segmentations: dict[str, dict]) -> None:
        self._segmentations = segmentations

    async def get_by_file_id(self, file_id: str) -> dict:
        if file_id not in self._segmentations:
            raise SegmentationNotFoundError(f"no ready segmentation for {file_id}")
        return self._segmentations[file_id]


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


def test_filter_result_limit_caps_after_source_preconditions_so_buffer_fills_quota() -> None:
    api = InMemoryEntityApi([_entity("good-1"), _entity("bad"), _entity("good-2"), _entity("good-3")])
    raw_repo = _InMemoryRawEntityRepository(
        {
            "good-1": {
                "documents": [{"_id": "f-good-1", "originalname": "a.pdf", "filename": "f-good-1", "language": "eng"}]
            },
            "bad": {"documents": [{"_id": "f-bad", "originalname": "b.pdf", "filename": "f-bad", "language": "eng"}]},
            "good-2": {
                "documents": [{"_id": "f-good-2", "originalname": "c.pdf", "filename": "f-good-2", "language": "eng"}]
            },
            "good-3": {
                "documents": [{"_id": "f-good-3", "originalname": "d.pdf", "filename": "f-good-3", "language": "eng"}]
            },
        }
    )
    seg_repo = _InMemorySegmentationRepository(
        {
            "f-good-1": {"paragraphs": [{"text": "readable one"}]},
            "f-good-2": {"paragraphs": [{"text": "readable two"}]},
            "f-good-3": {"paragraphs": [{"text": "readable three"}]},
        }
    )
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        scope_filter="two usable entities",
        selector_code=("result = ['good-1', 'bad', 'good-2', 'good-3']\nresult_limit = 2\n"),
        language="en",
        sources=["main_pdf"],
    )

    ids = asyncio.run(
        resolve_task_scope(
            api,
            config,
            entity_repository=raw_repo,
            segmentation_repository=seg_repo,
        )
    )

    assert ids == ["good-1", "good-2"]


def test_filter_without_result_limit_keeps_every_eligible_entity() -> None:
    api = InMemoryEntityApi([_entity("a"), _entity("b"), _entity("c")])
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        scope_filter="all matches",
        selector_code="result = ['a', 'b', 'c']\n",
        language="en",
    )

    assert asyncio.run(resolve_task_scope(api, config)) == ["a", "b", "c"]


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


def test_task_scope_config_carries_structured_source_and_language_preconditions() -> None:
    answers = GuidedAnswers(
        goal=GOAL_FILL,
        templates=("Document",),
        sources=("main_pdf", "metadata"),
        metadata_properties=("judge", "judge "),
        target_property="states",
        input_language_mode="specific_fallback",
        input_languages=("es", "en", "es"),
        output_language_mode="specific",
        output_languages=("fr",),
        entity_scope=SCOPE_FILTER,
        scope_filter="court is Kigali",
    )

    config = task_scope_config_from_answers(answers, "fr")

    assert config.sources == ["main_pdf", "metadata"]
    assert config.input_language_mode == "specific_fallback"
    assert config.input_languages == ["es", "en"]
    assert config.output_language_mode == "specific"
    assert config.output_languages == ["fr"]
    assert config.input_properties == ["judge"]


def test_declared_read_languages_follow_the_input_language_mode() -> None:
    from uwazi_admin_agent.domain.source_preconditions import SourceLanguagePreconditions

    match = SourceLanguagePreconditions(input_language_mode="match")
    assert declared_read_languages(match, "fr").preferred == ()
    assert declared_read_languages(match, "fr").allow_fallback is True

    specific_output = SourceLanguagePreconditions(input_language_mode="match", output_language_mode="specific")
    assert declared_read_languages(specific_output, "fr").preferred == ("fr",)
    assert declared_read_languages(specific_output, "fr").allow_fallback is False

    strict = SourceLanguagePreconditions(input_language_mode="specific", input_languages=["es", "en"])
    assert declared_read_languages(strict, "fr").preferred == ("es", "en")
    assert declared_read_languages(strict, "fr").allow_fallback is False

    fallback = SourceLanguagePreconditions(input_language_mode="specific_fallback", input_languages=["es"])
    assert declared_read_languages(fallback, "fr").preferred == ("es",)
    assert declared_read_languages(fallback, "fr").allow_fallback is True

    any_lang = SourceLanguagePreconditions(input_language_mode="any")
    assert declared_read_languages(any_lang, "fr").preferred == ()
    assert declared_read_languages(any_lang, "fr").allow_fallback is True


def test_task_scope_filters_entities_without_a_readable_primary_pdf() -> None:
    api = InMemoryEntityApi([_entity("good"), _entity("bad")])
    raw_repo = _InMemoryRawEntityRepository(
        {
            "good": {"documents": [{"_id": "f-good", "originalname": "a.pdf", "filename": "f-good", "language": "eng"}]},
            "bad": {"documents": [{"_id": "f-bad", "originalname": "b.pdf", "filename": "f-bad", "language": "eng"}]},
        }
    )
    seg_repo = _InMemorySegmentationRepository({"f-good": {"paragraphs": [{"text": "readable text"}]}})
    config = TaskScopeConfig(mode="all", template_names=["T"], language="en", sources=["main_pdf"])

    diagnostics = TaskScopeDiagnostics()
    ids = asyncio.run(
        resolve_task_scope(
            api,
            config,
            entity_repository=raw_repo,
            segmentation_repository=seg_repo,
            diagnostics=diagnostics,
        )
    )

    assert ids == ["good"]
    assert diagnostics.source_skips == 1
    assert diagnostics.source_reasons["main_pdf: the primary PDF has no ready text segmentation"] == 1


def test_empty_scope_error_names_the_source_reason_and_how_to_fix_it() -> None:
    api = InMemoryEntityApi([_entity("bad")])
    raw_repo = _InMemoryRawEntityRepository(
        {"bad": {"documents": [{"_id": "f-bad", "originalname": "b.pdf", "filename": "f-bad", "language": "eng"}]}}
    )
    seg_repo = _InMemorySegmentationRepository({})
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        selector_code="result = ['bad']",
        language="en",
        sources=["main_pdf"],
    )
    diagnostics = TaskScopeDiagnostics()

    ids = asyncio.run(
        resolve_task_scope(
            api,
            config,
            entity_repository=raw_repo,
            segmentation_repository=seg_repo,
            diagnostics=diagnostics,
        )
    )

    assert ids == []
    message = describe_empty_task_scope(config, diagnostics)
    assert message.startswith("The task's entity scope selected no entities.")
    assert "1 matched the scope" in message
    assert "main_pdf: the primary PDF has no ready text segmentation" in message
    assert "Task settings" in message


def test_empty_filter_without_matches_names_the_filter() -> None:
    config = TaskScopeConfig(
        mode="filter",
        template_names=["T"],
        scope_filter="court is Kigali",
        selector_code="result = []",
        language="en",
    )
    diagnostics = TaskScopeDiagnostics(raw_selected=0)

    message = describe_empty_task_scope(config, diagnostics)

    assert "The scope filter selected no entities" in message
    assert "court is Kigali" in message


def test_task_scope_strict_input_language_rejects_a_document_in_another_language() -> None:
    api = InMemoryEntityApi([_entity("spanish"), _entity("english")])
    raw_repo = _InMemoryRawEntityRepository(
        {
            "spanish": {"documents": [{"_id": "f-es", "originalname": "es.pdf", "filename": "f-es", "language": "spa"}]},
            "english": {"documents": [{"_id": "f-en", "originalname": "en.pdf", "filename": "f-en", "language": "eng"}]},
        }
    )
    seg_repo = _InMemorySegmentationRepository(
        {
            "f-es": {"paragraphs": [{"text": "texto"}]},
            "f-en": {"paragraphs": [{"text": "text"}]},
        }
    )
    strict = TaskScopeConfig(
        mode="all",
        template_names=["T"],
        language="en",
        sources=["main_pdf"],
        input_language_mode="specific",
        input_languages=["es"],
    )
    fallback = strict.model_copy(update={"input_language_mode": "specific_fallback"})

    assert asyncio.run(resolve_task_scope(api, strict, entity_repository=raw_repo, segmentation_repository=seg_repo)) == [
        "spanish"
    ]
    assert asyncio.run(resolve_task_scope(api, fallback, entity_repository=raw_repo, segmentation_repository=seg_repo)) == [
        "spanish",
        "english",
    ]


def test_source_checker_requires_declared_metadata_input() -> None:
    config = TaskScopeConfig(
        mode="all",
        template_names=["T"],
        language="en",
        sources=["metadata"],
        input_properties=["judge"],
        input_language_mode="match",
    )
    checker = SourcePreconditionChecker(config, row_language="en")

    assert asyncio.run(checker.accepts("a", {"judge": "Kigali"})) is True
    assert asyncio.run(checker.accepts("b", {"court": "Kigali"})) is False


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
