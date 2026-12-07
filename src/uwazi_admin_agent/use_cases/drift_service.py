"""Drift detection use case: baseline capture, cheap probe, full scan.

The review table is a snapshot of what Uwazi looked like when the planning pass
ran. A human can edit the instance afterwards, so every Run is preceded by a
drift check: the same entities are compared against the recorded ``editDate``
baseline, and a changed/new/missing entity is surfaced before a write.

This module owns the decisions; the HTTP/disk details stay in the adapters:

- :class:`~uwazi_admin_agent.ports.drift_probe_port.DriftProbePort` answers the
  cheap probe, the full scan and the entity count;
- :class:`~uwazi_admin_agent.ports.drift_store_port.DriftStorePort` persists the
  baseline and the last verdict;
- :class:`~uwazi_admin_agent.ports.backup_store_port.BackupStorePort` supplies
  the run's own written ids (they are never drift);
- the entity repository + cache supply the targeted file-set drift, because
  ``editDate`` cannot see a supporting file that was attached afterwards.

Nothing here knows about the web UI, and nothing here builds a runtime. The
driver passes the ports in, which keeps the use case testable without a live
instance.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from uwazi_admin_agent.configuration import DUMMY_LANGUAGE
from uwazi_admin_agent.domain.drift import (
    MISSING_LABEL,
    MODIFIED_LABEL,
    NEW_LABEL,
    DriftBaselineRow,
    DriftEntry,
    DriftKind,
    DriftReport,
    DriftStateRow,
    DriftStatus,
    build_probe_result,
    build_report,
)
from uwazi_admin_agent.domain.file_drift import changed_file_entities, recorded_file_languages, recorded_file_signatures
from uwazi_admin_agent.domain.file_restore import extract_file_refs
from uwazi_admin_agent.domain.suggestion import SuggestionFilter
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort
from uwazi_admin_agent.ports.cache_invalidation_port import CacheInvalidationPort
from uwazi_admin_agent.ports.drift_probe_port import SEARCH_RESULT_WINDOW, DriftProbePort
from uwazi_admin_agent.ports.drift_store_port import DriftStorePort
from uwazi_admin_agent.ports.entity_repository_port import EntityRepositoryPort

# Probe page size: the fast check reads only the most recently edited entities.
DRIFT_PROBE_LIMIT: int = 10

# A write's ``editDate`` can trail the write by the search index's refresh
# interval. A post-write baseline capture therefore FLOORS the written entities'
# editDate at (capture time + this margin): the run's own write is then already
# covered by the baseline, while a LATER edit by another run (minutes or days
# away) still exceeds it. The margin only has to absorb clock skew between this
# host and the Uwazi server.
BASELINE_WRITE_FLOOR_MARGIN_MS: int = 5_000

# A resolver from the run's template NAME to its id (or None when the template
# is unknown/untemplated). Injected so the use case never reaches into the API
# adapter's ``.client`` attribute.
TemplateIdResolver = Callable[[str | None], str | None]

# The verdict when a non-empty template has no baseline rows: the capture that
# should have filled it could not scan the template (its rows exceed the search
# window), so "no probe found drift" says nothing.
BASELINE_UNUSABLE_DETAIL: str = (
    "no baseline is available for this template; "
    "run “Sync with Uwazi” to capture one (a copy of the table is synced on every apply)"
)


def unfiltered() -> SuggestionFilter:
    """The empty filter (every row of a run)."""
    return SuggestionFilter()


def languages_for_run(run_id: str, store: DriftStorePort) -> list[str]:
    """The DISTINCT languages among the run's rows (the languages the probe covers)."""
    languages = [lang for (_sid, lang) in store.entity_languages(run_id, unfiltered()) if lang]
    if not languages:
        return [DUMMY_LANGUAGE]
    distinct: list[str] = []
    for lang in languages:
        if lang not in distinct:
            distinct.append(lang)
    return distinct


def baseline_rows_from_store(store: DriftStorePort, run_id: str) -> dict[str, int | None]:
    """``sharedId -> max recorded editDate`` (None kept for never-seen entities)."""
    out: dict[str, int | None] = {}
    for row in store.drift_baseline(run_id):
        current = out.get(row.shared_id)
        if row.edit_date is not None and (current is None or row.edit_date > current):
            out[row.shared_id] = row.edit_date
        elif row.shared_id not in out:
            out[row.shared_id] = None
    return out


