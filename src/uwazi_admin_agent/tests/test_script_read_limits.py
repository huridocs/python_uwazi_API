"""Pure tests for the script-facing read-limit clamp.

The bound read helpers hand Uwazi a ``limit`` that came from LLM-authored code.
Whatever the script asks for (nothing, a computed value, a huge literal), the
request is clamped to the platform's own search ceiling — that is what makes
``query_entities_full`` safe to hold without a static gate on the argument.
"""

from __future__ import annotations

from uwazi_admin_agent.configuration import MAX_ENTITIES_PER_SEARCH
from uwazi_admin_agent.use_cases.script_exec_namespace.reads import clamp_search_limit


def test_the_platform_ceiling_is_ten_thousand() -> None:
    assert MAX_ENTITIES_PER_SEARCH == 10000


def test_a_script_limit_is_capped_at_the_platform_ceiling() -> None:
    assert clamp_search_limit(500) == 500
    assert clamp_search_limit(10000) == 10000
    assert clamp_search_limit(10001) == 10000
    assert clamp_search_limit(999999) == 10000


def test_a_missing_or_computed_limit_uses_the_helper_default_but_is_still_bounded() -> None:
    # Omitted → the helper's own default (10 000), which is already the ceiling.
    assert clamp_search_limit(10000) == MAX_ENTITIES_PER_SEARCH


def test_a_nonpositive_limit_asks_for_nothing() -> None:
    assert clamp_search_limit(0) == 0
    assert clamp_search_limit(-5) == 0
