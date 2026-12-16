"""The task dialogs shared by the runs table and the review page.

The SCRIPT modal belongs to both surfaces: the runs table opens it from the
row's info button, and the review page opens it from its own menu. Living it
here is what makes the two show the SAME modal — one implementation, one copy
of the script.

The modal chrome (the header with its top-right Close, the copy buttons) lives
here too, because the modals are the only things that use it.
The PROMPT modal is not here any more: it became the prompt-improvement chat
(:mod:`uwazi_admin_agent.drivers.web.prompt_chat_dialog`), which reuses this
module's chrome.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from nicegui import context, ui

from uwazi_admin_agent.drivers.web.run_service import get_run, get_run_debug_bundle
from uwazi_admin_agent.drivers.web.session import page_instance_url


def close_button(dialog: Any, dense: bool = False) -> Any:
    """Standard modal dismiss button: one predictable X in the top-right."""
    button = (
        ui.button(icon="close", on_click=dialog.close).props("flat round dense").classes("uw-modal-close").tooltip("Close")
    )
    if dense:
        button.props("dense")
    return button


def modal_header(dialog: Any, title: str, trailing: Callable[[], Any] | None = None) -> None:
    """Modal title row with a top-right Close button.

    The header's Close is the modal's ONLY Close: there is no bottom-right
    duplicate, so the operator has one predictable escape hatch. ``trailing``
    builds extra header widgets (e.g. Refresh / Copy all) that sit between the
    title and the Close button.

    The row is ``shrink-0``: the maximized cards are fixed-height flex columns
    whose middle section scrolls, and a compressible header would be squeezed
    to nothing once the scroll content stops shrinking (``shrink-0`` children).
    """
    with ui.row().classes("uw-modal-header"):
        ui.label(title).classes("uw-modal-title")
        with ui.row().classes("items-center no-wrap gap-1"):
            if trailing is not None:
                trailing()
            close_button(dialog)


def copy_to_clipboard(text: str | Callable[[], str], label: str = "Copy") -> None:
    """Button that copies ``text`` to the clipboard via the browser API.

    Uses ``navigator.clipboard.writeText`` when available (secure contexts);
    otherwise falls back to a hidden textarea + ``document.execCommand('copy')``.

    ``text`` may be a callable: it is then evaluated at CLICK time, so the
    button copies the CURRENT value of a field that the operator can still
    change (never a stale snapshot taken when the button was built).
    """

    def _do_copy() -> None:
        value = text() if callable(text) else text
        payload = json.dumps(value)
        js = (
            f"navigator.clipboard ? navigator.clipboard.writeText({payload}) : (() => {{ "
            f"const el = document.createElement('textarea'); el.value = {payload}; "
            "el.style.position = 'fixed'; el.style.opacity = '0'; "
            "document.body.appendChild(el); el.select(); "
            "document.execCommand('copy'); el.remove(); })()"
        )
        ui.run_javascript(js)
        ui.notify("Copied to clipboard", type="positive", timeout=1.5)

    ui.button(label, icon="content_copy", on_click=_do_copy).props("flat dense no-caps").classes("uw-btn-ghost")


# Shared guard for the two Enter helpers below. A keystroke belongs to the
# focused control when that control is multiline (a textarea or a rich-text
# editor), a combobox (Enter accepts the highlighted option / adds the typed
# chip), or when the browser/Quasar already handled it.
_ENTER_OWNED_BY_CONTROL_JS = """
  if (e.key !== 'Enter' || e.isComposing) return;
  const active = document.activeElement;
  const tag = active && active.tagName ? active.tagName.toLowerCase() : '';
  if (
    e.repeat ||
    tag === 'textarea' ||
    tag === 'select' ||
    (active && active.isContentEditable) ||
    e.shiftKey || e.ctrlKey || e.metaKey || e.altKey ||
    e.defaultPrevented ||
    (active && active.closest &&
      active.closest('.q-select, .q-menu, [role="combobox"], [role="listbox"], [role="option"]'))
  ) return;
