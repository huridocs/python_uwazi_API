"""The header's instance badge: which Uwazi each open window is pointed at.

Every page looks the same whatever instance it serves — same wordmark, same
tables, same tabs. Two windows on two instances are then indistinguishable, and
the operator cannot tell which Uwazi a Run is about to write to. The target URL
is that one fact, so it is rendered in the top bar of every logged-in page (the
login and guidance pages serve no instance, so they show nothing).
"""

from __future__ import annotations

from nicegui import ui

from uwazi_admin_agent.drivers.web.instances import page_link
from uwazi_admin_agent.drivers.web.session import page_instance_url


def brand_home(*, subtitle: str = "", gap: str = "gap-3") -> None:
    """Render the wordmark as a link to this instance's Tasks page.

    The logo and the product name are one hit target: clicking either takes the
    operator back to the task list, the app's home page. The whole row is an
    anchor (not a click handler) so middle-click / open-in-new-tab keep working.
    """
    with ui.element("a").props(f'href="{page_link("/app")}"').classes(f"brand-link flex items-center {gap} no-wrap"):
        with ui.element("div").classes("brand-mark"):
            ui.label("u")
        with ui.column().classes("gap-0"):
            ui.label("Uwazi Admin Agent").classes("brand-name")
            if subtitle:
                ui.label(subtitle).classes("brand-sub")


def instance_target(instance_url: str | None = None) -> str:
    """The Uwazi URL a page targets, as the header shows it (pure).

    An explicit ``instance_url`` — the instance a page captured at build time —
    wins; ``None`` reads the session-bound instance. The value is trimmed so a
    trailing space in ``UWAZI_URL`` never leaks into the label, and an empty
    result means no instance is served: the caller renders nothing.
    """
    target = page_instance_url() if instance_url is None else instance_url
    return str(target or "").strip()


def instance_badge(instance_url: str | None = None) -> None:
    """Render the targeted Uwazi URL in the page's top bar.

    It is a link: opening the instance is what the old "Open Uwazi" tab did, and
    putting the destination on screen removes the guesswork about which one it
    is. Nothing is rendered when the page serves no instance.
    """
    target = instance_target(instance_url)
    if not target:
        return
    with ui.row().classes("header-instance items-center no-wrap gap-1"):
        ui.icon("dns").classes("header-instance-icon")
        ui.link(target, target, new_tab=True).classes("header-instance-url")


__all__ = ["brand_home", "instance_badge", "instance_target"]
