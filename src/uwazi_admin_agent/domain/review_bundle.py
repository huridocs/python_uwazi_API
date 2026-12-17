"""Portable review-bundle models: a run's review table without entity backups.

A review bundle carries one run's review result between two admin agents that
point at the SAME Uwazi instance. It includes the manifest, script, prompt
metadata, review rows/pass, validation set/score, drift state, audit history
and prompt feedback/thread — but NEVER entity snapshots or captured file
bytes. The receiving agent can review the rows and execute pending work; it
cannot revert writes performed before the import.
"""

from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from uwazi_admin_agent.domain.audit_record import AuditRecord
from uwazi_admin_agent.domain.drift import DriftBaselineRow, DriftStateRow
from uwazi_admin_agent.domain.manifest import MigrationManifest
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry
from uwazi_admin_agent.domain.review_pack import ReviewPackThread
from uwazi_admin_agent.domain.run_name import validate_run_name
from uwazi_admin_agent.domain.suggestion import PredictionPass, Suggestion
from uwazi_admin_agent.domain.validation import ValidationScore, ValidationSet

REVIEW_BUNDLE_FORMAT_VERSION = 1


class ReviewBundle(BaseModel):
    """One run's review table and the artifacts needed to inspect/execute it."""

    model_config = ConfigDict(frozen=True)

    format_version: int = REVIEW_BUNDLE_FORMAT_VERSION
    exported_at: datetime
    source_instance: str
    app_version: str = ""
    run_id: str
    manifest: MigrationManifest
    script: str = ""
    prompt_yaml: str = ""
    validation_set: ValidationSet | None = None
    validation_score: ValidationScore | None = None
    audit: list[AuditRecord] = Field(default_factory=list)
    prediction_pass: PredictionPass | None = None
    suggestions: list[Suggestion] = Field(default_factory=list)
    drift_baseline: list[DriftBaselineRow] = Field(default_factory=list)
    drift_state: DriftStateRow | None = None
    prompt_thread: ReviewPackThread | None = None
    feedback: list[FeedbackEntry] = Field(default_factory=list)


def parse_review_bundle(text: str) -> ReviewBundle:
    """Parse and validate review-bundle JSON text (pure)."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"The review bundle is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("The review bundle is not valid JSON: expected a JSON object")
    version = data.get("format_version")
    if version != REVIEW_BUNDLE_FORMAT_VERSION:
        raise ValueError(f"Unsupported review bundle version: {version!r}")
    try:
        bundle = ReviewBundle.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"The review bundle is invalid: {exc}") from exc
    run_id = validate_run_name(bundle.run_id)
    if bundle.manifest.run_id != run_id:
        raise ValueError("The review bundle manifest does not match its run id")
    if bundle.prediction_pass is not None and bundle.prediction_pass.run_id != run_id:
        raise ValueError("The review bundle prediction pass does not match its run id")
    if any(suggestion.run_id != run_id for suggestion in bundle.suggestions):
        raise ValueError("A review bundle suggestion does not match its run id")
    if any(row.run_id != run_id for row in bundle.drift_baseline):
        raise ValueError("A review bundle drift row does not match its run id")
    if bundle.drift_state is not None and bundle.drift_state.run_id != run_id:
        raise ValueError("The review bundle drift state does not match its run id")
    return bundle


def review_bundle_json(bundle: ReviewBundle) -> str:
    """Serialize a review bundle to pretty JSON (pure)."""
    return bundle.model_dump_json(indent=2)


__all__ = ["REVIEW_BUNDLE_FORMAT_VERSION", "ReviewBundle", "parse_review_bundle", "review_bundle_json"]
