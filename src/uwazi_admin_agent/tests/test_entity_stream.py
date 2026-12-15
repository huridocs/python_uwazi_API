"""Pure tests for the streaming ``for_each_entity`` driver (in-memory ports)."""

from __future__ import annotations

import asyncio

import pytest

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.use_cases.script_exec_namespace.entity_stream import (
    build_for_each_entity_helper,
)
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary


class _FakeApi:
    """An in-memory EntityApiPort: paged search + by-ids, recording its pages."""

    def __init__(self, entities: list[dict]) -> None:
        self.entities = entities
        self.pages: list[tuple[int, int]] = []

    async def search_entities_by_filter(
        self,
        template_name: str,
        filters: list,
        language: str,
        limit: int,
        published: bool | None = None,
        start_from: int = 0,
    ) -> AgentEntitySearchResult:
        self.pages.append((start_from, limit))
        page = self.entities[start_from : start_from + limit]
        result = AgentEntitySearchResult(
            summary=AgentEntitySummary(count=len(page), shared_ids=[e["shared_id"] for e in page]),
            examples=[],
        )
        result._all_entities = [AgentEntity(**entity) for entity in page]
        return result

    async def get_entities_by_shared_ids(self, shared_ids: list[str], language: str, limit: int) -> list[AgentEntity]:
        return [AgentEntity(**e) for e in self.entities if e["shared_id"] in shared_ids][:limit]