def baseline_max(store: DriftStorePort, run_id: str) -> int | None:
    """The baseline's max editDate overall (None when empty or nothing recorded)."""
    values = [row.edit_date for row in store.drift_baseline(run_id) if row.edit_date is not None]
    return max(values) if values else None


def baseline_failure_verdict(scan_failed: list[str]) -> tuple[DriftStatus, str] | None:
    """The state to persist when a baseline capture FAILED for some language (pure).

    ``None`` means every language produced a scan, so the caller may replace the
    stored baseline (a scan that only reached the search window still yields a
    usable RECENT-EDIT baseline — see :func:`window_limited_detail`). A failed
    request is retryable (UNKNOWN) and must not replace the existing baseline:
    persisting the other languages would silently drop the failed one's ids.
    """
    if not scan_failed:
        return None
    labels = ", ".join(scan_failed)
    return DriftStatus.UNKNOWN, f"baseline incomplete ({labels})"


WINDOW_LIMITED_PREFIX: str = "limited check:"


def window_limited_detail(live_count: int | None) -> str:
    """The banner/tooltip note for a baseline covering only the search window (pure).

    Uwazi/Elasticsearch returns at most 10,000 hits for one search, so a larger
    template can only be baselined for its most recently edited entities. The
    check is still meaningful — any manual edit makes an entity recent, and the
    scan is sorted by editDate descending — but the note says what is NOT
    compared so "Up to date" is not overclaimed.
    """
    total = f"the template has {live_count:,} entities" if live_count is not None else "the template is larger"
    return (
        f"{WINDOW_LIMITED_PREFIX} compared the {SEARCH_RESULT_WINDOW:,} most recently edited entities of this template "
        f"({total}); Uwazi's search window cannot return older entities"
    )


def baseline_is_window_limited(baseline_entries: int, live_count: int | None) -> bool:
    """Whether a baseline covers fewer entities than the template holds (pure).

    ``baseline_entries`` is the number of DISTINCT entities in the baseline.
    Equal or greater means the scanned prefix covered the whole template (the
    latter also happens after deletions), so the comparison is complete.
    """
    return baseline_entries > 0 and live_count is not None and baseline_entries < live_count


def baseline_missing(baseline_entries: int, live_count: int | None) -> bool:
    """True when a non-empty template has no baseline rows to compare (pure)."""
    return baseline_entries == 0 and (live_count or 0) > 0


def run_removed_ids(manifest: Any) -> set[str]:
    """The entities whose absence is the run's OWN writing (pure).

    Two cases, both the run's own doing and therefore never drift:

    * ``deleted`` — the run deleted them (through this very review table, so a
      completed Delete task must not read back as "Deleted in Uwazi");
    * a ``created`` entity whose revert already undid it — the revert's undo of
      a create is a deletion, so it has vanished too. Only entities the revert
      actually marked reverted count; a create still standing is present live
      and never reaches the missing branch.
    """
    created_and_reverted = {entry.shared_id for entry in manifest.created} & set(manifest.reverted_shared_ids)
    return {entry.shared_id for entry in manifest.deleted} | created_and_reverted


def dominant_template_name(store: DriftStorePort, run_id: str) -> str | None:
    """The most frequent template name among the run's rows (None when none)."""
    rows, _total = store.entity_rows(run_id, unfiltered())
    tally: dict[str, int] = {}
    for row in rows:
        for name in row.template_names:
            tally[name] = tally.get(name, 0) + 1
    if not tally:
        return None
    return max(tally.items(), key=lambda kv: kv[1])[0]