"""


def enter_activates(dialog: Any, action: Callable[[], Any]) -> None:
    """Make Enter run the modal's default action (its primary button).

    The listener sits on the dialog, so it fires wherever focus is inside it —
    the operator never has to tab to the button first. A focused BUTTON is
    skipped: the browser already activates it on Enter, and running the default
    action on top would press two things with one keystroke. Multiline inputs
    and comboboxes keep Enter for themselves: a newline or a selected option is
    never worth discarding to advance.

    Escape needs no code here: Quasar closes every non-persistent dialog on Esc.
    Persistent dialogs use ``no-backdrop-dismiss`` instead so Esc keeps working
    without letting an accidental backdrop click discard the input.
    """
    dialog.on(
        "keydown.enter",
        lambda _: action(),
        js_handler=f"(e) => {{ {_ENTER_OWNED_BY_CONTROL_JS} if (tag !== 'button' && tag !== 'a') emit(); }}",
    )


# The wizard's own listener runs in the CAPTURE phase: Quasar's radio stops
# Enter from bubbling, yet the operator still expects Enter on a selected radio
# to walk to the next screen. NiceGUI's declarative ``.on`` cannot capture the
# key before that stop, so this listener is installed natively on the dialog.
_ENTER_ADVANCES_JS = f"""(e) => {{
  {_ENTER_OWNED_BY_CONTROL_JS}
  if (tag === 'button' || tag === 'a') return;
  const host = e.currentTarget;
  if (!host) return;
  const button = [...host.querySelectorAll('.q-btn.bg-primary')].find(
    (candidate) => candidate.offsetParent !== null &&
      !candidate.disabled && candidate.getAttribute('aria-disabled') !== 'true'
  );
  if (button) {{ e.preventDefault(); button.click(); }}
}}"""


def enter_advances(dialog: Any) -> None:
    """Make Enter press the step's primary action, wherever focus is.

    The wizard and the guided form walk several screens that each render their
    own primary button (Next, Continue, Confirm, Generate); this clicks the one
    the current screen shows instead of requiring a trip to it. Primary buttons
    carry Quasar's ``bg-primary`` class, and the stepper only keeps the active
    panel in the DOM, so the match is the current screen's action.

    Multiline inputs, comboboxes, and focused buttons/links keep Enter for
    themselves (see ``enter_activates``); the operator still presses their own
    control first.

    The dialog element may not be mounted yet when this is called (the click
    that opened it is still being applied), so the installer retries briefly.
    """
    html_id = getattr(dialog, "html_id", f"c{dialog.id}")
    ui.run_javascript(
        f"""
        (() => {{
          const install = () => {{
            const host = document.getElementById({html_id!r});
            if (!host) return false;
            if (!host.dataset.uwEnterAdvances) {{
              host.dataset.uwEnterAdvances = '1';
              host.addEventListener('keydown', {_ENTER_ADVANCES_JS}, true);
            }}
            return true;
          }};
          if (install()) return;
          const timer = setInterval(() => {{ if (install()) clearInterval(timer); }}, 50);
          setTimeout(() => clearInterval(timer), 5000);
        }})();
        """
    )


def script_dialog(run_id: str) -> None:
    """Modal: the run's generated Python script (only reachable when a script exists).

    Created on the page layout (not inside the refreshable table) so the 5s
    auto-refresh doesn't destroy it — same pattern as the prompt chat. The
    run's generated script lives at ``<run>/script.py``; a run whose generation
    failed has none, and the caller hides the item in that case.

    The dialog is maximized: the title row (with its top-right Close) stays
    pinned while the middle column scrolls. Every child of that scrolling column is
    ``shrink-0`` — a compressible child lets the autogrow prompt textarea (and
    the ``ui.code`` block, whose inner markdown is sized ``height: 100%``) keep
    its full content height while its box is squeezed, so the script text
    spills out of its box and paints on top of the prompt textbox. With nothing
    shrinkable the column simply scrolls instead.
    """
    try:
        detail = get_run(page_instance_url(), run_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to load run: {exc}", type="negative", multi_line=True)
        return
    if not detail.script:
        ui.notify("No generated script on this run.", type="warning")
        return

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full uw-dialog").props("style=height:100dvh"):
            dialog.props("maximized")
            with ui.column().classes("w-full h-full items-stretch no-wrap"):
                modal_header(
                    dialog,
                    f"Generated script — {run_id}",
                    lambda: copy_to_clipboard(
                        f"Plan kind: {detail.plan_kind or 'undeclared (legacy run)'}\n"
                        f"Plan description: {detail.plan_description or ''}\n\n"
                        f"Prompt:\n{detail.prompt or ''}\n\n"
                        f"Validated prompt:\n{detail.validated_prompt or ''}\n\n"
                        f"Script:\n{detail.script}",
                        "Copy all",
                    ),
                )
                with ui.column().classes("w-full grow").style("overflow-y: auto; min-height: 0"):
                    with ui.row().classes("w-full items-center gap-2 shrink-0"):
                        ui.badge(detail.plan_kind or "undeclared", color="primary").props("rounded")
                        ui.label("Declared plan kind (enforced by the planning pass)").classes("text-caption text-grey-7")
                    if detail.plan_description:
                        ui.label(detail.plan_description).classes("text-body2 q-mb-sm")
                    with ui.row().classes("w-full items-center justify-between shrink-0"):
                        ui.label("Prompt").classes("text-subtitle1 text-grey-7")
                        copy_to_clipboard(detail.prompt or "", "Copy prompt")
                    ui.textarea(value=detail.prompt or "").classes("w-full font-mono shrink-0").props(
                        "readonly outlined autogrow"
                    ).style("min-height: 80px")
                    if detail.validated_prompt:
                        with ui.row().classes("w-full items-center justify-between shrink-0"):
                            ui.label("Validated prompt").classes("text-subtitle1 text-grey-7")
                            copy_to_clipboard(detail.validated_prompt, "Copy validated prompt")
                        ui.textarea(value=detail.validated_prompt).classes("w-full font-mono shrink-0").props(
                            "readonly outlined autogrow"
                        ).style("min-height: 80px")
                    with ui.row().classes("w-full items-center justify-between shrink-0"):
                        ui.label("Script").classes("text-subtitle1 text-grey-7")
                        copy_to_clipboard(detail.script, "Copy script")
                    ui.code(detail.script, language="python").classes("w-full shrink-0")
    enter_activates(dialog, dialog.close)
    dialog.open()


def debug_bundle_dialog(run_id: str) -> None:
    """Modal: the run's complete JSON diagnostic bundle, ready to copy to an AI.

    The payload is assembled on demand by the same service function the
    ``debug-bundle`` CLI uses. It includes the manifest, current script, worker
    log, audit trail, prediction pass, review rows, validation and drift data.
    Binary backups are counted, not embedded (see ``artifacts.omitted``).
    """
    try:
        bundle = get_run_debug_bundle(page_instance_url(), run_id)
    except Exception as exc:  # noqa: BLE001
        ui.notify(f"Failed to build debug bundle: {exc}", type="negative", multi_line=True)
        return

    with context.client.layout:
        with ui.dialog() as dialog, ui.card().classes("w-full uw-dialog").props("style=height:100dvh"):
            dialog.props("maximized")
            with ui.column().classes("w-full h-full items-stretch no-wrap"):
                modal_header(
                    dialog,
                    f"Debug bundle — {run_id}",
                    lambda: copy_to_clipboard(bundle, "Copy bundle"),
                )
                ui.label(
                    "Complete task diagnostics as JSON. Copy this into a coding agent to reproduce and fix the issue."
                ).classes("text-caption text-grey-7 shrink-0 q-mb-sm")
                ui.textarea(value=bundle).classes("w-full grow font-mono text-caption").props("readonly outlined").style(
                    "min-height: 0"
                )
    enter_activates(dialog, dialog.close)
    dialog.open()
