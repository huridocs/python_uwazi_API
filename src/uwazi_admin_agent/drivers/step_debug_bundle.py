"""``uwazi-admin-agent debug-bundle`` — print one run's diagnostic bundle as JSON.

Read-only and local: loads the instance's persisted run artifacts (manifest,
script, audit log, worker log, suggestion store, validation, drift) and prints
the same JSON document the review UI's Debug bundle modal shows. No Uwazi
request and no LLM call are made, so a coding agent can inspect a failed run
without credentials.

Errors go to stderr so stdout is always a clean JSON document on success.
"""

from __future__ import annotations

import sys

from uwazi_admin_agent.drivers.runtime import default_instance_url
from uwazi_admin_agent.drivers.web.run_service import get_run_debug_bundle


def run_debug_bundle(run_name: str) -> int:
    """Print the run's diagnostic bundle; return 0, 1 on failure, 2 when absent."""
    try:
        url = default_instance_url()
    except Exception as exc:  # noqa: BLE001 — configuration error, not a Python traceback
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1
    try:
        bundle = get_run_debug_bundle(url, run_name)
    except FileNotFoundError:
        print(f"error: no manifest for run {run_name!r} (run `generate` first)", file=sys.stderr, flush=True)
        return 2
    except Exception as exc:  # noqa: BLE001 — keep stdout clean for JSON consumers
        print(f"error: could not build debug bundle for {run_name!r}: {exc}", file=sys.stderr, flush=True)
        return 1
    print(bundle, end="", flush=True)
    return 0


__all__ = ["run_debug_bundle"]
