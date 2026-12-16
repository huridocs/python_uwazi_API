"""Enforce a task recipe's declared source and input-language preconditions.

The wizard's source/language answers are persisted with the task scope and the
test-set recipe (`SourceLanguagePreconditions`). Before the harness samples a
test set or resolves a change population, every candidate must actually provide
what the script is told to read:

- ``main_pdf``: a primary document in an acceptable input language with a ready,
  non-empty segmentation;
- ``attachments``: an uploaded attachment in an acceptable language;
- ``metadata``: at least one declared input metadata property populated in an
  acceptable language;
- ``none`` / no declared sources: no constraint.

Language selection follows the operator's input-language mode:

- ``match``: only the target row language;
- ``specific``: only the selected primary input language(s), no fallback;
- ``specific_fallback``: selected primary language(s), then any language;
- ``any``: any language.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger

from uwazi_admin_agent.domain.file_restore import extract_file_refs
from uwazi_admin_agent.domain.source_preconditions import (
    INPUT_LANGUAGE_ANY,
    INPUT_LANGUAGE_MATCH,
    INPUT_LANGUAGE_SPECIFIC,
    INPUT_LANGUAGE_SPECIFIC_FALLBACK,
    OUTPUT_SPECIFIC,
    SOURCE_ATTACHMENTS,
    SOURCE_METADATA,
    SOURCE_NONE,
    SOURCE_PDF,
    SourceLanguagePreconditions,
)
from uwazi_admin_agent.ports.entity_repository_port import EntityRepositoryPort
from uwazi_admin_agent.ports.segmentation_repository_port import SegmentationRepositoryPort
from uwazi_api.domain.constants import LANGUAGE_TO_FILE_LANGUAGE
from uwazi_api.domain.exceptions import SegmentationNotFoundError


@dataclass(frozen=True)
class DeclaredReadLanguages:
    """The acceptable source languages and whether another language may satisfy."""

    preferred: tuple[str, ...]
    allow_fallback: bool


def declared_read_languages(config: SourceLanguagePreconditions, row_language: str) -> DeclaredReadLanguages:
    """The languages a source read accepts for one target row (pure)."""
    selected = tuple(dict.fromkeys(str(lang).strip() for lang in config.input_languages if str(lang).strip()))
    row = str(row_language or "").strip()
    mode = config.input_language_mode
    if mode == INPUT_LANGUAGE_MATCH:
        # When the output row follows the source document's language, any
        # source language matches its own target row. A specific output row
        # requires the source in that row's language.
        if config.output_language_mode != OUTPUT_SPECIFIC:
            return DeclaredReadLanguages((), True)
        return DeclaredReadLanguages((row,) if row else (), False)
    if mode == INPUT_LANGUAGE_SPECIFIC:
        preferred = selected or ((row,) if row else ())
        return DeclaredReadLanguages(preferred, False)
    if mode == INPUT_LANGUAGE_SPECIFIC_FALLBACK:
        preferred = selected or ((row,) if row else ())
        return DeclaredReadLanguages(preferred, True)
    if mode == INPUT_LANGUAGE_ANY:
        return DeclaredReadLanguages((), True)
    return DeclaredReadLanguages((), True)


def has_declared_source(config: SourceLanguagePreconditions) -> bool:
    """Whether the recipe constrains the entity's source at all (pure)."""
    sources = [str(source).strip() for source in config.sources if str(source).strip()]
    return bool(sources) and SOURCE_NONE not in sources


