"""``UwaziClient``-backed drift probe over the ``/api/v2/search`` route.

The route always applies a ``term: { language }`` filter from the request
locale, so the adapter sets ``Accept-Language`` + the ``locale`` cookie per
call; ``fields[]=sharedId&fields[]=editDate`` collapses each hit
to the two fields the comparison needs (``buildQuery`` maps ``query.fields``
onto Elastic ``_source.includes``); ``sort=-editDate`` rides the indexed
``editDate.sort`` sub-field; ``page.limit``/``page.offset`` drive pagination.

The full scan never asks for a page whose ``offset + size`` exceeds
Elasticsearch's result window (a widened request is rejected outright), and a
scan that reaches the window reports itself incomplete instead of presenting a
truncated prefix as the whole template.

``count_by_template`` goes to ``/api/v2/entities/count_by_template``
(the Mongo distinct-sharedId count) — the deletion signal ``editDate`` can
never show.

Errors raise (the port documents it); :mod:`uwazi_admin_agent.drivers.web.run_service`
decides the verdict's fall-back behavior. Sync ``requests`` calls inside async
signatures, matching the other adapters.
"""

from __future__ import annotations

import json
from typing import Any, override

from uwazi_admin_agent.ports.drift_probe_port import DriftProbePort, TemplateScan
from uwazi_api.client import UwaziClient
from uwazi_api.domain.search_pages import MAX_RESULT_WINDOW, scan_page_sizes

_RECENT_SORT: str = "-editDate"  # the indexed ``editDate.sort`` sub-field


def _parse_dates(rows: list[dict[str, Any]]) -> dict[str, int | None]:
    """``sharedId -> editDate`` from search hits; non-numeric editDates map to None."""
    out: dict[str, int | None] = {}
    for row in rows:
        shared_id = row.get("sharedId")
        if not isinstance(shared_id, str) or not shared_id:
            continue
        raw = row.get("editDate")
        edit_date: int | None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            try:
                edit_date = int(str(raw))
            except (TypeError, ValueError):
                edit_date = None
        else:
            edit_date = int(raw)
        out[shared_id] = edit_date
    return out


class UwaziDriftProbe(DriftProbePort):
    """EditDate/count probes over a :class:`UwaziClient`."""

    def __init__(self, client: UwaziClient) -> None:
        self._client: UwaziClient = client

    def _search_rows(
        self,
        template_id: str,
        language: str,
        limit: int,
        offset: int = 0,
        sort: str | None = None,
    ) -> list[dict[str, Any]]:
        """One ``/api/v2/search`` request's raw hits (``sharedId``/``editDate`` fields)."""
        params: list[tuple[str, Any]] = [
            ("filter[template]", template_id),
            ("fields[]", "sharedId"),
            ("fields[]", "editDate"),
            ("page[limit]", limit),
        ]
        if sort:
            params.append(("sort", sort))
        if offset:
            params.append(("page[offset]", offset))
        response = self._client.http.request_adapter.get(
            url=f"{self._client.http.url}/api/v2/search",
            headers={**self._client.http.headers, "Accept-Language": language},
            params=params,
            cookies={"locale": language},
        )
        if response.status_code != 200:
            body = response.content.decode("utf-8", errors="replace")
            raise RuntimeError(f"drift search failed: status={response.status_code}, body={body[:300]}")
        data = json.loads(response.content).get("data", [])
        return data if isinstance(data, list) else []

    @override
    def probe_recent(self, template_id: str, language: str, limit: int = 10) -> dict[str, int | None]:
        return _parse_dates(self._search_rows(template_id, language, limit, sort=_RECENT_SORT))

    @override
    def scan_template(
        self,
        template_id: str,
        language: str,
        page_size: int = MAX_RESULT_WINDOW,
    ) -> TemplateScan:
        """Paged scan that never requests a page outside the result window.

        :func:`scan_page_sizes` plans ``(offset, size)`` pairs satisfying
        ``offset + size <= index.max_result_window``. A page shorter than asked
        for proves exhaustion (``complete=True``); a plan that ends at the
        window cannot prove it, so the result is the reachable prefix with
        ``complete=False`` — never a silent "everything else is gone".
        """
        collected: dict[str, int | None] = {}
        for offset, size in scan_page_sizes(page_size):
            rows = self._search_rows(template_id, language, size, offset, _RECENT_SORT)
            collected.update(_parse_dates(rows))
            if len(rows) < size:
                return TemplateScan(entries=collected, complete=True)
        return TemplateScan(entries=collected, complete=False)

    @override
    def count_by_template(self, template_id: str) -> int:
        response = self._client.http.request_adapter.get(
            url=f"{self._client.http.url}/api/v2/entities/count_by_template",
            headers=self._client.http.headers,
            params={"templateId": template_id},
        )
        if response.status_code != 200:
            raise RuntimeError(f"count_by_template failed: status={response.status_code}")
        value = json.loads(response.content)
        if isinstance(value, dict):
            value = value.get("count", 0)
        return int(value)
