"""The wizard's test-set step defaults to no test set (pure decisions).

The radio is the only place the choice is offered, but the decision that gets
submitted lives in ``_wizard_validation_config``. These tests pin both: "none"
is the first/default choice, the automatic option is not advertised as
recommended, and an untouched step submits no test set while an explicit
choice keeps working.
"""

from uwazi_admin_agent.domain.guided_task import (
    GOAL_CREATE,
    GOAL_FILL,
    INPUT_LANGUAGE_SPECIFIC,
    OUTPUT_SPECIFIC,
    SCOPE_FILTER,
    SOURCE_PDF,
    GuidedAnswers,
)
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.drivers.web.app import wizard


def test_no_test_set_is_the_default_choice() -> None:
    assert wizard.DEFAULT_TEST_SET_MODE == "none"
    assert list(wizard.TEST_SET_MODE_CHOICES)[0] == "none"
    assert wizard.TEST_SET_MODE_CHOICES["none"] == "No test set — just run the task"


def test_automatic_is_not_labelled_as_recommended() -> None:
    labels = " ".join(wizard.TEST_SET_MODE_CHOICES.values()).lower()
    assert "recommended" not in labels


def test_untouched_fill_wizard_submits_no_test_set() -> None:
    state = {"_guided_answers": GuidedAnswers(goal=GOAL_FILL)}

    config = wizard._wizard_validation_config(state)

    assert config is not None
    assert config.mode == "none"


def test_an_explicit_automatic_choice_is_still_submitted() -> None:
    state = {
        "_guided_answers": GuidedAnswers(goal=GOAL_FILL, templates=("Document",), target_property="summary"),
        "_validation_mode_value": "automatic",
        "_validation_property_name": "summary",
        "_validation_size_value": 12,
    }

    config = wizard._wizard_validation_config(state)

    assert config is not None
    assert config.mode == "automatic"
    assert config.property_name == "summary"
    assert config.template_names == ["Document"]
    assert config.sample_size == 12


def test_wizard_validation_config_carries_source_language_preconditions() -> None:
    state = {
        "_guided_answers": GuidedAnswers(
            goal=GOAL_FILL,
            templates=("Document",),
            target_property="summary",
            sources=(SOURCE_PDF,),
            metadata_properties=("judge",),
            input_language_mode=INPUT_LANGUAGE_SPECIFIC,
            input_languages=("es",),
            output_language_mode=OUTPUT_SPECIFIC,
            output_languages=("en",),
        ),
        "_validation_mode_value": "automatic",
        "_validation_property_name": "summary",
    }

    config = wizard._wizard_validation_config(state)

    assert config is not None
    assert config.sources == ["main_pdf"]
    assert config.input_language_mode == "specific"
    assert config.input_languages == ["es"]
    assert config.output_language_mode == "specific"
    assert config.output_languages == ["en"]
    assert config.input_properties == ["judge"]


def test_a_non_fill_goal_never_keeps_a_test_set() -> None:
    """A stale mode left over from a previous answer must not leak into a create task."""
    state = {
        "_guided_answers": GuidedAnswers(goal=GOAL_CREATE, templates=("Document",)),
        "_validation_mode_value": "automatic",
        "_validation_property_name": "summary",
    }

    config = wizard._wizard_validation_config(state)

    assert config is not None
    assert config.mode == "none"


def test_wizard_task_scope_is_fill_only_and_carries_the_filter() -> None:
    state = {
        "_guided_answers": GuidedAnswers(
            goal=GOAL_FILL,
            templates=("Document",),
            target_property="summary",
            entity_scope=SCOPE_FILTER,
            scope_filter="court is Kigali",
        ),
    }

    scope = wizard._wizard_task_scope(state)

    assert isinstance(scope, TaskScopeConfig)
    assert scope.mode == "filter"
    assert scope.template_names == ["Document"]
    assert scope.target_property == "summary"
    assert scope.scope_filter == "court is Kigali"
    assert wizard._wizard_task_scope({"_guided_answers": GuidedAnswers(goal=GOAL_CREATE, templates=("Document",))}) is None
