"""Operator-facing labels for persisted run statuses (pure).

The persisted values (``planned`` / ``not_planned`` / …) are a stable on-disk
and CSV contract. The UI names the operator's states instead:

- ``not_planned`` → **Drafted** (prompt imported/saved, no script or table yet)
- ``planned`` → **Ready** (script + review table generated, nothing applied)

Keep the mapping here so the table, review header and task page cannot drift.
"""

from __future__ import annotations

_RUN_STATUS_LABELS: dict[str, str] = {
    "not_planned": "Drafted",
    "planned": "Ready",
    "creating": "Creating",
    "regenerating": "Regenerating",
    "snapshotted": "Snapshotted",
    "running": "Running",
    "reverting": "Reverting",
    "executed": "Executed",
    "verified": "Verified",
    "reverted": "Reverted",
    "failed": "Failed",
    "generation_failed": "Generation failed",
}


def run_status_label(status: str) -> str:
    """The operator-facing label for a persisted/live run status (pure)."""
    key = (status or "").strip()
    return _RUN_STATUS_LABELS.get(key, key.replace("_", " ").capitalize())


__all__ = ["run_status_label"]
