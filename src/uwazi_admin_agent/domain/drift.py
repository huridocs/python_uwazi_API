"""Drift detection between a review run's snapshot and live Uwazi (pure domain).

The review table's rows are a point-in-time projection of Uwazi. Outside edits
(manual or via another tool) and new/deleted entities make that projection
stale. Detection rides Uwazi's server-managed ``editDate`` (bumped on every
save) plus an entity count per template — never full metadata re-reads.

Two levels, cheapest first:

* **Probe** (:class:`DriftProbe`): one ``/api/v2/search`` call asking for the
  10 most recently edited entities' ``sharedId``/``editDate`` (sorted on the
  indexed ``editDate.sort`` sub-field) + one ``count_by_template`` call. Any
  of those ``editDate`` values post-dating the run's baseline — excluding the
  ids the run itself wrote — or a changed count signals drift. Two small
  round-trips, answers "is the table still valid?".
* **Scan** (:class:`DriftReport`): a paged ``/api/v2/search`` over the template
  collecting only ``sharedId``/``editDate`` (~tens of bytes per hit), whose diff
  against the baseline classifies each drift into **modified** (editDate
  advanced), **missing** (deleted in Uwazi) and **new** (created in Uwazi but
  absent from the baseline). Every page stays inside Elasticsearch's result
  window (``from + size <= 10 000``); a template whose rows exceed the window
  is reported as incomplete and its unseen ids are never called missing. A
  fourth kind, **files**, comes from the separate targeted file-set comparison
  (:mod:`uwazi_admin_agent.domain.file_drift`): attaching a supporting file
  does not bump ``editDate``, so editDate alone can never see it.

Baseline bookkeeping: :class:`DriftBaseline` is the per-(sharedId, language)
``editDate`` snapshot recorded at discover/sync time, and
:func:`build_probe_result` / :func:`build_report` hold ALL the comparison and
label logic — the adapter stores and the UI consume, they never re-decide.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class DriftKind(str, Enum):
    """How one entity's relationship to the run changed since the baseline."""

    MODIFIED = "modified"
    FILES = "files"
    NEW = "new"
    MISSING = "missing"


MODIFIED_LABEL: str = "Modified in Uwazi"
FILES_LABEL: str = "Files changed in Uwazi"
NEW_LABEL: str = "New in Uwazi"
MISSING_LABEL: str = "Deleted in Uwazi"

DRIFT_LABEL: dict[DriftKind, str] = {
    DriftKind.MODIFIED: MODIFIED_LABEL,
    DriftKind.FILES: FILES_LABEL,
    DriftKind.NEW: NEW_LABEL,
    DriftKind.MISSING: MISSING_LABEL,
}


class DriftStatus(str, Enum):
    """The review table's last known drift verdict (the banner's text)."""

    UNKNOWN = "unknown"  # never checked, or invalidated by a new apply
    VALID = "valid"  # last probe found no manual edits and no count change
    DRIFTED = "drifted"  # last probe/scan found changes in Uwazi
    ERROR = "error"  # the check itself failed (network/instance down)


class DriftStateRow(BaseModel):
    """One run's persisted check outcome (the ``drift_state`` table row)."""

    model_config = {"frozen": True}

    run_id: str = Field(description="The run the verdict belongs to.")
    status: DriftStatus = Field(description="The last check's verdict.")
    baseline_max_edit_date: int | None = Field(
        default=None,
        description="The baseline's max editDate at the last check (drift = anything newer).",
    )
    live_count: int | None = Field(
        default=None,
        description="The live entity count at the last check; the baseline's expected count.",
    )
    checked_at: datetime | None = Field(default=None, description="When the last check ran (UTC).")
    checked_by: str | None = Field(
        default=None,
        description="Who/what ran it: 'auto' (page open) or the operator's username for a manual click.",
    )
    detail: str | None = Field(
        default=None,
        description="Short human summary of the last check ('3 modified, 1 new'), or the error text.",
    )
    modified_count: int = Field(
        default=0,
        description="Entities modified in Uwazi at the last DRIFTED check (0 for other verdicts).",
    )
    files_count: int = Field(
        default=0,
        description="Entities whose file set changed at the last DRIFTED check (0 for other verdicts).",
    )
    new_count: int = Field(
        default=0,
        description="Entities created in Uwazi since the baseline at the last DRIFTED check.",
    )
    missing_count: int = Field(
        default=0,
        description="Baseline entities deleted in Uwazi at the last DRIFTED check.",
    )

    def change_count(self) -> int:
        """How many entities changed, in any of the four ways (pure)."""
        return self.modified_count + self.files_count + self.new_count + self.missing_count


