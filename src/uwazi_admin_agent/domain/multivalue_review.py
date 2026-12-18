"""Bubble states for a multilabel (multiselect/relationship) value review (pure).

The details page shows ONE bubble list for a pickable multi-value property.
Given the row's frozen/current tokens, the script's proposed tokens, legacy
rejected tokens and the persisted explicit selection, this module derives:

* ``main``: the active bubbles, each classified as ``matched`` (green),
  ``suggested`` (blue), ``missing`` (red) or ``user`` (gray);
* ``removed``: original current/proposed tokens that are no longer active,
  with their source (``current``, ``suggestion`` or ``both``).

When no explicit selection was persisted the initial active set is the UNION
of current and proposal (minus legacy rejections), so a value missing from the
suggestion stays visible as a red bubble until the operator deletes it. A
user-added token deleted from the main list is not original and therefore
simply disappears.
"""

from __future__ import annotations


def dedupe_tokens(tokens: list[str]) -> list[str]:
    """Deduplicate token strings preserving first occurrence (pure)."""
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        result.append(token)
    return result


def multivalue_bubble_state(
    current: list[str],
    proposed: list[str],
    rejected: list[str] | None = None,
    selected: list[str] | None = None,
) -> dict[str, list[dict[str, str]] | list[str]]:
    """Compute active bubbles, selected tokens and removed original tokens (pure)."""
    cur = dedupe_tokens(current)
    prop = dedupe_tokens(proposed)
    dropped = set(rejected or [])
    if selected is None:
        chosen: list[str] = []
        for token in [*cur, *prop]:
            if token not in dropped and token not in chosen:
                chosen.append(token)
    else:
        chosen = dedupe_tokens(selected)
    active = set(chosen)
    cur_set = set(cur)
    prop_set = set(prop)

    main: list[dict[str, str]] = []
    for token in chosen:
        if token in cur_set and token in prop_set:
            kind = "matched"
        elif token in prop_set:
            kind = "suggested"
        elif token in cur_set:
            kind = "missing"
        else:
            kind = "user"
        main.append({"token": token, "kind": kind})

    removed: list[dict[str, str]] = []
    for token in dedupe_tokens([*cur, *prop]):
        if token in active:
            continue
        in_current = token in cur_set
        in_proposed = token in prop_set
        if in_current and in_proposed:
            source = "both"
        elif in_current:
            source = "current"
        else:
            source = "suggestion"
        removed.append({"token": token, "source": source})
    return {"selected": chosen, "main": main, "removed": removed}


__all__ = ["dedupe_tokens", "multivalue_bubble_state"]
