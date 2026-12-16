from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

from uwazi_api.domain.property_type import PropertyType


class PropertyStyle(str, Enum):
    """The ``style`` field on a template property — controls how the UI
    renders the property in the entity view.

    Used by both ``image`` and ``preview`` properties. Other property
    types ignore this field.

    Values map directly to Uwazi's on-disk representation. ``EMPTY``
    is the legacy sentinel stored in older Uwazi templates when the
    user did not pick a style; the validator below normalises it to
    ``COVER`` (the default) on read so the LLM never has to deal
    with it. ``FILL`` is a legacy value persisted by older Uwazi
    instances; it is equivalent to ``COVER`` and normalised to it
    on read.

    ``COVER`` is the default: omitting ``style`` (or sending the
    legacy empty string) is treated as a cover-style render.
    """

    COVER = "cover"
    CONTAIN = "contain"
    FILL = "fill"
    EMPTY = ""


def _coerce_property_style(value: Any) -> Any:
    """Normalise the on-disk ``style`` field to a ``PropertyStyle`` member.

    Accepts a string (the raw Uwazi payload), ``None`` (legacy unset /
    explicit "no preference"), or an already-coerced ``PropertyStyle``.
    The empty string, ``None`` (legacy "unset" sentinels), and ``FILL``
    (legacy equivalent of ``COVER``) are all mapped to
    ``PropertyStyle.COVER`` — the documented default — so callers
    always see a concrete, canonical style value.
    """
    _NORMALISE_TO_COVER = {PropertyStyle.EMPTY, PropertyStyle.FILL}
    if value is None:
        return PropertyStyle.COVER
    if isinstance(value, PropertyStyle):
        return PropertyStyle.COVER if value in _NORMALISE_TO_COVER else value
    if isinstance(value, str):
        if value == "" or value == "fill":
            return PropertyStyle.COVER
        return PropertyStyle(value)
    return value


class PropertySchema(BaseModel):
    id: Optional[str] = Field(default=None, alias="_id")
    name: str = ""
    label: str = ""
    type: PropertyType
    noLabel: bool = False
    required: bool = False
    showInCard: bool = False
    filter: bool = False
    defaultfilter: bool = False
    prioritySorting: bool = False
    style: Optional[PropertyStyle] = PropertyStyle.COVER
    generatedId: bool = False
    fullWidth: bool = False
    content: Optional[str] = None
    relationType: Optional[str] = None  # Relationship type ID for relationship properties
    isCommonProperty: bool = False

    @model_validator(mode="before")
    @classmethod
    def _coerce_style(cls, data: Any) -> Any:
        if isinstance(data, dict) and "style" in data:
            data = {**data, "style": _coerce_property_style(data["style"])}
        return data

    @property
    def is_filterable(self) -> bool:
        """Whether search filters may target this property.

        Uwazi's internal date properties (``creationDate`` / ``editDate``) are
        common properties with no ``useAsFilter`` flag, yet the search API
        filters on them like any custom filterable property. Treating them as
        non-filterable made every "added/modified since …" selector fail even
        though the schema prompt (correctly) advertises them as filterable.
        """
        if self.filter:
            return True
        return self.isCommonProperty and self.name in {"creationDate", "editDate"}