class DriftBaselineRow(BaseModel):
    """One baseline persistence row (the ``drift_baseline`` table row)."""

    model_config = {"frozen": True}

    run_id: str = Field(description="The run the baseline belongs to.")
    shared_id: str = Field(description="The entity's sharedId.")
    language: str | None = Field(default=None, description="The row's language (None = language-independent group).")
    edit_date: int | None = Field(default=None, description="Uwazi editDate at capture time; None = never seen.")
    title: str | None = Field(default=None, description="Entity title at capture time (for new-entity display).")
    captured_at: datetime | None = Field(default=None, description="When this row was recorded (UTC).")


class DriftEntry(BaseModel):
    """One entity whose state diverged from the baseline."""

    model_config = {"frozen": True}

    shared_id: str = Field(description="The drifted entity's sharedId.")
    kind: DriftKind = Field(description="How it diverged (modified / new / missing).")
    edit_date: int | None = Field(
        default=None,
        description="The live editDate (modified/new); None for missing entities.",
    )


class DriftProbe(BaseModel):
    """The cheap two-request check: is the table still valid?

    ``drifted`` is True iff any probed editDate post-dates the baseline (the
    run's own writes excluded via ``excluded_ids``) or the entity count moved.
    ``entities`` is the ids behind any editDate drift, so a positive probe can
    be followed by a full :func:`build_report` scan.
    """

    model_config = {"frozen": True}

    drifted: bool = Field(description="True when manual edits or count changes were detected.")
    entities: list[DriftEntry] = Field(
        default_factory=list,
        description="The probed entities (not the run's own) whose editDate post-dates the baseline.",
    )
    count_drift: bool = Field(
        default=False,
        description="Live count differs from the baseline; a probe alone cannot prove deletions.",
    )
    live_count: int | None = Field(
        default=None,
        description="The template's live entity count (None = the count request failed).",
    )
    checked_at: datetime = Field(description="When the probe ran (UTC).")
    max_live_edit_date: int | None = Field(
        default=None,
        description="The highest editDate the probe saw (the next baseline's floor).",
    )
    languages_failed: list[str] = Field(
        default_factory=list,
        description="Languages whose probe request failed (the verdict could miss drift in them).",
    )


class DriftReport(BaseModel):
    """The full classification of every drifted entity (the paged scan)."""

    model_config = {"frozen": True}

    modified: list[DriftEntry] = Field(
        default_factory=list,
        description="Entities whose live editDate exceeds their baseline value (run-written ids excluded).",
    )
    files: list[DriftEntry] = Field(
        default_factory=list,
        description="File-operation sources whose live file set differs from the review row's recorded snapshot.",
    )
    new: list[DriftEntry] = Field(
        default_factory=list,
        description="Live entities the baseline never recorded (created in Uwazi after the snapshot).",
    )
    missing: list[DriftEntry] = Field(
        default_factory=list,
        description="Baseline entities no longer present in Uwazi (deleted there).",
    )
    checked_at: datetime = Field(description="When the scan ran (UTC).")
    languages_failed: list[str] = Field(
        default_factory=list,
        description=(
            "Languages that could not be compared (probe/scan failed, or the scan hit the result window); "
            "their ids are kept as present, so no false 'deleted'."
        ),
    )

    def entries(self) -> list[DriftEntry]:
        """All drifted entities, modified → files → new → missing (stable display order)."""
        return [*self.modified, *self.files, *self.new, *self.missing]

    def total(self) -> int:
        return len(self.modified) + len(self.files) + len(self.new) + len(self.missing)


class DriftBaseline(BaseModel):
    """The per-entity ``editDate`` snapshot the probes compare against.

    One row per (sharedId, language) the run covered. ``missing`` rows carry
    ``language=None``. ``captured_at`` is when the row was synced (set by the
    adapter's discovery/apply path, not by the check itself).
    """

    model_config = {"frozen": True}

    run_id: str = Field(description="The run the baseline belongs to.")
    shared_id: str = Field(description="The entity's sharedId.")
    language: str | None = Field(
        default=None,
        description="The entity row's language (None = the language-independent group).",
    )
    edit_date: int | None = Field(
        default=None,
        description="Uwazi's editDate when this run's data was captured; None means never seen (no drift knowledge).",
    )
    captured_at: datetime | None = Field(default=None, description="When this baseline row was last synced (UTC).")


def max_live_edit_date(probed: dict[str, int | None]) -> int | None:
    """The highest parseable editDate among probed hits (pure).

    ``probed`` maps sharedId → editDate (the adapter's flat shape). Non-numeric
    values are ignored; an empty/failed probe returns None so the caller keeps
    the previous baseline's max rather than resetting.
    """
    dates = [v for v in probed.values() if isinstance(v, int) and not isinstance(v, bool)]
    return max(dates) if dates else None


