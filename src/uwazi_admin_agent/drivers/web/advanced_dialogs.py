"""Advanced menu dialogs: portable review bundles and the prompt-rebuild switch."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from nicegui import app as nicegui_app
from nicegui import context, ui

from uwazi_admin_agent.drivers.web.run_service import (
    export_review_bundle,
    import_review_bundle,
    set_prompt_rebuild_allowed,
)
from uwazi_admin_agent.drivers.web.session import page_instance_url, session_user
from uwazi_admin_agent.drivers.web.task_dialogs import modal_header

_MAX_BUNDLE_BYTES = 200_000_000
_MAX_CHUNK_BYTES = 256 * 1024
_UPLOAD_TTL_SECONDS = 3600
_CHUNK_ROUTES_INSTALLED = False


@dataclass
class _BundleUpload:
    """One in-flight chunked review-bundle upload (memory only)."""

    instance: str
    created_by: str
    created_at: float = field(default_factory=time.time)
    buffer: bytearray = field(default_factory=bytearray)


_UPLOAD_SESSIONS: dict[str, _BundleUpload] = {}


def _prune_upload_sessions() -> None:
    cutoff = time.time() - _UPLOAD_TTL_SECONDS
    for token in [key for key, value in _UPLOAD_SESSIONS.items() if value.created_at < cutoff]:
        _UPLOAD_SESSIONS.pop(token, None)


def _install_chunk_routes() -> None:
    """Register the small-chunk upload routes once (bypasses proxy body limits)."""
    global _CHUNK_ROUTES_INSTALLED
    if _CHUNK_ROUTES_INSTALLED:
        return
    _CHUNK_ROUTES_INSTALLED = True
    nicegui_app.post("/_advanced/review-bundle/{token}")(_receive_bundle_chunk)
    nicegui_app.post("/_advanced/review-bundle/{token}/finish")(_finish_bundle_upload)


async def _receive_bundle_chunk(token: str, request: Request, offset: int = 0) -> Any:
    """Append one small raw upload chunk; the browser sends sequential chunks."""
    upload = _UPLOAD_SESSIONS.get(token)
    if upload is None:
        return JSONResponse({"error": "Upload expired; reopen the dialog."}, status_code=404)
    if offset != len(upload.buffer):
        return JSONResponse({"error": "Upload out of sync; reopen the dialog."}, status_code=409)
    data = await request.body()
    if len(data) > _MAX_CHUNK_BYTES:
        return JSONResponse({"error": "Upload chunk is too large."}, status_code=413)
    if len(upload.buffer) + len(data) > _MAX_BUNDLE_BYTES:
        _UPLOAD_SESSIONS.pop(token, None)
        return JSONResponse({"error": "Review bundle is too large."}, status_code=413)
    upload.buffer.extend(data)
    return {"received": len(upload.buffer)}


async def _finish_bundle_upload(token: str) -> Any:
    """Import the accumulated bundle and return the imported run name."""
    upload = _UPLOAD_SESSIONS.pop(token, None)
    if upload is None:
        return JSONResponse({"error": "Upload expired; reopen the dialog."}, status_code=404)
    text = bytes(upload.buffer).decode("utf-8-sig", errors="replace")
    try:
        name = import_review_bundle(upload.instance, text, created_by=upload.created_by)
    except Exception as exc:  # noqa: BLE001 — the dialog shows the reason
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"name": name}


def _bundle_upload_js(input_id: str, status_id: str, token: str) -> str:
    """Client-side sequential chunk upload (32 KiB requests stay under proxies)."""
    return f"""
    (() => {{
      const inputId = {json.dumps(input_id)};
      const statusId = {json.dumps(status_id)};
      const token = {json.dumps(token)};
      const chunkSize = 32 * 1024;
      const findInput = () => new Promise((resolve) => {{
        const timer = setInterval(() => {{
          const input = document.getElementById(inputId);
          if (input) {{ clearInterval(timer); resolve(input); }}
        }}, 50);
      }});
      findInput().then((input) => {{
        input.addEventListener('change', async () => {{
          const file = input.files[0];
          const status = document.getElementById(statusId);
          if (!file) return;
          input.disabled = true;
          status.textContent = 'Uploading ' + file.name + ' …';
          try {{
            let offset = 0;
            while (offset < file.size) {{
              const end = Math.min(offset + chunkSize, file.size);
              const response = await fetch('/_advanced/review-bundle/' + token + '?offset=' + offset, {{
                method: 'POST',
                headers: {{'Content-Type': 'application/octet-stream'}},
                body: file.slice(offset, end),
              }});
              if (!response.ok) {{
                let message = 'Upload failed (HTTP ' + response.status + ')';
                try {{ const data = await response.json(); if (data.error) message = data.error; }} catch (e) {{}}
                throw new Error(message);
              }}
              offset = end;
              status.textContent = 'Uploading ' + file.name + ' … ' + Math.round((offset / file.size) * 100) + '%';
            }}
            status.textContent = 'Importing ' + file.name + ' …';
            const finish = await fetch('/_advanced/review-bundle/' + token + '/finish', {{method: 'POST'}});
            const result = await finish.json().catch(() => ({{}}));
            if (!finish.ok) throw new Error(result.error || ('Import failed (HTTP ' + finish.status + ')'));
            status.textContent = 'Imported review bundle as “' + result.name + '”.';
            window.setTimeout(() => window.location.reload(), 600);
          }} catch (error) {{
            input.disabled = false;
            status.textContent = 'Import failed: ' + (error && error.message ? error.message : String(error));
          }}
        }});
      }});
    }})();
    """


def review_advanced_dialog(state: dict[str, Any], run_id: str) -> None:
    """The review page's Advanced controls: export bundle + prompt-fixes toggle."""
    instance = page_instance_url()
    if not instance:
        ui.notify("No Uwazi instance is bound to this session", type="warning")
        return
    allowed = bool(state.get("prompt_rebuild_allowed", True))

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, f"Advanced — {run_id}")
            ui.label("Advanced tools for this task. They are local to this admin agent and never write to Uwazi.").classes(
                "text-body2 text-grey-7"
            )

            ui.separator()
            ui.label("Review bundle").classes("text-subtitle2 text-weight-medium")
            ui.label(
                "Export this task's review table and related artifacts as JSON. Entity backup snapshots and "
                "captured file bytes are NOT included: another admin agent pointing at the SAME Uwazi "
                "instance can review and execute pending rows, but cannot revert earlier writes."
            ).classes("text-body2 text-grey-7")

            def do_export() -> None:
                try:
                    exported = export_review_bundle(instance, run_id)
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Export failed: {exc}", type="negative", multi_line=True)
                    return
                stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
                ui.download.content(
                    exported.content.encode("utf-8"),
                    filename=f"review-bundle-{run_id}-{stamp}.json",
                    media_type="application/json",
                )
                ui.notify("Review bundle downloaded", type="positive")

            ui.button("Export review bundle", icon="download", on_click=do_export).props("outline no-caps color=grey-9")

            ui.separator()
            ui.label("Prompt rebuild").classes("text-subtitle2 text-weight-medium")
            allow_checkbox = ui.checkbox("Allow rebuilding the script and review table from the prompt", value=allowed)
            ui.label(
                "When off, users can still add prompt explanations and fixes — they stay pending in the "
                "conversation — but the prompt modal's Apply modifications button and the backend rebuild "
                "are disabled, so expensive script/table regeneration cannot be triggered."
            ).classes("text-caption text-grey-7")

            def save() -> None:
                try:
                    updated = set_prompt_rebuild_allowed(instance, run_id, bool(allow_checkbox.value))
                except Exception as exc:  # noqa: BLE001
                    ui.notify(f"Failed to save advanced setting: {exc}", type="negative", multi_line=True)
                    return
                state["prompt_rebuild_allowed"] = updated
                sync_button = state.get("_drift_sync_button")
                if sync_button is not None and not sync_button.is_deleted:
                    sync_button.set_visibility(updated)
                dialog.close()
                ui.notify(
                    "Prompt rebuild enabled for this task"
                    if updated
                    else "Prompt rebuild disabled; prompt additions remain allowed",
                    type="positive",
                )

            with ui.row().classes("uw-dialog-footer"):
                ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button("Save", icon="save", on_click=save).props("unelevated no-caps color=primary")
    dialog.open()


