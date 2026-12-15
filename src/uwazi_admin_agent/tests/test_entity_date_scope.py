"""The wizard's entity-date scope: discovery filtering and task wiring (pure).

The operator asked for a Date created filter while creating a task.
It is TASK SCOPING, not a review-table filter: these tests pin that the scope
filters discovery results, narrows the test set, reaches the generation prompt,
and stays empty when the operator picks no dates.
"""

from __future__ import annotations

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.guided_task import GOAL_FILL, GuidedAnswers
from uwazi_admin_agent.drivers.web.app import wizard
from uwazi_admin_agent.use_cases.script_exec_namespace.reads import (
    filter_entities_by_date_scope,
    filter_search_result_by_date_scope,
)
from uwazi_admin_agent.use_cases.validation_sampling import _selected
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary


def _entity(shared_id: str, created: str | None, modified: str | None) -> AgentEntity:
    return AgentEntity(
        shared_id=shared_id,
        title=f"Entity {shared_id}",
        template_name="Case",
        creation_date=created,
        edit_date=modified,
    )


def test_discovery_entities_outside_the_window_are_dropped_in_order() -> None:
    scope = EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")
    entities = [
        _entity("keep-1", "2024-01-01", None),
        _entity("drop", "2023-12-31", None),
        _entity("keep-2", "2024-12-31", None),
    ]

    kept = filter_entities_by_date_scope(entities, scope)

    assert [entity.shared_id for entity in kept] == ["keep-1", "keep-2"]


def test_search_result_summary_and_examples_are_re_derived_from_the_window() -> None:
    """A script reading summary.count/shared_ids must not see out-of-window entities."""
    scope = EntityDateScope(created_from="2024-06-01", created_to="2024-06-30")
    keep = _entity("keep", "2024-06-10", "2024-01-01")
    drop = _entity("drop", "2024-05-10", "2024-01-01")
    result = AgentEntitySearchResult(
        summary=AgentEntitySummary(
            count=2,
            by_template={"Case": 2},
            sample_titles=["Entity keep", "Entity drop"],
            shared_ids=["keep", "drop"],
            note="search note",
        ),
        examples=[keep, drop],
    )
    result._all_entities = [keep, drop]

    filtered = filter_search_result_by_date_scope(result, scope)

    assert filtered.summary.count == 1
    assert filtered.summary.shared_ids == ["keep"]
    assert filtered.summary.by_template == {"Case": 1}
    assert filtered.summary.sample_titles == ["Entity keep"]
    assert filtered.summary.note == "search note"
    assert [entity.shared_id for entity in filtered.examples] == ["keep"]
    assert [entity.shared_id for entity in filtered._all_entities] == ["keep"]


def test_validation_sampling_does_not_filter_by_the_task_date_window() -> None:
    entities = {
        "keep": AgentEntity(
            shared_id="keep",
            title="Keep",
            template_name="Case",
            metadata={"states": [{"value": "S1"}]},
            creation_date="2024-05-01",
        ),
        "drop": AgentEntity(
            shared_id="drop",
            title="Drop",
            template_name="Case",
            metadata={"states": [{"value": "S2"}]},
            creation_date="2022-05-01",
        ),
    }

    shared_ids, labels = _selected(["keep", "drop"], entities, "states", "en", 10)

    assert shared_ids == ["keep", "drop"]
    assert list(labels) == ["keep|en", "drop|en"]


def test_the_wizard_builds_the_scope_from_its_controls() -> None:
    state = {"date_added": {"from": "2024-01-01", "to": "2024-12-31"}}

    scope = wizard._wizard_date_scope(state)

    assert scope == EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")
    assert wizard._wizard_date_scope({"date_added": None}) is None


def test_the_generation_prompt_carries_and_replaces_the_date_scope() -> None:
    state = {
        "prompt": "Fill the summary of the selected judgments.",
        "_prompt_base": "Fill the summary of the selected judgments.",
        "date_added": {"from": "2024-01-01", "to": "2024-12-31"},
    }

    wizard._refresh_generate_prompt(state)
    assert "### Entity Date Scope" in state["final_prompt"]
    assert "Date created:** 2024-01-01 → 2024-12-31" in state["final_prompt"]

    state["date_added"] = {"from": "2025-01-01", "to": "2025-12-31"}
    wizard._refresh_generate_prompt(state)
    assert state["final_prompt"].count("### Entity Date Scope") == 1
    assert "2025-01-01 → 2025-12-31" in state["final_prompt"]

    state["date_added"] = None
    wizard._refresh_generate_prompt(state)
    assert "### Entity Date Scope" not in state["final_prompt"]
    assert state["final_prompt"] == "Fill the summary of the selected judgments."


def test_a_fill_generation_prompt_omits_the_date_scope_block() -> None:
    state = {
        "prompt": "Fill the summary of the selected judgments.",
        "_prompt_base": "Fill the summary of the selected judgments.",
        "date_added": {"from": "2024-01-01", "to": "2024-12-31"},
        "_guided_answers": GuidedAnswers(goal=GOAL_FILL, templates=("Case",), target_property="summary"),
    }

    wizard._refresh_generate_prompt(state)

    assert "### Entity Date Scope" not in state["final_prompt"]
    assert state["final_prompt"] == "Fill the summary of the selected judgments."
