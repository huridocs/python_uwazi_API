"""Static gate for LLM-authored script source (defense in depth).

The exec namespace (``SANDBOX_BUILTINS`` + the bound helper surface) is the primary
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


def materialisation_problem(code: str) -> str | None:
    """Reject a script that discovers entities and then reads them one by one.

    Returns ``None`` when the source is acceptable, else a one-line
    ``ScriptRejected: ...`` message. Accepted shapes:

    - any script that calls ``for_each_entity`` (the bounded walker);
    - a script that does NOT discover entities (an explicit by-ids loop over a
      handful of ids is fine — there is no scope to materialise);
    - a discovery that does not read per entity — a QUERY task listing titles or
      counts. ``query_entities_full`` returns at most 10 000 entities per call
      (the helper clamps a larger ``limit``), so the held list is bounded by
      Uwazi's own search ceiling.

    Rejected: discovery plus ANY per-entity READ (the read's result is what the
    script retains — a helper function or comprehension does not change that).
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


# --- the LLM concurrency gate -------------------------------------------------
#
# The generated script's LLM calls must run through the batched helper: llm_map
# splits its input into LLM_MAP_BATCH_SIZE chunks and runs up to
# LLM_CONCURRENCY batches at once. ``llm_complete`` is one serial request per
# call, so a per-entity loop over it leaves the provider idle between calls and
# burns the approved budget on round-trips. This gate rejects that shape (and a
# one-item literal llm_map, which has no batch to overlap) BEFORE exec, with a
# message that tells the author exactly how to switch to a batched llm_map.

_LLM_SERIAL_CALL = "llm_complete"
_LLM_BATCH_CALL = "llm_map"

_LLM_BATCH_RULE = (
    "Use `llm_map(instruction, items)` instead: collect a batch of entity texts into `items` "
    "(at least two; ideally enough to fill the batch), call `llm_map` ONCE for that batch, "
    "then pair `outs[i]` with `items[i]`. `llm_map` splits `items` into LLM_MAP_BATCH_SIZE "
    "chunks and runs up to LLM_CONCURRENCY (3) batches concurrently. Do NOT use "
    "`llm_complete`, do NOT loop one item at a time, and do NOT call `llm_map` once per entity "
    "with a one-item list."
)


def _llm_batch_literal_size(call: ast.Call) -> int | None:
    """Literal length of an ``llm_map`` item list, or None when not a literal."""
    items: ast.expr | None = call.args[1] if len(call.args) >= 2 else None
    if items is None:
        for keyword in call.keywords:
            if keyword.arg == "items":
                items = keyword.value
                break
    if isinstance(items, (ast.List, ast.Tuple)):
        return len(items.elts)
    return None


def llm_batching_problem(code: str) -> str | None:
    """Reject serial LLM calls; require batched ``llm_map`` calls.

    Returns ``None`` when the source is acceptable (no LLM work, or batched
    ``llm_map`` calls with a non-literal / multi-item batch), otherwise a
    one-line ``ScriptRejected: ...`` message that names the forbidden shape and
    explains how to rewrite it with ``llm_map``. Pure: ``ast`` only.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None  # the safety gate reports the parse error first
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == _LLM_SERIAL_CALL:
            return (
                f"ScriptRejected: `{_LLM_SERIAL_CALL}` is not allowed because it issues ONE serial "
                f"request per call. {_LLM_BATCH_RULE}"
            )
        if isinstance(node, ast.Attribute) and node.attr == _LLM_SERIAL_CALL:
            return (
                f"ScriptRejected: `{_LLM_SERIAL_CALL}` is not allowed because it issues ONE serial "
                f"request per call. {_LLM_BATCH_RULE}"
            )
        if isinstance(node, ast.Call) and _called_name(node) == _LLM_BATCH_CALL:
            size = _llm_batch_literal_size(node)
            if size is not None and size < 2:
                return (
                    f"ScriptRejected: `{_LLM_BATCH_CALL}` was called with a literal batch of "
                    f"{size} item(s), so no batches can run concurrently. {_LLM_BATCH_RULE}"
                )
    return None


__all__ = ["llm_batching_problem", "materialisation_problem", "validate_script_source"]