def file_drift_entries(
    store: DriftStorePort,
    entity_repository: EntityRepositoryPort | None,
    cache: CacheInvalidationPort | None,
    run_id: str,
) -> list[DriftEntry]:
    """The file-set drift of the sources a run's file operations snapshot.

    ``editDate`` cannot see a newly attached supporting file, so the review
    row's own ``merge_files`` snapshot is the baseline: every source named by a
    merge/move row is re-read and its live file identities are compared with
    what the table recorded.

    Reads are language-aware on purpose: each recorded file carries the entity
    row language it was read from, and only those rows are re-read (a source
    with no recorded files is read in the default language — what a
    language-less read recorded from). Comparing against EVERY run language
    would make a multi-language source look permanently stale whenever a row
    the move never reads holds files the table never planned to copy.

    Cost is one raw read per (source, recorded language), bounded by the run's
    file operations — NOT the template. The entity cache is invalidated first,
    because a cached raw predates a file-only change exactly like the editDate
    does. A source whose read fails is skipped (an unread source must never
    look like "all its files were deleted"). Called from worker threads only,
    so ``asyncio.run`` is safe.
    """
    rows = store.file_operation_rows(run_id)
    recorded = recorded_file_signatures(rows)
    if not recorded:
        return []
    if entity_repository is None:
        logger.warning("file drift: no entity repository — file snapshots not checked")
        return []
    languages_by_source = recorded_file_languages(rows)
    shared_ids = sorted(recorded)
    if cache is not None:
        cache.invalidate_entities(shared_ids)

    async def _read_live() -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
        live: dict[str, list[dict[str, Any]]] = {}
        unreadable: set[str] = set()
        for shared_id in shared_ids:
            refs: list[dict[str, Any]] = []
            failed = False
            for language in sorted(languages_by_source.get(shared_id) or {DUMMY_LANGUAGE}):
                try:
                    raw = await entity_repository.get_raw_by_shared_id(shared_id, language)
                except Exception as exc:  # noqa: BLE001 — an unread source cannot prove drift
                    logger.warning("file drift: could not read {} ({}): {}", shared_id, language, exc)
                    failed = True
                    continue
                refs.extend(ref.model_dump() for ref in extract_file_refs(raw))
            if failed:
                unreadable.add(shared_id)
            else:
                live[shared_id] = refs
        return live, unreadable

    live, unreadable = asyncio.run(_read_live())
    compared = {source: signature for source, signature in recorded.items() if source not in unreadable}
    return [DriftEntry(shared_id=source, kind=DriftKind.FILES) for source in changed_file_entities(compared, live)]


def scan_drift_report(
    store: DriftStorePort,
    drift_probe: DriftProbePort,
    entity_repository: EntityRepositoryPort | None,
    cache: CacheInvalidationPort | None,
    backup_store: BackupStorePort,
    run_id: str,
    template_id: str,
    now: datetime,
) -> DriftReport:
    """Full paged diff against the baseline for one resolved template id.

    A language the scan cannot cover completely (failure, or the template's rows
    exceed the search window) is reported in ``languages_failed`` and its unseen
    ids are never classified as missing.
    """
    manifest = backup_store.load_manifest(run_id)
    aliases = {entry.shared_id: entry.restored_shared_id for entry in manifest.deleted if entry.restored_shared_id}
    # No excluded ids: the run's own writes are folded into the baseline by the
    # post-apply re-capture, and excluding its PLANNED ids would hide a later
    # edit to the same entity made by another run or a human.
    languages = languages_for_run(run_id, store)
    live: list[dict[str, Any]] = []
    scan_failed: list[str] = []
    for language in languages:
        try:
            scan = drift_probe.scan_template(template_id, language)
        except Exception as exc:  # noqa: BLE001 — one language failing keeps the others
            logger.warning("table refresh drift scan failed {}: {}", language, exc)
            scan_failed.append(language)
            continue
        if not scan.complete:
            logger.warning(
                "table refresh drift scan incomplete {} (template={}): reached the {}-hit search window",
                language,
                template_id,
                SEARCH_RESULT_WINDOW,
            )
            scan_failed.append(language)
        live.extend({"shared_id": shared_id, "edit_date": edit_date} for shared_id, edit_date in scan.entries.items())
    try:
        file_entries = file_drift_entries(store, entity_repository, cache, run_id)
    except Exception as exc:  # noqa: BLE001 — file drift is additive; the editDate diff still stands
        logger.warning("table refresh file drift failed: {}", exc)
        file_entries = []
    return build_report(
        live=live,
        baseline=baseline_rows_from_store(store, run_id),
        excluded_ids=set(),
        languages_failed=scan_failed,
        checked_at=now,
        files=file_entries,
        aliases=aliases,
        removed_by_run=run_removed_ids(manifest),
    )