def _has_content(value: Any) -> bool:
    """Whether a metadata value carries something non-blank (pure)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        if not value:
            return False
        for entry in value:
            if isinstance(entry, dict) and "value" in entry:
                if _has_content(entry.get("value")):
                    return True
            elif _has_content(entry):
                return True
        return False
    if isinstance(value, dict):
        if "value" in value:
            return _has_content(value.get("value"))
        return bool(value)
    return True


def _value_present_in_language(value: Any, language: str, metadata_language: str | None) -> bool:
    """Whether one raw metadata value is populated in ``language`` (pure)."""
    if value is None:
        return False
    if isinstance(value, (list, tuple)):
        tagged = [entry for entry in value if isinstance(entry, dict) and entry.get("language")]
        if tagged:
            matched = [entry for entry in tagged if str(entry.get("language") or "") == language]
            return any(_has_content(entry.get("value")) for entry in matched)
        if isinstance(value, list) and any(isinstance(entry, dict) and "value" in entry for entry in value):
            # Untagged value entries belong to the row the raw was fetched in.
            if metadata_language is not None and metadata_language != language:
                return False
            return any(_has_content(entry.get("value")) for entry in value)
    if metadata_language is not None and metadata_language != language:
        return False
    return _has_content(value)


def _metadata_matches_language(
    metadata: dict[str, Any],
    properties: list[str],
    language: str,
    *,
    metadata_language: str | None,
) -> bool:
    """Whether any declared property is populated in ``language`` (pure)."""
    for prop in properties:
        if _value_present_in_language(metadata.get(prop), language, metadata_language):
            return True
    return False


def _metadata_has_any(metadata: dict[str, Any], properties: list[str]) -> bool:
    """Whether any declared property is populated in any language (pure)."""
    for prop in properties:
        value = metadata.get(prop)
        if isinstance(value, (list, tuple)):
            if any(
                _has_content(entry.get("value")) if isinstance(entry, dict) and "value" in entry else _has_content(entry)
                for entry in value
            ):
                return True
        elif _has_content(value):
            return True
    return False


def _has_usable_segmentation(segmentation: Any) -> bool:
    """Whether a fetched segmentation carries at least one non-empty paragraph (pure)."""
    paragraphs = getattr(segmentation, "paragraphs", None)
    if paragraphs is None and isinstance(segmentation, dict):
        paragraphs = segmentation.get("paragraphs") or []
    for paragraph in paragraphs or []:
        text = paragraph.get("text") if isinstance(paragraph, dict) else getattr(paragraph, "text", None)
        if str(text or "").strip():
            return True
    return False


def _ref_matches_language(file_language: str | None, language: str) -> bool:
    """Whether a raw file's language code matches an entity language key (pure)."""
    if not file_language:
        return False
    expected = LANGUAGE_TO_FILE_LANGUAGE.get(language, language)
    return file_language.casefold() in {language.casefold(), expected.casefold()}