def import_review_bundle_dialog(instance: str) -> None:
    """The Tasks page Advanced import dialog for a review bundle JSON.

    Uses small sequential HTTP chunks instead of one multipart upload so a
    reverse proxy's request-body limit cannot strand a multi-megabyte bundle
    at a few percent. The routes are bound to a one-time random token and
    import locally only (nothing is sent to Uwazi).
    """
    if not instance:
        ui.notify("No Uwazi instance is bound to this session", type="warning")
        return
    _install_chunk_routes()
    _prune_upload_sessions()
    token = uuid4().hex
    _UPLOAD_SESSIONS[token] = _BundleUpload(instance=instance, created_by=session_user())
    input_id = f"review-bundle-file-{token}"
    status_id = f"review-bundle-status-{token}"

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-xl uw-dialog"):
            modal_header(dialog, "Advanced — import review bundle")
            ui.label(
                "Import a review bundle exported from another admin agent that points at the SAME Uwazi "
                "instance. Restores the review table, script, prompt, validation, drift and audit history "
                "so pending rows can be reviewed and executed here. Entity backups are not included. "
                "Nothing is sent to Uwazi during the import."
            ).classes("text-body2 text-grey-7")
            ui.html(
                f'<input id="{input_id}" type="file" accept=".json" style="display:none">'
                f'<div id="{status_id}" class="text-body2 text-grey-7"></div>',
                sanitize=False,
            ).classes("w-full")
            with ui.row().classes("uw-dialog-footer"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps").classes("uw-btn-ghost")
                ui.button(
                    "Choose review bundle…",
                    icon="upload_file",
                    on_click=lambda: ui.run_javascript(f"document.getElementById({json.dumps(input_id)}).click()"),
                ).props("unelevated no-caps color=primary")
    dialog.open()
    ui.run_javascript(_bundle_upload_js(input_id, status_id, token))


__all__ = ["import_review_bundle_dialog", "review_advanced_dialog"]
