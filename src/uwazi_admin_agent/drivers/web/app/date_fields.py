"""The wizard's reusable date-window control (a button plus a calendar menu)."""

from __future__ import annotations

from typing import Any

from nicegui import ui

from uwazi_admin_agent.domain.entity_dates import date_range_label


def build_date_field(state: dict[str, Any], key: str, caption: str) -> None:
    """One date window: a button showing the range and a calendar menu."""
    current = state.get(key) or None
    with ui.element("div").classes("filter-box").style("width:280px"):
        ui.label(caption).classes("filter-caption")
        with (
            ui.button(date_range_label(current), icon="date_range")
            .props("flat dense no-caps text-color=grey-9")
            .classes("filter-select w-full") as button
        ):
            with ui.menu().classes("q-pa-sm"):
                picker = ui.date(
                    value=current,
                    on_change=lambda event, k=key: set_date(state, k, event.value),
                ).props("range minimal")
                ui.button("Clear", icon="clear", on_click=lambda k=key: clear_date(state, k)).props(
                    "flat dense no-caps v-close-popup"
                )
        state[f"_date_field_{key}_button"] = button
        state[f"_date_field_{key}_picker"] = picker


def set_date(state: dict[str, Any], key: str, value: Any) -> None:
    """Store one picked day/range and update the button label (pure-ish)."""
    if isinstance(value, str) and value.strip():
        value = {"from": value.strip(), "to": value.strip()}
    state[key] = value if isinstance(value, dict) and (value.get("from") or value.get("to")) else None
    button = state.get(f"_date_field_{key}_button")
    if button is not None and not button.is_deleted:
        button.text = date_range_label(state[key])


def clear_date(state: dict[str, Any], key: str) -> None:
    """Drop one date window (the menu's Clear action)."""
    picker = state.get(f"_date_field_{key}_picker")
    if picker is not None and not picker.is_deleted:
        picker.value = None
    state[key] = None
    button = state.get(f"_date_field_{key}_button")
    if button is not None and not button.is_deleted:
        button.text = date_range_label(None)


__all__ = ["build_date_field", "clear_date", "set_date"]