class _Recorder:
    """The namespace's read/write helpers, recording every call they receive."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def get_page_text(self, shared_id: str, page: int = 1, language: str | None = None) -> str | None:
        self.calls.append(("page", shared_id, page))
        return f"page-{page}-of-{shared_id}"

    def get_segmentation(self, shared_id: str, language: str | None = None) -> dict:
        self.calls.append(("segmentation", shared_id))
        return {"text": f"seg-{shared_id}", "paragraphs": []}

    def get_entity_files(self, shared_id: str, language: str | None = None) -> list[dict]:
        self.calls.append(("files", shared_id))
        return [{"kind": "document", "filename": "a.pdf"}]

    def get_file_bytes(self, filename: str) -> bytes:
        self.calls.append(("bytes", filename))
        return b"%PDF"

    def get_url_text(self, shared_id: str, language: str | None = None) -> str:
        self.calls.append(("url", shared_id))
        return "url text"

    def update_entities(self, entities: list[dict], language: str | None = None) -> list[dict]:
        self.calls.append(("update", list(entities), language))
        return [{"success": True}]

    def create_entities(self, entities: list[dict], language: str | None = None) -> list[dict]:
        self.calls.append(("create", list(entities), language))
        return [{"success": True}]

    def delete_entities(self, shared_ids: list[str]) -> list[dict]:
        self.calls.append(("delete", list(shared_ids)))
        return [{"success": True}]

    def publish_entities(self, shared_ids: list[str]) -> dict:
        self.calls.append(("publish", list(shared_ids)))
        return {"success_count": 1}

    def unpublish_entities(self, shared_ids: list[str]) -> dict:
        self.calls.append(("unpublish", list(shared_ids)))
        return {"success_count": 1}

    def record_skipped(self, shared_id: str, reason: str, **kwargs) -> dict:
        self.calls.append(("skip", shared_id, reason, kwargs))
        return {"success": True}


def _entities(count: int) -> list[dict]:
    return [
        {
            "shared_id": f"id{index}",
            "title": f"Entity {index}",
            "template_name": "Document",
            "language": "en",
            "metadata": {"document_type": [{"value": "type-a"}]},
        }
        for index in range(count)
    ]


def _build(entities: list[dict], **kwargs):
    api = _FakeApi(entities)
    recorder = _Recorder()
    loop = asyncio.new_event_loop()
    namespace: dict = {name: getattr(recorder, name) for name in dir(recorder) if not name.startswith("_")}
    namespace = {name: value for name, value in namespace.items() if callable(value)}
    helper = build_for_each_entity_helper(
        entity_api=api,
        loop=loop,
        namespace=namespace,
        default_language="en",
        **kwargs,
    )
    return helper, api, recorder, loop


def _call(helper, handler, **kwargs):
    return helper(handler, template_name="Document", **kwargs)


def test_pages_the_discovery_and_calls_the_handler_once_per_entity() -> None:
    helper, api, recorder, loop = _build(_entities(5))
    seen: list[str] = []

    def handler(entity, read):
        seen.append(entity["shared_id"])
        return None

    summary = _call(helper, handler, batch_size=2)

    assert summary["read"] == 5
    assert summary["processed"] == 5
    assert summary["recorded"] == 0
    assert summary["truncated"] is False
    assert seen == [f"id{index}" for index in range(5)]
    assert api.pages == [(0, 2), (2, 2), (4, 2)]
    assert all(call[0] != "update" for call in recorder.calls)
    loop.close()


def test_metadata_outcomes_are_written_once_per_page() -> None:
    helper, _api, recorder, loop = _build(_entities(2))

    def handler(entity, read):
        return {"metadata": {"year": 2025}, "context": read.page(1)}

    summary = _call(helper, handler, batch_size=10)

    assert summary["recorded"] == 2
    updates = [call for call in recorder.calls if call[0] == "update"]
    # ONE bulk write for the page, not one call per entity.
    assert len(updates) == 1
    assert [row["shared_id"] for row in updates[0][1]] == ["id0", "id1"]
    assert updates[0][1][0]["metadata"] == {"year": 2025}
    assert updates[0][1][0]["template_name"] == "Document"
    assert updates[0][1][0]["context"] == "page-1-of-id0"
    assert updates[0][2] == "en"
    loop.close()


def test_skip_outcome_records_the_reason_and_keeps_going() -> None:
    helper, _api, recorder, loop = _build(_entities(3))

    def handler(entity, read):
        return {"skip": "no_page_1", "detail": "empty header"} if entity["shared_id"] == "id1" else None

    summary = _call(helper, handler, batch_size=10)

    assert summary["skipped"] == 1
    skips = [call for call in recorder.calls if call[0] == "skip"]
    assert skips[0][1] == "id1"
    assert skips[0][2] == "no_page_1"
    assert skips[0][3]["detail"] == "empty header"
    assert summary["processed"] == 3
    loop.close()


def test_handler_exception_is_isolated_as_extraction_error() -> None:
    helper, _api, recorder, loop = _build(_entities(3))

    def handler(entity, read):
        if entity["shared_id"] == "id0":
            raise ValueError("boom")
        return {"metadata": {"year": 2024}}

    summary = _call(helper, handler, batch_size=10)

    assert summary["failed"] == 1
    assert summary["recorded"] == 2
    skips = [call for call in recorder.calls if call[0] == "skip"]
    assert skips[0][1] == "id0" and skips[0][2] == "extraction_error"
    assert "ValueError: boom" in skips[0][3]["detail"]
    loop.close()


def test_empty_metadata_is_recorded_as_a_skip_not_an_empty_write() -> None:
    helper, _api, recorder, loop = _build(_entities(1))

    def handler(entity, read):
        return {"metadata": {}}

    summary = _call(helper, handler)
    assert summary["skipped"] == 1
    assert not [call for call in recorder.calls if call[0] == "update"]
    loop.close()


def test_whole_entity_ops_are_delegated() -> None:
    helper, _api, recorder, loop = _build(_entities(2))

    def handler(entity, read):
        return {"op": "delete"} if entity["shared_id"] == "id0" else {"op": "publish"}

    summary = _call(helper, handler)
    assert [call[0] for call in recorder.calls if call[0] in {"delete", "publish"}] == ["delete", "publish"]
    assert summary["recorded"] == 2
    loop.close()


def test_scope_and_exclusion_filter_which_entities_are_processed() -> None:
    helper, api, _recorder, loop = _build(_entities(6), entity_scope={"id0", "id1", "id2"}, exclude_scope={"id1"})
    seen: list[str] = []

    def handler(entity, read):
        seen.append(entity["shared_id"])
        return None

    summary = _call(helper, handler, batch_size=3)

    assert seen == ["id0", "id2"]
    assert summary["read"] == 6  # the pages are still read; only dispatch is filtered
    loop.close()


def test_max_entities_stops_early_and_reports_truncation() -> None:
    helper, api, _recorder, loop = _build(_entities(10))

    def handler(entity, read):
        return None

    summary = _call(helper, handler, batch_size=2, max_entities=3)

    assert summary["read"] == 3  # the second page asks for the remaining budget only
    assert summary["truncated"] is True
    assert api.pages == [(0, 2), (2, 1)]
    loop.close()


def test_exhausted_scope_is_not_truncated() -> None:
    helper, _api, _recorder, loop = _build(_entities(4))
    summary = _call(helper, lambda entity, read: None, batch_size=2)
    assert summary["read"] == 4
    assert summary["truncated"] is False
    loop.close()


def test_reader_delegates_to_the_namespace_helpers() -> None:
    helper, _api, recorder, loop = _build(_entities(1))
    captured: list[tuple] = []

    def handler(entity, read):
        captured.append((read.shared_id, read.page(2), read.segmentation()["text"], read.files(), read.file_bytes("a.pdf")))
        return None

    _call(helper, handler)
    assert captured == [("id0", "page-2-of-id0", "seg-id0", [{"kind": "document", "filename": "a.pdf"}], b"%PDF")]
    loop.close()


def test_processing_scope_dispatches_only_its_ids_without_searching() -> None:
    scope = EntityDateScope(created_from="2030-01-01", created_to="2030-12-31")
    helper, api, recorder, loop = _build(
        _entities(6),
        processing_scope={"id4", "id0"},
        entity_scope={"id1"},
        exclude_scope={"id4"},
        entity_dates=scope,
    )
    seen: list[str] = []

    def handler(entity, read):
        seen.append(entity["shared_id"])
        return {"metadata": {"year": 2024}}

    summary = _call(helper, handler)

    assert seen == ["id0", "id4"]
    assert api.pages == []
    assert summary["read"] == 2
    assert summary["processed"] == 2
    assert summary["truncated"] is False
    updates = [row["shared_id"] for call in recorder.calls if call[0] == "update" for row in call[1]]
    assert updates == ["id0", "id4"]
    loop.close()


def test_target_shared_id_reads_one_entity_without_searching() -> None:
    helper, api, _recorder, loop = _build(_entities(4), target_shared_id="id2")
    seen: list[str] = []

    def handler(entity, read):
        seen.append(entity["shared_id"])
        return None

    summary = _call(helper, handler)
    assert seen == ["id2"]
    assert api.pages == []
    assert summary["read"] == 1
    loop.close()


def test_non_callable_handler_is_refused() -> None:
    helper, _api, _recorder, loop = _build(_entities(1))
    with pytest.raises(TypeError):
        _call(helper, "not callable")  # type: ignore[arg-type]
    loop.close()


def test_entity_view_carries_metadata_for_pre_filtering() -> None:
    helper, _api, recorder, loop = _build(_entities(2))
    views: list[dict] = []

    def handler(entity, read):
        views.append(entity)
        return None

    _call(helper, handler)
    assert views[0]["shared_id"] == "id0"
    assert views[0]["title"] == "Entity 0"
    assert views[0]["template_name"] == "Document"
    assert views[0]["language"] == "en"
    assert views[0]["metadata"] == {"document_type": [{"value": "type-a"}]}
    assert all(call[0] != "page" for call in recorder.calls)  # no read unless asked
    loop.close()


def test_the_measured_value_is_removed_from_the_streamed_view() -> None:
    """The streamed view obeys the same measured-property guard as a direct read."""
    entities = _entities(1)
    entities[0]["metadata"] = {"document_type": [{"value": "type-a"}], "summary": "the text"}

    helper, _api, _recorder, loop = _build(entities, hidden_property="document_type")
    seen: list[dict] = []

    def handler(entity, read):
        seen.append(dict(entity["metadata"]))
        return None

    _call(helper, handler)

    assert seen == [{"summary": "the text"}]
    loop.close()


def test_the_date_scope_skips_out_of_window_entities_before_the_handler() -> None:
    """The wizard's window is a run-level bound: the handler never sees an out-of-scope entity."""
    entities = _entities(4)
    entities[0].update({"creation_date": "2024-02-01", "edit_date": "2024-03-01"})
    entities[1].update({"creation_date": "2023-02-01", "edit_date": "2024-03-01"})  # created too early
    entities[2].update({"creation_date": "2022-02-01", "edit_date": "2024-03-01"})  # created too early
    entities[3].update({"creation_date": "2024-02-01", "edit_date": "2024-03-01"})
    scope = EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")

    helper, _api, recorder, loop = _build(entities, entity_dates=scope)
    seen: list[str] = []

    def handler(entity, read):
        seen.append(entity["shared_id"])
        return {"metadata": {"year": 2024}}

    summary = _call(helper, handler, batch_size=2)

    assert seen == ["id0", "id3"]
    assert summary["read"] == 4
    assert summary["filtered"] == 2
    assert summary["processed"] == 2
    updates = [row["shared_id"] for call in recorder.calls if call[0] == "update" for row in call[1]]
    assert updates == ["id0", "id3"]
    loop.close()
