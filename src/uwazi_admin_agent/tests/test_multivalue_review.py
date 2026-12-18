"""Pure bubble-state rules for the details page multivalue review panel."""

from uwazi_admin_agent.domain.multivalue_review import multivalue_bubble_state


def test_default_selection_is_the_union_of_current_and_proposal() -> None:
    state = multivalue_bubble_state(["Alpha", "Beta"], ["Beta", "Gamma"])
    assert state["selected"] == ["Alpha", "Beta", "Gamma"]
    assert state["main"] == [
        {"token": "Alpha", "kind": "missing"},
        {"token": "Beta", "kind": "matched"},
        {"token": "Gamma", "kind": "suggested"},
    ]
    assert state["removed"] == []


def test_deleting_an_original_moves_it_to_removed_with_its_source() -> None:
    state = multivalue_bubble_state(
        ["Alpha", "Beta"],
        ["Beta", "Gamma"],
        selected=["Beta", "Delta"],
    )
    assert state["main"] == [
        {"token": "Beta", "kind": "matched"},
        {"token": "Delta", "kind": "user"},
    ]
    assert state["removed"] == [
        {"token": "Alpha", "source": "current"},
        {"token": "Gamma", "source": "suggestion"},
    ]


def test_deleting_a_user_added_value_removes_it_entirely() -> None:
    state = multivalue_bubble_state(
        ["Alpha"],
        ["Alpha"],
        selected=[],
    )
    assert state["main"] == []
    assert state["removed"] == [{"token": "Alpha", "source": "both"}]


def test_legacy_rejections_are_not_active_and_are_listed_as_removed() -> None:
    state = multivalue_bubble_state(
        ["Alpha"],
        ["Alpha", "Beta"],
        rejected=["Beta"],
    )
    assert state["selected"] == ["Alpha"]
    assert state["removed"] == [{"token": "Beta", "source": "suggestion"}]
