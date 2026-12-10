"""Owner-only on-disk store for a custom script-LLM API key.

The run manifest records WHICH provider/model the script's LLM calls use, but
never the key: manifests are JSON files under ``data/`` and fields are echoed
back to the browser. Keys live in ``data/instances/<slug>/llm_keys/`` as
``0600`` files named by a digest of the provider+model pair, so a retry or a
later planning/validation pass can rebuild the same runtime without the
operator re-entering the key.

One key per provider/model pair: the wizard's advanced option is a small,
explicit choice, and a later task naming the same pair overwrites the key it
uses (the operator just typed it).
"""

from __future__ import annotations

import os
from pathlib import Path

from uwazi_admin_agent.configuration import INSTANCE_IDS_DIR
from uwazi_admin_agent.domain.instance_paths import instance_paths
from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig, script_llm_key_filename


def script_llm_key_path(url: str, config: ScriptLlmConfig) -> Path:
    """The key file of one instance + provider/model pair (pure path math)."""
    return instance_paths(url, INSTANCE_IDS_DIR).root / "llm_keys" / script_llm_key_filename(config)


def save_script_llm_key(url: str, config: ScriptLlmConfig, api_key: str) -> None:
    """Write ``api_key`` for ``config`` as an owner-only file (no-op when blank)."""
    key = api_key.strip()
    if not key:
        return
    path = script_llm_key_path(url, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 in the first place: a write-then-chmod leaves a window
    # where the key is readable by the umask's default group/other.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(key)
    os.chmod(path, 0o600)


def load_script_llm_key(url: str, config: ScriptLlmConfig) -> str:
    """The stored key for ``config``, or ``""`` when none was saved."""
    path = script_llm_key_path(url, config)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()


__all__ = ["load_script_llm_key", "save_script_llm_key", "script_llm_key_path"]
