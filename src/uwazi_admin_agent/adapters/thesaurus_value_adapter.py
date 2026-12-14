"""``UwaziClient``-backed thesaurus label → value id lookup.

Resolves a template (by name or id), finds the select/multiselect property in
its ``properties`` + ``common_properties``, reads the property's ``content``
(the thesaurus id), then walks that thesaurus's value tree through
``label_id_map``. Any miss (unknown template, missing property, no content,
unknown thesaurus) returns ``{}`` — the caller refuses the write rather than
guessing. Does **not** modify ``uwazi_api``; imports the client only.

A GROUP child's label is translated in the entity-language row it was read
from ("Naciones Unidas: Comunicado"), while the thesaurus served with one
``locale`` carries one locale's labels. So the map is built from EVERY
configured language's thesaurus (plus the adapter's own), not just one: a
proposal copied from a Spanish row then resolves by its translated label, and
the UUID it also carries stays the authoritative key either way. Value ids are
language-independent, so merging locale maps cannot bind a label to another
value.
"""

from __future__ import annotations

from typing import override

from uwazi_admin_agent.ports.thesaurus_value_port import ThesaurusValueLookupPort
from uwazi_api.client import UwaziClient
from uwazi_api.domain.thesauri_label import label_id_map


class UwaziThesaurusValues(ThesaurusValueLookupPort):
    """Resolve labels of one template property to its thesaurus value ids."""

    def __init__(self, client: UwaziClient, language: str = "en") -> None:
        self._client: UwaziClient = client
        self._language: str = language
        # Read once per adapter (one runtime): the configured language keys.
        self._configured_languages: list[str] | None = None

    @override
    def value_ids(self, template_name: str, property_name: str) -> dict[str, str]:
        name = str(template_name or "").strip()
        prop_name = str(property_name or "").strip()
        if not name or not prop_name:
            return {}
        template = self._client.templates.get_by_id(name) or self._client.templates.get_by_name(name)
        if template is None:
            return {}
        prop = next(
            (p for p in [*template.properties, *template.common_properties] if getattr(p, "name", None) == prop_name),
            None,
        )
        content = str(getattr(prop, "content", "") or "").strip() if prop is not None else ""
        if not content:
            if prop is None:
                # The property may have been renamed out of the template — but
                # Uwazi suffixes duplicate names, so also match the label.
                candidate = next(
                    (
                        p
                        for p in [*template.properties, *template.common_properties]
                        if str(getattr(p, "label", "") or "").strip() == prop_name
                        and str(getattr(p, "content", "") or "").strip()
                    ),
                    None,
                )
                prop = candidate
            if prop is None:
                return {}
            content = str(getattr(prop, "content", "") or "").strip()
            if not content:
                return {}
        merged: dict[str, str] = {}
        for language in self._languages_to_try():
            try:
                thesauri = self._client.thesauris.get(language=language)
            except Exception:  # noqa: BLE001 — one unreadable locale must not hide the others
                continue
            for thesaurus in thesauri:
                if thesaurus.id == content:
                    for label, value_id in label_id_map(thesaurus.values).items():
                        merged.setdefault(label, value_id)
                    break
        return merged

    def _languages_to_try(self) -> list[str]:
        """The adapter's language first, then the instance's configured keys."""
        languages = [self._language]
        if self._configured_languages is None:
            try:
                self._configured_languages = [
                    str(language.key) for language in self._client.settings.get_languages() if getattr(language, "key", None)
                ]
            except Exception:  # noqa: BLE001 — a settings read is best-effort
                self._configured_languages = []
        for key in self._configured_languages:
            if key not in languages:
                languages.append(key)
        return languages

    def set_language(self, language: str) -> None:
        self._language = str(language or "en").strip() or "en"


__all__ = ["UwaziThesaurusValues"]