class SourcePreconditionChecker:
    """Async source/language checker shared by scope and test-set sampling."""

    def __init__(
        self,
        config: SourceLanguagePreconditions,
        *,
        row_language: str,
        entity_repository: EntityRepositoryPort | None = None,
        segmentation_repository: SegmentationRepositoryPort | None = None,
    ) -> None:
        self._config = config
        self._row_language = str(row_language or "en")
        self._entity_repository = entity_repository
        self._segmentation_repository = segmentation_repository
        self._raw_by_entity_and_language: dict[tuple[str, str], dict[str, Any] | None] = {}

    @property
    def active(self) -> bool:
        """Whether any source constraint must be checked."""
        return has_declared_source(self._config)

    async def check(
        self,
        shared_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        metadata_language: str | None = None,
    ) -> str | None:
        """Return an operator-facing reason when the entity misses a source, else None."""
        if not self.active:
            return None
        sources = [str(source).strip() for source in self._config.sources if str(source).strip()]
        languages = declared_read_languages(self._config, self._row_language)
        failures: list[str] = []
        for source in sources:
            if source == SOURCE_PDF:
                reason = await self._primary_pdf_failure(shared_id, languages)
            elif source == SOURCE_ATTACHMENTS:
                reason = await self._attachment_failure(shared_id, languages)
            elif source == SOURCE_METADATA:
                reason = await self._metadata_failure(
                    shared_id,
                    metadata,
                    metadata_language or self._row_language,
                    languages,
                )
            else:
                reason = f"unsupported declared source {source!r}"
            if reason is not None:
                failures.append(f"{source}: {reason}")
        if not failures:
            return None
        for failure in failures:
            logger.debug("source precondition: {} rejected for {}", shared_id, failure)
        return "; ".join(failures)

    async def accepts(
        self,
        shared_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        metadata_language: str | None = None,
    ) -> bool:
        """Whether one entity satisfies every declared source precondition."""
        return await self.check(shared_id, metadata, metadata_language=metadata_language) is None

    async def _raw(self, shared_id: str, language: str) -> dict[str, Any] | None:
        key = (shared_id, language)
        if key in self._raw_by_entity_and_language:
            return self._raw_by_entity_and_language[key]
        if self._entity_repository is None:
            raise ValueError("source preconditions require an entity repository to inspect entity files")
        try:
            raw = await self._entity_repository.get_raw_by_shared_id(shared_id, language)
        except Exception as exc:  # noqa: BLE001 — an unreadable entity cannot satisfy the source
            logger.debug("source precondition: could not read raw {} ({}): {}", shared_id, language, exc)
            raw = None
        self._raw_by_entity_and_language[key] = raw if isinstance(raw, dict) else None
        return self._raw_by_entity_and_language[key]

    async def _first_raw(
        self,
        shared_id: str,
        languages: DeclaredReadLanguages,
    ) -> dict[str, Any] | None:
        candidates = [self._row_language, *languages.preferred, "en"]
        for language in dict.fromkeys(lang for lang in candidates if lang):
            raw = await self._raw(shared_id, language)
            if raw is not None:
                return raw
        return None

    async def _primary_pdf_failure(self, shared_id: str, languages: DeclaredReadLanguages) -> str | None:
        raw = await self._first_raw(shared_id, languages)
        if raw is None:
            return "the entity's files could not be read"
        refs = [ref for ref in extract_file_refs(raw) if ref.kind == "document"]
        if not refs:
            return "there is no uploaded primary PDF"
        if languages.preferred:
            matching = [
                ref
                for ref in refs
                if any(_ref_matches_language(ref.file_language, language) for language in languages.preferred)
            ]
            accepted = ", ".join(languages.preferred)
            if matching:
                if await self._any_ready_segmentation(matching):
                    return None
                if not languages.allow_fallback:
                    return f"the primary PDF in the accepted input language(s) ({accepted}) has no ready text segmentation"
            elif not languages.allow_fallback:
                return f"the primary PDF is not in the accepted input language(s) ({accepted})"
        if await self._any_ready_segmentation(refs):
            return None
        return "the primary PDF has no ready text segmentation"

    async def _any_ready_segmentation(self, refs: list[Any]) -> bool:
        if not refs:
            return False
        if self._segmentation_repository is None:
            raise ValueError("the declared main_pdf source requires a segmentation repository")
        for ref in refs:
            try:
                segmentation = await self._segmentation_repository.get_by_file_id(ref.file_id)
            except SegmentationNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001 — no ready segmentation is not a match
                logger.debug("source precondition: segmentation fetch failed for {}: {}", ref.file_id, exc)
                continue
            if _has_usable_segmentation(segmentation):
                return True
        return False

    async def _attachment_failure(self, shared_id: str, languages: DeclaredReadLanguages) -> str | None:
        raw = await self._first_raw(shared_id, languages)
        if raw is None:
            return "the entity's files could not be read"
        refs = [ref for ref in extract_file_refs(raw) if ref.kind == "attachment"]
        if not refs:
            return "there is no uploaded attachment"
        if languages.preferred and not languages.allow_fallback:
            accepted = any(
                not ref.file_language
                or any(_ref_matches_language(ref.file_language, language) for language in languages.preferred)
                for ref in refs
            )
            if not accepted:
                return f"the uploaded attachment is not in the accepted input language(s) ({', '.join(languages.preferred)})"
        return None

    async def _metadata_failure(
        self,
        shared_id: str,
        metadata: dict[str, Any] | None,
        metadata_language: str,
        languages: DeclaredReadLanguages,
    ) -> str | None:
        properties = [str(prop).strip() for prop in self._config.input_properties if str(prop).strip()]
        if not properties:
            return "no input metadata property is declared"
        if languages.preferred:
            for language in languages.preferred:
                if metadata is not None and language == metadata_language:
                    if _metadata_matches_language(
                        metadata,
                        properties,
                        language,
                        metadata_language=metadata_language,
                    ):
                        return None
                    continue
                raw = await self._raw(shared_id, language) if self._entity_repository is not None else None
                raw_metadata = raw.get("metadata") if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict) else {}
                if _metadata_matches_language(raw_metadata, properties, language, metadata_language=language):
                    return None
            if not languages.allow_fallback:
                return (
                    "none of the declared input properties is populated in the accepted input "
                    f"language(s) ({', '.join(languages.preferred)}): {', '.join(properties)}"
                )
        if metadata is not None and _metadata_has_any(metadata, properties):
            return None
        if self._entity_repository is not None:
            raw = await self._raw(shared_id, metadata_language or "en")
            raw_metadata = raw.get("metadata") if isinstance(raw, dict) and isinstance(raw.get("metadata"), dict) else {}
            if _metadata_has_any(raw_metadata, properties):
                return None
        return f"none of the declared input properties is populated: {', '.join(properties)}"


__all__ = [
    "DeclaredReadLanguages",
    "SourcePreconditionChecker",
    "declared_read_languages",
    "has_declared_source",
]