def sync_drift_baseline(
    store: DriftStorePort,
    drift_probe: DriftProbePort | None,
    template_id_resolver: TemplateIdResolver,
    run_id: str,
    edit_date_floor_by_shared_id: Mapping[str, int] | None = None,
) -> int:
    """Record ``(sharedId, language) -> editDate`` for the run's template snapshot.

    Paged ``/api/v2/search`` per covered language, editDate + sharedId only.
    Returns the number of baseline rows written — 0 when a language's scan
    FAILED (a partial capture must not silently replace the existing baseline).

    ``edit_date_floor_by_shared_id`` raises the recorded editDate for entities
    the caller just wrote: the search index can still serve the PRE-write
    editDate, and without the floor the very next check would report the run's
    own write as drift. Other entities are recorded exactly as scanned, so a
    later edit by another run still counts.

    A template larger than Uwazi's 10,000-hit search window gets a PARTIAL
    baseline of its most recently edited entities, with a ``limited check`` note
    on the stored state. The old code refused to persist anything in that case,
    so every check on such a template (including the operator's own 10,000-row
    task) failed with "no baseline was captured" forever. The scan is sorted by
    ``-editDate``, so any entity a human edits becomes recent and lands in the
    compared prefix; what the note honestly excludes is new/deleted detection
    for entities older than the window.
    """
    if drift_probe is None:
        logger.warning("drift probe not wired — baseline not synced for {}", run_id)
        return 0
    template_name = dominant_template_name(store, run_id)
    template_id = template_id_resolver(template_name)
    now = datetime.now(timezone.utc)
    languages = languages_for_run(run_id, store)
    rows: list[DriftBaselineRow] = []
    scan_failed: list[str] = []
    scan_incomplete: list[str] = []
    try:
        if template_id:
            for language in languages:
                try:
                    scan = drift_probe.scan_template(template_id, language)
                except Exception as exc:  # noqa: BLE001 — one language failing keeps the others
                    logger.warning("drift baseline scan failed {}: {}", language, exc)
                    scan_failed.append(language)
                    continue
                if not scan.complete:
                    logger.warning(
                        "drift baseline scan window-limited {} (template={}): reached the {}-hit search window",
                        language,
                        template_id,
                        SEARCH_RESULT_WINDOW,
                    )
                    scan_incomplete.append(language)
                for shared_id, edit_date in scan.entries.items():
                    floor = (edit_date_floor_by_shared_id or {}).get(shared_id)
                    if floor is not None and (edit_date is None or edit_date < floor):
                        edit_date = floor
                    rows.append(
                        DriftBaselineRow(
                            run_id=run_id,
                            shared_id=shared_id,
                            language=language,
                            edit_date=edit_date,
                            title=None,
                            captured_at=now,
                        )
                    )
            try:
                live_count = drift_probe.count_by_template(template_id)
            except Exception as exc:  # noqa: BLE001 — the scanned rows are still a usable baseline
                logger.warning("drift baseline count failed for {}: {}", run_id, exc)
                live_count = None
        else:
            # No template in the rows: capture only the run's own (sharedId,
            # language) rows with no editDate — a probe can then never flag
            # them as drift (their baseline date is unknown, treated valid).
            for shared_id, lang in store.entity_languages(run_id, unfiltered()):
                rows.append(
                    DriftBaselineRow(
                        run_id=run_id,
                        shared_id=shared_id,
                        language=lang,
                        edit_date=None,
                        title=None,
                        captured_at=now,
                    )
                )
            live_count = None
    except Exception as exc:  # noqa: BLE001 — baseline failure leaves no drift verdict
        logger.warning("drift baseline sync failed for {}: {}", run_id, exc)
        return 0
    verdict = baseline_failure_verdict(scan_failed)
    if verdict is not None:
        status, detail = verdict
        prior = store.drift_state(run_id)
        store.set_drift_state(
            run_id,
            status=status,
            checked_at=now,
            checked_by="sync",
            # Keep the previous count so a later probe still sees count-only
            # drift instead of silently accepting the new total as expected.
            live_count=prior.live_count if prior is not None else None,
            detail=detail,
        )
        return 0
    store.replace_drift_baseline(run_id, rows)
    # A capture taken from live Uwazi a moment ago cannot be stale, so the
    # post-Run/post-revert banner reads "Up to date". A window-limited capture
    # carries the honest note so "Up to date" never overclaims an exact whole-
    # template comparison.
    limited_detail = window_limited_detail(live_count) if scan_incomplete else None
    store.set_drift_state(
        run_id,
        status=DriftStatus.VALID,
        checked_at=now,
        checked_by="sync",
        live_count=live_count,
        detail=limited_detail,
    )
    return len(rows)


