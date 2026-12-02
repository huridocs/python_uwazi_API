"""Static gate for LLM-authored script source (defense in depth).

The exec namespace (``SAFE_BUILTINS`` + the bound helper surface) is the primary
capability boundary, but a hand-crafted ``__globals__`` / ``().__class__`` walk
can reach the host interpreter through object introspection. This module rejects
that shape BEFORE ``exec`` so the cheap escapes never run.

This is deliberately a gate, not a sandbox: a determined adversary can find
paths a static AST walk misses. The real containment boundary is the process
the script runs in (no credentials, no network, no filesystem); this gate raises
the bar for the accidental and prompt-injected cases that dominate a trusted
operator deployment.

Pure: ``ast`` only, no I/O, unit-testable offline.
"""

from __future__ import annotations

import ast

#: Calls that reach the host even though a few of them are not in SAFE_BUILTINS
#: today. Listing them keeps the gate correct if the builtins list changes and
#: gives the generator a clear rejection instead of a NameError later.
_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "eval",
        "exec",
        "format",
        "getattr",
        "globals",
        "input",
        "locals",
        "memoryview",
        "open",
        "setattr",
        "vars",
    }
)


def _is_dunder(name: str) -> bool:
    """True for a CPython protocol name (``__class__``, ``__globals__``, ...)."""
    return name.startswith("__") or name.endswith("__")


def validate_script_source(code: str) -> str | None:
    """Reject source that can reach the host through introspection.

    Returns ``None`` when the source is acceptable, otherwise a one-line
    ``ScriptRejected: ...`` message. Rejected constructs:

    - ``import`` / ``from ... import`` and ``class`` definitions;
    - any ``__dunder__`` name or attribute (``__globals__``, ``__class__``,
      ``__subclasses__``, ``__builtins__``, ...);
    - calls to ``getattr``/``eval``/``exec``/``open``/``vars``/``globals``/...;
    - ``str.format`` and the ``format`` builtin: ``"{0.__class__}"`` hides an
      attribute walk inside a string literal the AST never sees as an
      ``Attribute`` node, so it must be refused wholesale.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"ScriptRejected: script does not parse ({exc.lineno}: {exc.msg})."
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return "ScriptRejected: import statements are not allowed."
        if isinstance(node, ast.ClassDef):
            return "ScriptRejected: class definitions are not allowed."
        if isinstance(node, ast.Name) and _is_dunder(node.id):
            return f"ScriptRejected: dunder name {node.id!r} is not allowed."
        if isinstance(node, ast.Attribute) and _is_dunder(node.attr):
            return f"ScriptRejected: dunder attribute {node.attr!r} is not allowed."
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
            return f"ScriptRejected: call to {node.func.id!r} is not allowed."
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            return "ScriptRejected: str.format is not allowed (format-field traversal)."
    return None


# --- the memory gate ----------------------------------------------------------
#
# A script may touch thousands of entities, but it may not MATERIALISE them: the
# only bounded way to walk a large set is ``for_each_entity`` (the tool pages the
# discovery and drops each entity after the handler). The patterns below made a
# real production pass reach 20 GB+ and get OOM-killed, so source that uses them
# WITHOUT the streaming tool is refused before ``exec`` — a clear rejection the
# generation flow's repair round turns into the right script, instead of a dead
# server.

#: Discovery helpers that return the matched set (not just a count).
_DISCOVERY_HELPERS: frozenset[str] = frozenset({"query_entities", "query_entities_full"})

#: Per-entity READ helpers: calling one inside a Python loop retains whatever
#: the loop keeps, and one segmentation is ~75 KB (file bytes ~1 MB).
_READ_HELPERS: frozenset[str] = frozenset(
    {
        "get_page_text",
        "get_page_text_parallel",
        "get_segmentation",
        "get_segmentation_parallel",
        "get_file_bytes",
        "get_file_bytes_parallel",
        "get_entity_files",
        "get_entity_files_parallel",
        "get_url_text",
    }
)


def _called_name(node: ast.Call) -> str | None:
    """The bare name of a call (``f(...)`` -> ``"f"``), or None (pure)."""
    return node.func.id if isinstance(node.func, ast.Name) else None


def _literal_int_arg(call: ast.Call, name: str) -> int | None:
    """The literal integer value of keyword ``name``, or None when absent/dynamic (pure)."""
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, int):
            return keyword.value.value
    return None


def materialisation_problem(code: str, *, limit: int = 500) -> str | None:
    """Reject a script that materialises a discovered entity set instead of streaming it.

    Returns ``None`` when the source is acceptable, else a one-line
    ``ScriptRejected: ...`` message. Accepted shapes:

    - any script that calls ``for_each_entity`` (the bounded walker);
    - a script that does NOT discover entities (an explicit by-ids loop over a
      handful of ids is fine — there is no scope to materialise);
    - a bounded ``query_entities_full(limit=N)`` with a LITERAL ``N <= limit``
      and no per-entity read at all (a small reference lookup).

    Rejected: discovery plus ANY per-entity READ (the read's result is what the
    script retains — a helper function or comprehension does not change that);
    discovery plus ``query_entities_full`` with a missing, dynamic, or too-large
    limit. Both accumulate the scope in Python, which no helper can bound.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None  # the safety gate reports the parse error first
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    names = {_called_name(call) for call in calls}
    if "for_each_entity" in names:
        return None
    if not (names & _DISCOVERY_HELPERS):
        return None

    for call in calls:
        if _called_name(call) != "query_entities_full":
            continue
        requested = _literal_int_arg(call, "limit")
        if requested is None or requested > limit:
            return (
                "ScriptRejected: query_entities_full() would materialise the discovered set "
                f"(limit={requested if requested is not None else 'default/unknown'}, at most {limit} may be held). "
                "Use for_each_entity(handle, template_name=..., filters=...) — it streams one entity at a time."
            )

    # ANY per-entity read after a discovery: the read's result is what the
    # script keeps, so a helper function or a comprehension is no safer than an
    # inline loop. (A by-ids script never reaches here: it does not discover.)
    read_names = sorted(name for name in names if name is not None and name in _READ_HELPERS)
    if read_names:
        return (
            "ScriptRejected: this script discovers the entity set and then reads entities "
            f"({', '.join(read_names)}), so memory grows with the scope. "
            "Use for_each_entity(handle, template_name=..., filters=...) with a per-entity handler — "
            "the tool fetches one entity, calls the handler, records the result and drops it."
        )
    return None


__all__ = ["materialisation_problem", "validate_script_source"]
