"""The harness-owned source and language preconditions of a task (pure).

The guided wizard asks which sources to read, how the input language is
selected, and which output language row is updated. These are not just prompt
prose: the harness can only freeze a test set or resolve a change scope from
entities that actually provide the declared source in the declared language.
This module owns those shared vocabularies and the persisted model inherited by
``TaskScopeConfig``, ``ValidationConfig`` and the frozen ``ValidationSet``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SOURCE_PDF = "main_pdf"
SOURCE_ATTACHMENTS = "attachments"
SOURCE_METADATA = "metadata"
SOURCE_NONE = "none"
SOURCES: tuple[str, ...] = (SOURCE_PDF, SOURCE_ATTACHMENTS, SOURCE_METADATA, SOURCE_NONE)
SourceKind = Literal["main_pdf", "attachments", "metadata", "none"]

INPUT_LANGUAGE_MATCH = "match"
INPUT_LANGUAGE_SPECIFIC = "specific"
INPUT_LANGUAGE_SPECIFIC_FALLBACK = "specific_fallback"
INPUT_LANGUAGE_ANY = "any"
INPUT_LANGUAGE_MODES: tuple[str, ...] = (
    INPUT_LANGUAGE_MATCH,
    INPUT_LANGUAGE_SPECIFIC,
    INPUT_LANGUAGE_SPECIFIC_FALLBACK,
    INPUT_LANGUAGE_ANY,
)
InputLanguageMode = Literal["match", "specific", "specific_fallback", "any"]
# "specific" is the strict mode: read ONLY the chosen primary language(s) and
# skip an entity whose content is missing in them. "specific_fallback" is the
# same primary choice with a fallback to any other populated language.
SPECIFIC_INPUT_LANGUAGE_MODES: frozenset[str] = frozenset({INPUT_LANGUAGE_SPECIFIC, INPUT_LANGUAGE_SPECIFIC_FALLBACK})

OUTPUT_ALL = "all"
OUTPUT_SPECIFIC = "specific"
OUTPUT_SOURCE = "source"
OUTPUT_LANGUAGE_MODES: tuple[str, ...] = (OUTPUT_ALL, OUTPUT_SPECIFIC, OUTPUT_SOURCE)
OutputLanguageMode = Literal["all", "specific", "source"]


class SourceLanguagePreconditions(BaseModel):
    """Structured read/output boundary answers persisted with a task recipe."""

    model_config = ConfigDict(frozen=True)

    sources: list[SourceKind] = Field(
        default_factory=list,
        description="Declared input sources; empty means the recipe does not constrain the source.",
    )
    input_language_mode: InputLanguageMode = Field(
        default=INPUT_LANGUAGE_MATCH,
        description="How the input language is chosen (match/specific/specific_fallback/any).",
    )
    input_languages: list[str] = Field(
        default_factory=list,
        description="Primary input language(s), used when the mode is specific or specific_fallback.",
    )
    output_language_mode: OutputLanguageMode = Field(
        default=OUTPUT_SOURCE,
        description="Which entity language row(s) the task writes (all/specific/source).",
    )
    output_languages: list[str] = Field(
        default_factory=list,
        description="Output language(s), used when the mode is specific.",
    )
    input_properties: list[str] = Field(
        default_factory=list,
        description=(
            "Properties declared as inputs (metadata source properties; also the measured-property "
            "read guard for validation: anything not listed is hidden when it is the measured property)."
        ),
    )


__all__ = [
    "INPUT_LANGUAGE_ANY",
    "INPUT_LANGUAGE_MATCH",
    "INPUT_LANGUAGE_MODES",
    "INPUT_LANGUAGE_SPECIFIC",
    "INPUT_LANGUAGE_SPECIFIC_FALLBACK",
    "InputLanguageMode",
    "OUTPUT_ALL",
    "OUTPUT_LANGUAGE_MODES",
    "OUTPUT_SOURCE",
    "OUTPUT_SPECIFIC",
    "OutputLanguageMode",
    "SOURCES",
    "SOURCE_ATTACHMENTS",
    "SOURCE_METADATA",
    "SOURCE_NONE",
    "SOURCE_PDF",
    "SPECIFIC_INPUT_LANGUAGE_MODES",
    "SourceKind",
    "SourceLanguagePreconditions",
]
