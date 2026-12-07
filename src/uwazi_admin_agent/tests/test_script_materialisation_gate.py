"""Pure tests for the memory gate: a script may not materialise a discovered set."""

from __future__ import annotations

from uwazi_admin_agent.use_cases.script_exec_namespace.namespace import run_script_sync
from uwazi_admin_agent.use_cases.script_safety import materialisation_problem

_OLD_SHAPE = """
def run():
    entities = query_entities(mode="by_template", template_name="Document", limit=10000)
    rows = []
    for shared_id in entities.shared_ids:
        seg = get_segmentation(shared_id)
        rows.append(seg["text"])
    return rows
"""

_STREAMING_SHAPE = """
def handle(entity, read):
    text = read.page(1)
    if not text:
        return {"skip": "no_page_1"}
    return {"metadata": {"year": 2025}, "context": text}

summary = for_each_entity(handle, template_name="Document", filters=[], batch_size=100)
result = summary
"""


def test_discovery_plus_loop_read_is_rejected() -> None:
    problem = materialisation_problem(_OLD_SHAPE)
    assert problem is not None
    assert problem.startswith("ScriptRejected:")
    assert "for_each_entity" in problem


def test_streaming_shape_is_accepted() -> None:
    assert materialisation_problem(_STREAMING_SHAPE) is None


def test_streaming_shape_is_accepted_even_with_a_large_full_query() -> None:
    code = _STREAMING_SHAPE + "\nextras = query_entities_full('by_template', template_name='Document', limit=10000)\n"
    assert materialisation_problem(code) is None


def test_explicit_by_ids_loop_without_discovery_is_accepted() -> None:
    code = """
rows = []
for sid in ["a", "b", "c"]:
    seg = get_segmentation(sid)
    rows.append(seg["text"])
result = rows
"""
    assert materialisation_problem(code) is None


def test_summary_discovery_without_entity_reads_is_accepted() -> None:
    code = """
found = query_entities(mode="by_template", template_name="Document", limit=10000)
add_info("Documents", str(found.summary.count))
result = found
"""
    assert materialisation_problem(code) is None


def test_small_literal_full_query_without_a_read_loop_is_accepted() -> None:
    code = """
refs = query_entities_full("by_template", template_name="Bodies", limit=10)
lookup = {e["shared_id"]: e["title"] for e in refs}
result = lookup
"""
    assert materialisation_problem(code) is None


def test_full_query_without_a_limit_is_accepted() -> None:
    """The helper defaults to Uwazi's 10 000-entity ceiling, so a query that
    holds the result is bounded; the shape the prompt teaches for "list the
    names" tasks must not be rejected."""
    code = """
entities = query_entities_full("by_template", template_name="Document")
result = [e["title"] for e in entities]
"""
    assert materialisation_problem(code) is None


def test_full_query_at_the_platform_cap_is_accepted() -> None:
    code = """
entities = query_entities_full("by_template", template_name="Document", limit=10000)
result = len(entities)
"""
    assert materialisation_problem(code) is None


def test_full_query_above_the_cap_is_accepted_because_the_helper_clamps() -> None:
    code = """
entities = query_entities_full("by_template", template_name="Document", limit=999999)
result = len(entities)
"""
    assert materialisation_problem(code) is None


def test_full_query_with_a_computed_limit_is_accepted() -> None:
    code = """
n = 10000
entities = query_entities_full("by_template", template_name="Document", limit=n)
result = len(entities)
"""
    assert materialisation_problem(code) is None


def test_read_in_a_list_comprehension_is_rejected() -> None:
    code = """
found = query_entities("by_template", template_name="Document")
texts = [get_page_text(sid) for sid in found.summary.shared_ids]
result = texts
"""
    problem = materialisation_problem(code)
    assert problem is not None
    assert "for_each_entity" in problem


def test_read_inside_a_helper_function_is_also_rejected() -> None:
    """Moving the read into a function does not stop the script retaining its result."""
    code = """
def text_of(sid):
    seg = get_segmentation(sid)
    return seg["text"]

found = query_entities(mode="by_template", template_name="Document")
texts = [text_of(sid) for sid in found.summary.shared_ids]
result = texts
"""
    problem = materialisation_problem(code)
    assert problem is not None
    assert "for_each_entity" in problem


def test_unparseable_source_defers_to_the_safety_gate() -> None:
    assert materialisation_problem("def (") is None


def test_run_script_sync_refuses_the_old_shape_before_exec() -> None:
    result, error = run_script_sync(_OLD_SHAPE, {})
    assert result is None
    assert error is not None
    assert error.startswith("ScriptRejected:")
    assert "for_each_entity" in error
