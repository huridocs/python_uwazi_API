"""Drift probe port: read Uwazi's editDate signals without full entity re-reads.

Two queries, both served from Elasticsearch (``/api/v2/search``):

* ``probe`` — the top N entities of one template sorted by ``editDate`` (the
  indexed ``editDate.sort`` sub-field), each hit reduced to
  ``(sharedId, editDate)``. Answering "did anything change recently?" costs
  one small request per covered language.
* ``scan`` — the same query paged across the template for the full
  baseline-diff. Only sharedId/editDate are read, and every page stays inside
  Elasticsearch's result window (``from + size <= 10 000``). A template with
  more hit rows than the window cannot be enumerated: the scan returns the
  reachable prefix with ``complete=False`` instead of claiming the set was
  exhausted.
* ``count`` — ``GET /api/v2/entities/count_by_template`` (a Mongo count),
  which catches deletions ``editDate`` cannot see.

The language dimension follows the search API's own semantics: the route
always applies a ``term: { language }`` filter from the request locale, so
one call covers one language (the adapter sets ``Accept-Language`` plus the
``locale`` cookie per call).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from uwazi_api.domain.search_pages import MAX_RESULT_WINDOW

SEARCH_RESULT_WINDOW: int = MAX_RESULT_WINDOW  # Elasticsearch index.max_result_window


@dataclass(frozen=True)
class TemplateScan:
    """One language's scan of a template (``sharedId -> editDate``).

    ``complete`` is False when the scan stopped at the result window without
    proving the template was exhausted. ``entries`` is then only the reachable
    prefix (most recently edited first, since the scan pages on ``-editDate``),
    and a caller must NEVER infer that an entity it did not see is missing.
    """

    entries: dict[str, int | None] = field(default_factory=dict)
    complete: bool = True


class DriftProbePort(ABC):
    """Read-only editDate signals over a Uwazi instance."""

    @abstractmethod
    def probe_recent(self, template_id: str, language: str, limit: int = 10) -> dict[str, int | None]:
        """The ``limit`` most-recently-edited entities of one template.

        Returns ``sharedId -> editDate`` (ms epoch; a hit without a parseable
        editDate maps to None). Failures raise — the caller decides whether a
        failed probe means 'unknown' or is fatal for the verdict.
        """
        ...

    @abstractmethod
    def scan_template(self, template_id: str, language: str, page_size: int = SEARCH_RESULT_WINDOW) -> TemplateScan:
        """The reachable part of one template as ``sharedId -> editDate``.

        Pages inside the result window. A scan that reaches the window without
        exhausting the template returns ``complete=False`` and the prefix it
        could read; failures raise.
        """
        ...

    @abstractmethod
    def count_by_template(self, template_id: str) -> int:
        """The template's entity count (``/api/v2/entities/count_by_template``)."""
        ...