def check_drift(
    store: DriftStorePort,
    drift_probe: DriftProbePort | None,
    backup_store: BackupStorePort,
    entity_repository: EntityRepositoryPort | None,
    cache: CacheInvalidationPort | None,
    template_id_resolver: TemplateIdResolver,
    run_id: str,
    by: str = "auto",
) -> DriftStateRow:
    """Check whether Uwazi drifted since the baseline; persist + return the verdict.

    Cheap first (probe + count, one request per language + one count); only a
    flagged probe pays the full paged diff. A scan that cannot cover a language
    (failure, or a template whose rows exceed the search window) is reported as
    an incomplete comparison — the probe's flag is never presented as a
    confirmed, complete diff. Any failure flips the verdict to ERROR — the
    banner says so and the check can be retried; correctness never relies on a
    failed probe's silence. A template with no usable baseline reads ERROR too:
    an empty baseline over a non-empty template must never read as VALID.
    """
    now = datetime.now(timezone.utc)
    if drift_probe is None:
        state = DriftStateRow(
            run_id=run_id,
            status=DriftStatus.UNKNOWN,
            checked_at=now,
            checked_by=by,
            detail="not configured for this run",
        )
        store.set_drift_state(
            run_id,
            status=state.status,
            checked_at=now,
            checked_by=by,
            detail=state.detail,
        )
        return state
    manifest = backup_store.load_manifest(run_id)
    # The alias mapping keeps a reverted DELETE from reading as drift: the diff
    # treats the minted id as the baseline entry's presence (no NEW, no MISSING).
    #
    # Do NOT exclude the run's own write ids: the baseline is re-captured after
    # every apply (``refresh_baseline_after_run``), so its own writes are already
    # the reference. Excluding the planned ids hid a LATER edit to the same
    # entity made by another run — a sibling run applying a suggestion left this
    # table reading "Up to date".
    aliases = {entry.shared_id: entry.restored_shared_id for entry in manifest.deleted if entry.restored_shared_id}

    baseline_max_edit_date = baseline_max(store, run_id)
    template_name = dominant_template_name(store, run_id)
    template_id = template_id_resolver(template_name)
    if template_id is None:
        state = DriftStateRow(
            run_id=run_id,
            status=DriftStatus.UNKNOWN,
            checked_at=now,
            checked_by=by,
            detail="no template recorded, so this run cannot be compared with Uwazi",
        )
        store.set_drift_state(
            run_id,
            status=state.status,
            checked_at=now,
            checked_by=by,
            detail=state.detail,
        )
        return state
    languages = languages_for_run(run_id, store)
    try:
        probed: dict[str, int | None] = {}
        languages_failed: list[str] = []
        for language in languages:
            try:
                probed.update(drift_probe.probe_recent(template_id, language, DRIFT_PROBE_LIMIT))
            except Exception as exc:  # noqa: BLE001 — one language failing keeps the others
                logger.warning("drift probe failed {}: {}", language, exc)
                languages_failed.append(language)
        live_count: int | None = None
        count_failed = False
        try:
            live_count = drift_probe.count_by_template(template_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("drift count failed: {}", exc)
            count_failed = True

        baseline_map = baseline_rows_from_store(store, run_id)
        if not baseline_map and template_id is not None:
            # No baseline at all (a task created before the window-limited
            # capture existed): capture one now instead of reporting "Check
            # failed" forever. The capture is the same one generation/apply
            # runs, and the probe below then measures against it.
            logger.info("drift check: capturing the missing baseline for run={}", run_id)
            sync_drift_baseline(store, drift_probe, template_id_resolver, run_id)
            baseline_map = baseline_rows_from_store(store, run_id)
        # A baseline that covers fewer entities than the template holds could
        # only scan Uwazi's 10,000-hit search window: the check is still real
        # (manual edits become recent and land in the sorted prefix), but the
        # verdict must say it is a LIMITED comparison instead of failing.
        # The previous state can already say the baseline is window-limited (the
        # capture note): keep that honesty even if this check's count call
        # failed and cannot recompute the comparison size.
        baseline_count = store.drift_state(run_id)
        prior_limited = baseline_count is not None and (baseline_count.detail or "").startswith(WINDOW_LIMITED_PREFIX)
        window_limited = baseline_is_window_limited(len(baseline_map), live_count) or prior_limited
        limited_detail = window_limited_detail(live_count) if window_limited else None
        entries = build_probe_result(probed, baseline_map, set())
        baseline_count_value = baseline_count.live_count if baseline_count is not None else None
        count_drift = live_count is not None and baseline_count_value is not None and live_count != baseline_count_value
        try:
            file_entries = file_drift_entries(store, entity_repository, cache, run_id)
        except Exception as exc:  # noqa: BLE001 — file drift is additive; editDate/count still decide
            logger.warning("file drift check failed: {}", exc)
            file_entries = []
        if entries or count_drift or file_entries:
            # Flagged: pay the full diff for the precise classification + counts.
            try:
                live: list[dict[str, Any]] = []
                scan_failed: list[str] = []
                scan_incomplete: list[str] = []
                for language in [lang for lang in languages if lang not in languages_failed]:
                    try:
                        scan = drift_probe.scan_template(template_id, language)
                    except Exception:  # noqa: BLE001
                        scan_failed.append(language)
                        continue
                    if not scan.complete:
                        scan_incomplete.append(language)
                    live.extend({"shared_id": sid, "edit_date": dt} for sid, dt in scan.entries.items())
                # A probe-failed language was never scanned: it must count as
                # failed here too, or every one of its baseline rows reads as
                # "Deleted in Uwazi" although nothing was checked.
                unscanned = list(dict.fromkeys([*languages_failed, *scan_failed, *scan_incomplete]))
                report = build_report(
                    live=live,
                    baseline=baseline_map,
                    excluded_ids=set(),
                    languages_failed=unscanned,
                    checked_at=now,
                    files=file_entries,
                    aliases=aliases,
                    removed_by_run=run_removed_ids(manifest),
                )
                live_count_stored = live_count if live_count is not None else baseline_count_value
                if report.total() == 0 and not report.languages_failed:
                    # The probe/count flagged something the full diff then
                    # explained away: the run's own re-created entities (their
                    # fresh ids move the count and the editDates), or rows the
                    # diff correctly attributes to the run itself. Painting
                    # "Out of date" with an empty summary told the operator
                    # Uwazi had drifted because of the change they just made
                    # from this very table.
                    store.set_drift_state(
                        run_id,
                        status=DriftStatus.VALID,
                        checked_at=now,
                        checked_by=by,
                        baseline_max_edit_date=baseline_max_edit_date,
                        live_count=live_count_stored,
                        detail=window_limited_detail(live_count_stored) if window_limited else None,
                    )
                    final_valid = store.drift_state(run_id)
                    return final_valid or DriftStateRow(run_id=run_id, status=DriftStatus.VALID, checked_at=now)
                summary = drift_detail(report)
                status = DriftStatus.DRIFTED
                store.set_drift_state(
                    run_id,
                    status=status,
                    checked_at=now,
                    checked_by=by,
                    baseline_max_edit_date=baseline_max_edit_date,
                    live_count=live_count_stored,
                    detail=summary,
                    modified_count=len(report.modified),
                    files_count=len(report.files),
                    new_count=len(report.new),
                    missing_count=len(report.missing),
                )
                return store.drift_state(run_id) or DriftStateRow(run_id=run_id, status=status, checked_at=now)
            except Exception as exc:
                logger.warning("drift scan failed: {}", exc)
                store.set_drift_state(
                    run_id,
                    status=DriftStatus.DRIFTED,
                    checked_at=now,
                    checked_by=by,
                    baseline_max_edit_date=baseline_max_edit_date,
                    live_count=live_count if live_count is not None else baseline_count_value,
                    detail="changes detected (the detailed comparison failed)",
                )
                return store.drift_state(run_id) or DriftStateRow(run_id=run_id, status=DriftStatus.DRIFTED, checked_at=now)

        if languages_failed or count_failed:
            status = DriftStatus.ERROR
            detail: str | None = f"the comparison failed ({', '.join([*languages_failed] or ['count'])}) — retry"
        elif baseline_missing(len(baseline_map), live_count):
            # The probe saw nothing because it had nothing to compare: the
            # capture that should have filled the baseline hit the search
            # window. Claiming "Up to date" here would hide every edit on a
            # template too large to scan.
            status = DriftStatus.ERROR
            detail = BASELINE_UNUSABLE_DETAIL
        else:
            status = DriftStatus.VALID
            detail = limited_detail
        store.set_drift_state(
            run_id,
            status=status,
            checked_at=now,
            checked_by=by,
            baseline_max_edit_date=baseline_max_edit_date,
            live_count=live_count if live_count is not None else baseline_count_value,
            detail=detail,
        )
        final = store.drift_state(run_id)
        return final or DriftStateRow(run_id=run_id, status=status, checked_at=now)
    except Exception as exc:  # noqa: BLE001 — a crash in the check is an ERROR verdict, not a silence
        logger.exception("drift check crashed")
        store.set_drift_state(
            run_id,
            status=DriftStatus.ERROR,
            checked_at=now,
            checked_by=by,
            detail=f"unexpected error: {exc}",
        )
        final = store.drift_state(run_id)
        return final or DriftStateRow(run_id=run_id, status=DriftStatus.ERROR, checked_at=now)


def drift_detail(report: DriftReport) -> str:
    """The banner's one-line drift summary, naming an incomplete comparison (pure).

    A probe can flag drift (a count move, a recent editDate) that the full scan
    cannot classify because the template outgrew the search window. The banner
    must say so instead of rendering "Out of date" with no explanation.
    """
    parts: list[str] = []
    if report.modified:
        parts.append(f"{len(report.modified)} {MODIFIED_LABEL.lower()}")
    if report.files:
        # The count is entities whose file set moved, not a file count: "1 file
        # changed" would be a lie when one source gained three attachments.
        count = len(report.files)
        parts.append(f"{count} {'entity' if count == 1 else 'entities'} with changed files in uwazi")
    if report.new:
        parts.append(f"{len(report.new)} {NEW_LABEL.lower()}")
    if report.missing:
        parts.append(f"{len(report.missing)} {MISSING_LABEL.lower()}")
    detail = ", ".join(parts)
    if not report.languages_failed:
        return detail
    note = f"comparison incomplete ({', '.join(report.languages_failed)})"
    return f"{detail}; {note}" if detail else note


def refresh_baseline_after_run(
    store: DriftStorePort,
    drift_probe: DriftProbePort | None,
    template_id_resolver: TemplateIdResolver,
    run_id: str,
    written_shared_ids: Iterable[str] = (),
) -> None:
    """After an apply/revert: re-sync the baseline (best effort; never fail the write).

    ``written_shared_ids`` are the entities the operation just wrote. Their
    editDate is FLOORED at the capture time (+ a small skew margin) because the
    search index can still serve the PRE-write editDate; without the floor the
    next check reports the run's own write as drift once the index catches up.
    Ids not written now are recorded exactly as scanned, so a later edit by
    another run still counts as drift.
    """
    floor = int(datetime.now(timezone.utc).timestamp() * 1000) + BASELINE_WRITE_FLOOR_MARGIN_MS
    floors = {shared_id: floor for shared_id in written_shared_ids}
    try:
        sync_drift_baseline(
            store,
            drift_probe,
            template_id_resolver,
            run_id,
            edit_date_floor_by_shared_id=floors or None,
        )
    except Exception as exc:  # noqa: BLE001 — the apply succeeded; drift bookkeeping must not fail it
        logger.warning("post-run baseline sync failed for {}: {}", run_id, exc)
        store.drift_mark_stale(run_id)


__all__ = [
    "BASELINE_UNUSABLE_DETAIL",
    "DRIFT_PROBE_LIMIT",
    "TemplateIdResolver",
    "WINDOW_LIMITED_PREFIX",
    "baseline_failure_verdict",
    "baseline_is_window_limited",
    "baseline_max",
    "baseline_missing",
    "baseline_rows_from_store",
    "check_drift",
    "dominant_template_name",
    "drift_detail",
    "file_drift_entries",
    "languages_for_run",
    "refresh_baseline_after_run",
    "run_removed_ids",
    "scan_drift_report",
    "sync_drift_baseline",
    "unfiltered",
    "window_limited_detail",
]