def build_probe_result(
    probed: dict[str, int | None],
    baseline_max_by_shared_id: dict[str, int | None],
    excluded_ids: set[str],
) -> list[DriftEntry]:
    """Classify the probe's hits against the baseline maximums (pure).

    ``probed`` maps sharedId → editDate (ms epoch; None = unparseable), the
    adapter's shape. ``baseline_max_by_shared_id`` maps each baseline sharedId
    to the max editDate recorded for it (None = unknown — treated as no-drift
    so a run synced before this feature cannot be spam-flagged). An id in
    ``excluded_ids`` never counts as drift (a caller-supplied exclusion). The
    drift use case passes NO exclusions: the run's own writes are already folded
    into the baseline by the post-apply re-capture, and excluding its planned
    ids would hide a later edit made by another run.
    """
    entries: list[DriftEntry] = []
    for shared_id, live in probed.items():
        if not isinstance(live, int) or isinstance(live, bool):
            continue
        if shared_id in excluded_ids:
            continue
        base = baseline_max_by_shared_id.get(shared_id)
        if base is None:
            continue
        if live > base:
            entries.append(DriftEntry(shared_id=shared_id, kind=DriftKind.MODIFIED, edit_date=live))
    return entries


def build_report(
    live: list[dict[str, Any]],
    baseline: dict[str, int | None],
    excluded_ids: set[str],
    languages_failed: list[str],
    checked_at: datetime,
    files: list[DriftEntry] | None = None,
    aliases: dict[str, str] | None = None,
    removed_by_run: set[str] | None = None,
) -> DriftReport:
    """The full baseline↔live diff (pure).

    ``live`` is the paged scan's records (``shared_id`` + integer-ish
    ``edit_date``); ``baseline`` maps sharedId → the max recorded editDate
    (None = never seen). Classification:

    * live ``edit_date > baseline`` (and id not in ``excluded_ids``) → **modified**
    * live id absent from the baseline → **new**
    * baseline id absent from the live scan → **missing**, unless any scan
      language failed (a partial scan must not flag deletions it never saw).
    * ``files`` are the file-set entries the caller computed separately (see
      :mod:`uwazi_admin_agent.domain.file_drift`) — editDate cannot see them.

    ``aliases`` maps a baseline sharedId to the id Uwazi minted when this run's
    REVERT re-created it (``EntityIdentity.restored_shared_id``). Uwazi cannot
    resurrect a deleted sharedId, so a delete's undo is a new entity: without
    the alias the run's own revert reads as "1 new in uwazi, 1 deleted in
    uwazi" forever. With it the alias counts as the baseline entry's presence
    (no NEW, no MISSING); ``excluded_ids`` must carry the alias too, so the
    fresh editDate of our own re-create cannot read as MODIFIED.

    A live hit without a parseable editDate cannot prove modification; it
    still counts for presence (its id is not 'missing').

    ``removed_by_run`` names the entities the run ITSELF deleted (the manifest's
    deleted touch-set). Their absence is the run's own write, not drift: a
    Delete task applied from this very table would otherwise report every entity
    it removed as "Deleted in Uwazi" — the operator reading their own deletion
    back as someone else's change. A run-MODIFIED entity that later vanishes is
    still reported, because only the manifest's deleted set lands here.
    """
    aliases = aliases or {}
    removed_by_run = removed_by_run or set()
    alias_targets = set(aliases.values())
    modified: list[DriftEntry] = []
    new: list[DriftEntry] = []
    live_ids: set[str] = set()
    for record in live:
        shared_id = record["shared_id"]
        live_ids.add(shared_id)
        live_date: int | None = None
        if isinstance(record.get("edit_date"), int) and not isinstance(record.get("edit_date"), bool):
            live_date = record["edit_date"]
        if shared_id not in baseline:
            # A re-created entity IS its baseline entry: the id changed, the
            # entity did not. Never report our own revert as drift.
            if shared_id in alias_targets:
                continue
            new.append(DriftEntry(shared_id=shared_id, kind=DriftKind.NEW, edit_date=live_date))
            continue
        base = baseline.get(shared_id)
        if base is not None and live_date is not None and live_date > base and shared_id not in excluded_ids:
            modified.append(DriftEntry(shared_id=shared_id, kind=DriftKind.MODIFIED, edit_date=live_date))
    missing = (
        [
            DriftEntry(shared_id=sid, kind=DriftKind.MISSING)
            for sid in baseline
            if sid not in live_ids and aliases.get(sid) not in live_ids and sid not in removed_by_run
        ]
        if not languages_failed
        else []
    )
    # A source can be both file-drifted and modified/new/missing (e.g. someone
    # saved the entity AND attached a file). Keep the stronger classification
    # once, never the same entity under two labels.
    classified = {entry.shared_id for entry in (*modified, *new, *missing)}
    file_entries = [entry for entry in (files or []) if entry.shared_id not in classified]
    return DriftReport(
        modified=modified,
        files=file_entries,
        new=new,
        missing=missing,
        languages_failed=list(languages_failed),
        checked_at=checked_at,
    )
