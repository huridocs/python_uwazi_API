"""Disposable live worlds for the real scenario suite (``just real_test``).

One :class:`ScenarioWorld` owns every object a scenario creates: a uniquely
named template, its thesaurus, relationship catalog/type, entities (optionally
with PDFs and per-language rows), runs and tasks. ``with lab.world(...):``
seeds through the real Uwazi API and removes everything afterwards, so two
scenarios (or two pytest workers) can share one localhost instance without
colliding.

The lab is intentionally separate from ``e2e_support.AdminE2EWorkspace``: that
fixture is the fast deterministic script suite's fixed 3-property world, while
this lab generates full-property, language, file/segmentation, pagination and
deleted/empty worlds for adversarial scenario work.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from uwazi_admin_agent.configuration import INSTANCE_IDS_DIR, ROOT_PATH
from uwazi_admin_agent.domain.instance_paths import instance_paths
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.suggestion import Suggestion, SuggestionFilter
from uwazi_admin_agent.drivers.runtime import build_backup_store, build_file_cache
from uwazi_admin_agent.drivers.web.run_service import (
    apply_outcomes,
    build_suggestion_store,
    build_task_store,
    delete_run,
    get_table_update_time,
    preflight_selection,
    revert_entities_selection,
    revert_run,
    run_auto_scan,
    update_table_from_uwazi,
)
from uwazi_admin_agent.tests.real_support import register_real_run
from uwazi_api.client import UwaziClient
from uwazi_api.domain.entity import Entity
from uwazi_api.domain.exceptions import SegmentationNotFoundError
from uwazi_api.domain.property_schema import PropertySchema
from uwazi_api.domain.property_type import PropertyType
from uwazi_api.domain.segmentation import Segmentation
from uwazi_api.domain.template import Template
from uwazi_api.testing.e2e_guard import require_local_e2e_target

PlanKind = Literal["changes", "query"]


def _env_secret(name: str, default: str) -> str:
    value = os.getenv(name)
    return value if value else default


@dataclass(frozen=True)
class LabConfig:
    """The local disposable instance the real scenario suite is allowed to touch."""

    url: str
    user: str
    password: str

    @classmethod
    def from_env(cls) -> "LabConfig":
        url = os.getenv("REAL_TEST_URL") or "http://localhost:3000"
        # The guard is the first thing that sees the target: refuse anything but
        # loopback before a client (or even a password string) is used.
        require_local_e2e_target(url)
        return cls(
            url=url,
            user=_env_secret("REAL_TEST_USER", os.getenv("UWAZI_USER") or "admin"),
            password=_env_secret("REAL_TEST_PASSWORD", os.getenv("UWAZI_PASSWORD") or "admin"),
        )


@dataclass(frozen=True)
class FileUpload:
    """One file to attach to an entity after it exists."""

    filename: str
    data: bytes
    language: str | None = None
    kind: Literal["document", "attachment"] = "document"


@dataclass(frozen=True)
class TemplateInfo:
    """A generated template and its logical-key → stored-property-name map."""

    template_id: str
    template_name: str
    properties: dict[str, str]
    property_types: dict[str, str]
    schema: list[PropertySchema]
    unsupported_types: tuple[str, ...] = ()

    def name_of(self, key: str) -> str:
        """The stored Uwazi property name for a logical key (raises if absent)."""
        try:
            return self.properties[key]
        except KeyError as exc:
            raise KeyError(f"template {self.template_name!r} has no property key {key!r}") from exc


@dataclass(frozen=True)
class WorldSnapshot:
    """Every readable row of the world at one instant (editDate/relations ignored)."""

    rows: dict[tuple[str, str], dict[str, Any]]
    entity_ids: tuple[str, ...]

    def row(self, shared_id: str, language: str) -> dict[str, Any] | None:
        return self.rows.get((shared_id, language))


def comparable(raw: dict[str, Any] | None) -> dict[str, Any]:
    """A raw reduced to the fields a restore must reproduce (same rule as e2e_support)."""
    if raw is None:
        return {}
    return {key: value for key, value in raw.items() if key not in ("editDate", "relations")}


# The full type set, ordered so relationship/select dependencies exist first.
FULL_PROPERTY_SPECS: tuple[tuple[str, PropertyType], ...] = (
    ("text", PropertyType.TEXT),
    ("markdown", PropertyType.MARKDOWN),
    ("numeric", PropertyType.NUMERIC),
    ("date", PropertyType.DATE),
    ("daterange", PropertyType.DATE_RANGE),
    ("multidate", PropertyType.MULTI_DATE),
    ("multidaterange", PropertyType.MULTI_DATE_RANGE),
    ("select", PropertyType.SELECT),
    ("multiselect", PropertyType.MULTI_SELECT),
    ("link", PropertyType.LINK),
    ("geolocation", PropertyType.GEO_LOCATION),
    ("relationship", PropertyType.RELATIONSHIP),
    ("generatedid", PropertyType.GENERATED_ID),
    ("image", PropertyType.IMAGE),
    ("media", PropertyType.MEDIA),
    ("preview", PropertyType.PREVIEW),
    ("nested", PropertyType.NESTED),
)


class ScenarioWorld:
    """One isolated live world. Use via :meth:`ScenarioLab.world`."""

    def __init__(self, lab: "ScenarioLab", scenario: str) -> None:
        self.lab = lab
        self.scenario = scenario
        self._cleanup_done = False
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self.namespace = f"rt_{scenario}_{stamp}_{uuid.uuid4().hex[:8]}"
        self.template_name = self.namespace

        self.client = UwaziClient(user=lab.config.user, password=lab.config.password, url=lab.config.url)
        self.languages = [language.key for language in self.client.settings.get_languages()]
        if not self.languages:
            raise AssertionError("the live instance reports no configured languages")
        self.default_language = next(
            (language.key for language in self.client.settings.get_languages() if language.default),
            self.languages[0],
        )
        self.secondary_language = next((lang for lang in self.languages if lang != self.default_language), None)

        self.template_id: str | None = None
        self.thesaurus_id: str | None = None
        self.relation_type_id: str | None = None
        self.catalog_template_id: str | None = None
        self.catalog_entity_ids: list[str] = []
        self.entity_ids: list[str] = []
        self._known_entity_ids: list[str] = []
        self.run_ids: list[str] = []
        self.task_ids: list[str] = []
        self._seq = 0
        active_path = instance_paths(self.url, INSTANCE_IDS_DIR).runs_file
        self._active_run_before: str | None = active_path.read_text(encoding="utf-8") if active_path.is_file() else None

    # --- lifecycle / ids -----------------------------------------------------

    @property
    def url(self) -> str:
        return self.lab.config.url

    @property
    def user(self) -> str:
        return self.lab.config.user

    @property
    def password(self) -> str:
        return self.lab.config.password

    def _paths(self) -> Any:
        return instance_paths(self.url, INSTANCE_IDS_DIR)

    def next_run_id(self, label: str = "") -> str:
        self._seq += 1
        suffix = f"_{label}" if label else ""
        return f"{self.namespace}_run{self._seq}{suffix}"

    def next_task_id(self, label: str = "") -> str:
        self._seq += 1
        suffix = f"_{label}" if label else ""
        return f"{self.namespace}_task{self._seq}{suffix}"

    def next_title(self, label: str = "") -> str:
        self._seq += 1
        suffix = f"_{label}" if label else ""
        return f"{self.namespace}_e{self._seq}{suffix}"

    def value(self, label: str) -> str:
        return f"{self.namespace}_{label}"

    # --- schema / catalogs ---------------------------------------------------

    def ensure_thesaurus(self) -> str:
        if self.thesaurus_id is None:
            created = self.client.thesauris.create(
                name=f"{self.namespace}_thesaurus",
                values=[{"label": "Alpha"}, {"label": "Beta"}, {"label": "Gamma"}],
                language=self.default_language,
            )
            self.thesaurus_id = created["_id"]
        return self.thesaurus_id

    def ensure_relation_type(self) -> str:
        if self.relation_type_id is None:
            created = self.client.relationships.create_relation_type(
                name=f"{self.namespace}_relation",
                language=self.default_language,
            )
            self.relation_type_id = str(created.get("_id") or created.get("id"))
        return self.relation_type_id

    def create_template(
        self,
        *,
        specs: Sequence[tuple[str, PropertyType]],
        template_name: str | None = None,
        with_thesaurus: bool = False,
        with_relation_type: bool = False,
    ) -> TemplateInfo:
        """Create one uniquely-named template and read back the stored property names."""
        name = template_name or self.template_name
        thesaurus_id = self.ensure_thesaurus() if with_thesaurus else None
        relation_type_id = self.ensure_relation_type() if with_relation_type else None
        current_specs = list(specs)
        unsupported: list[str] = []
        proposed: list[tuple[str, str, PropertyType]] = []
        created: dict[str, Any] = {}
        while True:
            fields: list[PropertySchema] = []
            proposed = []
            for key, prop_type in current_specs:
                stored_name = f"{self.namespace}_{key}"
                extra: dict[str, Any] = {}
                if prop_type in (PropertyType.SELECT, PropertyType.MULTI_SELECT):
                    if thesaurus_id is None:
                        thesaurus_id = self.ensure_thesaurus()
                    extra["content"] = thesaurus_id
                elif prop_type == PropertyType.RELATIONSHIP:
                    if relation_type_id is None:
                        relation_type_id = self.ensure_relation_type()
                    extra["relationType"] = relation_type_id
                fields.append(
                    PropertySchema(
                        name=stored_name,
                        label=f"{self.namespace} {key}",
                        type=prop_type,
                        **extra,
                    )
                )
                proposed.append((key, stored_name, prop_type))
            created = self.client.templates.set(self.default_language, Template(name=name, properties=fields))
            if "_id" in created:
                break
            message = str(created.get("prettyMessage") or created.get("error") or created)
            unavailable = next(
                (
                    key
                    for key, prop_type in current_specs
                    if "not available for your organization" in message.lower()
                    and f"the {prop_type.value.lower()} property type" in message.lower()
                ),
                None,
            )
            if unavailable is None:
                raise AssertionError(f"template {name!r} was rejected by Uwazi: {message}")
            unsupported.append(str(next(pt.value for k, pt in current_specs if k == unavailable)))
            current_specs = [(key, prop_type) for key, prop_type in current_specs if key != unavailable]
        template_id = str(created["_id"])
        self.template_id = template_id
        self.client.templates.clear_cache()
        stored = self.client.templates.get_by_id(template_id)
        if stored is None:
            raise AssertionError(f"template {name!r} was created but could not be read back")

        stored_by_name = {prop.name: prop for prop in stored.properties}
        properties: dict[str, str] = {}
        property_types: dict[str, str] = {}
        schema: list[PropertySchema] = []
        missing: list[str] = []
        for key, stored_name, prop_type in proposed:
            prop = stored_by_name.get(stored_name)
            if prop is None:
                # Uwazi may sanitize a name; resolve by our label prefix as a fallback.
                prop = next(
                    (p for p in stored.properties if p.label.startswith(f"{self.namespace} {key}")),
                    None,
                )
            if prop is None:
                missing.append(stored_name)
                continue
            properties[key] = prop.name
            property_types[prop.name] = str(prop.type.value if hasattr(prop.type, "value") else prop.type)
            schema.append(prop)
        if missing:
            raise AssertionError(
                f"template {name!r} lost generated properties {missing}; stored={[p.name for p in stored.properties]}"
            )
        logger.info("scenario lab seeded template={} props={}", name, len(properties))
        return TemplateInfo(
            template_id=template_id,
            template_name=name,
            properties=properties,
            property_types=property_types,
            schema=schema,
            unsupported_types=tuple(unsupported),
        )

    def create_full_template(self) -> TemplateInfo:
        """Template covering every Uwazi property type (value-bearing and template-only)."""
        return self.create_template(
            specs=FULL_PROPERTY_SPECS,
            with_thesaurus=True,
            with_relation_type=True,
        )

    def create_text_template(self, keys: Sequence[str] = ("notes", "summary")) -> TemplateInfo:
        return self.create_template(specs=[(key, PropertyType.TEXT) for key in keys])

    def create_catalog(self, *, titles: Sequence[str] = ("Alpha", "Beta"), key: str = "catalog") -> TemplateInfo:
        """A relationship catalog template with a couple of target entities."""
        name = f"{self.namespace}_{key}"
        info = self.create_template(specs=[("label", PropertyType.TEXT)], template_name=name)
        self.catalog_template_id = info.template_id
        for title in titles:
            shared_id = self.add_entity(
                title=f"{self.namespace}_{title}",
                metadata={info.name_of("label"): title},
                template_id=info.template_id,
                track_entity=False,
            )
            self.catalog_entity_ids.append(shared_id)
            self._known_entity_ids.append(shared_id)
        return info

    # --- seeding entities ----------------------------------------------------

    def add_entity(
        self,
        *,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        template_id: str | None = None,
        language: str | None = None,
        secondary_title: str | None = None,
        secondary_metadata: dict[str, Any] | None = None,
        files: Sequence[FileUpload] = (),
        track_entity: bool = True,
        wait_search: bool = True,
    ) -> str:
        """Create one entity (optionally with a secondary-language row and files)."""
        chosen_template = template_id or self.template_id
        if chosen_template is None:
            raise AssertionError("create a template before adding entities")
        chosen_language = language or self.default_language
        entity_title = title or self.next_title()
        shared_id = self.client.entities.upload(
            Entity(title=entity_title, template=chosen_template, metadata=metadata or {}),
            chosen_language,
        )
        self._known_entity_ids.append(shared_id)
        if track_entity:
            self.entity_ids.append(shared_id)
        if wait_search:
            stored_template = self.client.templates.get_by_id(chosen_template)
            search_name = stored_template.name if stored_template is not None else self.template_name
            self.wait_for_searchable([shared_id], template_name=search_name)

        if secondary_metadata is not None:
            if self.secondary_language is None:
                raise AssertionError("world has no secondary language to seed")
            self._write_language_row(
                shared_id,
                secondary_title or entity_title,
                chosen_template,
                secondary_metadata,
                self.secondary_language,
            )
        for file_upload in files:
            file_language = file_upload.language or chosen_language
            if file_upload.kind == "document":
                ok = self.client.files.upload_document_from_bytes(
                    file_upload.data, shared_id, file_language, file_upload.filename
                )
            else:
                ok = self.client.files.upload_file_from_bytes(
                    file_upload.data, shared_id, file_language, file_upload.filename, "application/pdf"
                )
            if not ok:
                raise AssertionError(f"file upload failed for {shared_id}: {file_upload.filename!r}")
        return shared_id

    def _write_language_row(
        self,
        shared_id: str,
        title: str,
        template_id: str,
        metadata: dict[str, Any],
        language: str,
    ) -> None:
        """Write one translated entity row through the same API the app uses."""
        self.client.entities.update_partially(
            Entity(sharedId=shared_id, title=title, template=template_id, metadata=metadata),
            language,
        )
        self.wait_for_searchable([shared_id])

    def add_entities(
        self,
        count: int,
        *,
        template_id: str | None = None,
        label: str = "",
        metadata_factory: Any | None = None,
        title_factory: Any | None = None,
    ) -> list[str]:
        """Create ``count`` entities in this template (sequential, deterministic)."""
        created: list[str] = []
        for index in range(count):
            title = title_factory(index) if title_factory is not None else f"{self.namespace}_{label}_{index:04d}"
            metadata = metadata_factory(index) if metadata_factory is not None else {}
            created.append(self.add_entity(title=title, metadata=metadata, template_id=template_id))
        return created

    def full_metadata(
        self,
        info: TemplateInfo,
        *,
        variant: int = 0,
        relationship_target: str | None = None,
        relationship_label: str | None = None,
    ) -> dict[str, Any]:
        """Value-bearing metadata covering every non-template-only property type."""
        base = int(datetime(2025, 1, 15, tzinfo=timezone.utc).timestamp())
        values: dict[str, Any] = {
            "text": f"text-{variant}",
            "markdown": f"**markdown-{variant}**",
            "numeric": 10 + variant,
            "date": base,
            "daterange": {"from": base - 86400, "to": base + 86400},
            "multidate": [base, base + 86400],
            "multidaterange": [{"from": base - 86400, "to": base}],
            "select": "Alpha",
            "multiselect": ["Alpha", "Beta"],
            "link": {"label": f"Source {variant}", "url": f"https://example.org/{variant}"},
            "geolocation": {"lat": 1.25 + variant, "lon": 2.5 + variant, "label": f"Place {variant}"},
            "generatedid": f"GEN-{variant}",
            "image": f"https://example.org/image-{variant}.png",
            "media": f"https://example.org/media-{variant}.mp4",
        }
        metadata: dict[str, Any] = {}
        for key, prop_name in info.properties.items():
            if key in values:
                metadata[prop_name] = values[key]
        if relationship_target and "relationship" in info.properties:
            metadata[info.properties["relationship"]] = [
                {"value": relationship_target, "label": relationship_label or relationship_target}
            ]
        return metadata

    def pdf_upload(
        self,
        *,
        filename: str | None = None,
        language: str | None = None,
        path: Path | None = None,
    ) -> FileUpload:
        """A reusable document upload from the repository's test PDF fixture."""
        source = path or (ROOT_PATH / "test_document.pdf")
        return FileUpload(
            filename=filename or f"{self.namespace}.pdf",
            data=source.read_bytes(),
            language=language or self.default_language,
            kind="document",
        )

    # --- live reads / snapshots ---------------------------------------------

    def raw(self, shared_id: str, language: str | None = None) -> dict[str, Any] | None:
        response = self.client.http.request_adapter.get(
            url=f"{self.url}/api/entities",
            headers=self.client.http.headers,
            cookies={"locale": language or self.default_language},
            params={"sharedId": shared_id, "omitRelationships": "true"},
        )
        if response.status_code != 200:
            return None
        rows = response.json().get("rows", [])
        return rows[0] if rows else None

    def snapshot(self, entity_ids: Sequence[str] | None = None) -> WorldSnapshot:
        ids = list(self.entity_ids if entity_ids is None else entity_ids)
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        for shared_id in ids:
            for language in self.languages:
                raw = self.raw(shared_id, language)
                if raw is not None:
                    rows[(shared_id, language)] = comparable(raw)
        return WorldSnapshot(rows=rows, entity_ids=tuple(ids))

    def assert_matches(self, snapshot: WorldSnapshot) -> None:
        problems: list[str] = []
        for (shared_id, language), expected in snapshot.rows.items():
            actual = comparable(self.raw(shared_id, language))
            if actual != expected:
                problems.append(f"{shared_id}/{language}: expected={expected!r} actual={actual!r}")
        assert not problems, "world rows did not match the snapshot:\n" + "\n".join(problems)

    def wait_for_searchable(
        self,
        shared_ids: Sequence[str],
        *,
        template_name: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        wanted = {sid for sid in shared_ids if sid}
        if not wanted:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                found = {
                    row.shared_id
                    for row in self.client.search.get(
                        batch_size=1000,
                        template_name=template_name or self.template_name,
                        language=self.default_language,
                    )
                    if row.shared_id
                }
            except Exception:  # noqa: BLE001 — search may lag while the index refreshes
                found = set()
            if wanted <= found:
                return
            time.sleep(0.25)
        raise AssertionError(f"entities never became searchable: missing={sorted(wanted - found)}")

    def wait_until_not_searchable(self, shared_ids: Sequence[str], timeout: float = 20.0) -> None:
        wanted = {sid for sid in shared_ids if sid}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = {
                row.shared_id
                for row in self.client.search.get(
                    batch_size=1000, template_name=self.template_name, language=self.default_language
                )
                if row.shared_id
            }
            if not (wanted & found):
                return
            time.sleep(0.25)
        raise AssertionError(f"deleted entities still appear in search: {sorted(wanted & found)}")

    def wait_for_segmentations(
        self,
        shared_ids: Sequence[str],
        *,
        language: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Segmentation]:
        """Poll until every entity's primary document segmentation is ready.

        Uwazi's segmentation service is asynchronous: an upload returns before
        segmentation exists, and 404 is the normal "not ready yet" answer. This
        loop waits with a bounded timeout and reports the last status per entity.
        """
        wanted = {sid for sid in shared_ids if sid}
        if not wanted:
            return {}
        chosen_language = language or self.default_language
        limit = timeout if timeout is not None else float(os.getenv("REAL_TEST_SEGMENTATION_TIMEOUT_SECONDS", "600"))
        deadline = time.monotonic() + limit
        ready: dict[str, Segmentation] = {}
        last: dict[str, str] = {}
        while time.monotonic() < deadline and len(ready) < len(wanted):
            for shared_id in sorted(wanted - set(ready)):
                try:
                    seg = self.client.files.get_segmentation(shared_id, chosen_language)
                except SegmentationNotFoundError:
                    last[shared_id] = "404 (not ready / no document)"
                    continue
                except Exception as exc:  # noqa: BLE001 — keep polling on transient failures
                    last[shared_id] = f"{type(exc).__name__}: {exc}"
                    continue
                status = str(getattr(seg, "status", "") or "").lower()
                if status == "ready" or getattr(seg, "paragraphs", None):
                    ready[shared_id] = seg
                else:
                    last[shared_id] = f"status={status or 'unknown'}"
            if len(ready) < len(wanted):
                time.sleep(2.0)
        if len(ready) < len(wanted):
            missing = sorted(wanted - set(ready))
            detail = ", ".join(f"{sid}: {last.get(sid, 'no response')}" for sid in missing)
            raise AssertionError(
                f"segmentation not ready for {missing} after {limit:.0f}s ({detail}). "
                "Is the asynchronous segmentation service running?"
            )
        return ready

    def wait_for_document_bytes(
        self,
        shared_id: str,
        *,
        language: str | None = None,
        timeout: float = 60.0,
    ) -> bytes:
        """Wait until Uwazi's asynchronous file processing exposes the document row, then return bytes."""
        chosen_language = language or self.default_language
        deadline = time.monotonic() + timeout
        last = "not ready"
        while time.monotonic() < deadline:
            try:
                data = self.client.files.get_document(shared_id, chosen_language)
            except Exception as exc:  # noqa: BLE001 — indexing/file processing can lag the upload
                last = f"{type(exc).__name__}: {exc}"
            else:
                if data is not None:
                    return data
                last = "document row not readable yet (still processing / not indexed)"
            time.sleep(0.5)
        raise AssertionError(
            f"document for {shared_id}/{chosen_language} did not become readable within {timeout:.0f}s: {last}"
        )

    def segmentation_ready(self, shared_id: str, language: str | None = None) -> bool:
        try:
            seg = self.client.files.get_segmentation(shared_id, language or self.default_language)
        except SegmentationNotFoundError:
            return False
        return str(seg.status).lower() == "ready" or bool(seg.paragraphs)

    def invalidate_entity_cache(self, shared_ids: Sequence[str]) -> None:
        cache = build_file_cache(self.url)
        if cache is not None:
            cache.invalidate_entities(list(shared_ids))

    def external_update(
        self,
        shared_id: str,
        property_name: str,
        value: Any,
        *,
        language: str | None = None,
        template_id: str | None = None,
    ) -> None:
        """Change one property directly in Uwazi (a human editor), invalidating local caches."""
        chosen_language = language or self.default_language
        self.client.entities.update_partially(
            Entity(
                sharedId=shared_id,
                template=template_id or self.template_id,
                metadata={property_name: value},
            ),
            chosen_language,
        )
        self.invalidate_entity_cache([shared_id])

    def delete_entity(self, shared_id: str, *, wait_gone: bool = True) -> None:
        self.client.entities.delete(shared_id)
        self.invalidate_entity_cache([shared_id])
        if shared_id in self.entity_ids:
            self.entity_ids.remove(shared_id)
        if wait_gone:
            self.wait_until_not_searchable([shared_id])

    # --- runs ----------------------------------------------------------------

    def register_run(self, run_id: str) -> None:
        if run_id not in self.run_ids:
            self.run_ids.append(run_id)
        register_real_run(run_id)

    def register_task(self, task_id: str) -> None:
        if task_id not in self.task_ids:
            self.task_ids.append(task_id)

    def seed_run(
        self,
        run_id: str,
        script: str,
        *,
        prompt: str = "deterministic real-suite scenario script",
        plan_kind: PlanKind | None = "changes",
        task_scope: dict[str, Any] | None = None,
        budget: LlmBudget | None = None,
    ) -> Any:
        """Persist a deterministic script/manifest and run the real planning pass."""
        self.register_run(run_id)
        run_path = self._paths().runs_path / run_id
        run_path.mkdir(parents=True, exist_ok=False)
        (run_path / "script.py").write_text(script, encoding="utf-8")
        manifest = MigrationManifest(
            run_id=run_id,
            created_at=datetime.now(timezone.utc),
            prompt=prompt,
            script=script,
            status=RunStatus.PLANNED,
            snapshot_dir=str(run_path),
            plan_kind=plan_kind,
            task_scope=task_scope,
        )
        build_backup_store(self.url).save_manifest(run_id, manifest)
        return asyncio.run(run_auto_scan(self.url, run_id, self.user, self.password, budget))

    def late_seed_run(
        self,
        run_id: str,
        script: str,
        *,
        prompt: str = "deterministic real-suite scenario script",
        plan_kind: PlanKind | None = "changes",
        task_scope: dict[str, Any] | None = None,
        budget: LlmBudget | None = None,
        before_scan: Any | None = None,
    ) -> Any:
        """Seed a manifest/script, optionally let the caller freeze validation, then scan."""
        self.register_run(run_id)
        run_path = self._paths().runs_path / run_id
        run_path.mkdir(parents=True, exist_ok=False)
        (run_path / "script.py").write_text(script, encoding="utf-8")
        manifest = MigrationManifest(
            run_id=run_id,
            created_at=datetime.now(timezone.utc),
            prompt=prompt,
            script=script,
            status=RunStatus.PLANNED,
            snapshot_dir=str(run_path),
            plan_kind=plan_kind,
            task_scope=task_scope,
        )
        build_backup_store(self.url).save_manifest(run_id, manifest)
        if before_scan is not None:
            before_scan()
        return asyncio.run(run_auto_scan(self.url, run_id, self.user, self.password, budget))

    def new_run(
        self,
        script: str,
        *,
        label: str = "",
        prompt: str = "deterministic real-suite scenario script",
        plan_kind: PlanKind | None = "changes",
        task_scope: dict[str, Any] | None = None,
        budget: LlmBudget | None = None,
    ) -> str:
        run_id = self.next_run_id(label)
        self.seed_run(
            run_id,
            script,
            prompt=prompt,
            plan_kind=plan_kind,
            task_scope=task_scope,
            budget=budget,
        )
        return run_id

    def manifest(self, run_id: str) -> MigrationManifest:
        return build_backup_store(self.url).load_manifest(run_id)

    def suggestions(self, run_id: str, *, limit: int = 10000) -> list[Suggestion]:
        rows, _total = build_suggestion_store(self.url).query(run_id, SuggestionFilter(limit=limit))
        return rows

    def selection(self, run_id: str, rows: list[Suggestion] | None = None) -> list[tuple[str, str | None]]:
        chosen = self.suggestions(run_id) if rows is None else rows
        return list(dict.fromkeys((row.shared_id, row.language) for row in chosen if row.shared_id))

    def apply(self, run_id: str, rows: list[Suggestion] | None = None, row_ids: list[int] | None = None) -> list[str]:
        selection = self.selection(run_id, rows)
        assert selection, f"run {run_id} has no runnable rows"
        return asyncio.run(apply_outcomes(self.url, run_id, self.user, self.password, selection, row_ids))

    def apply_selection(self, run_id: str, selection: list[tuple[str, str | None]]) -> list[str]:
        return asyncio.run(apply_outcomes(self.url, run_id, self.user, self.password, selection))

    def revert(self, run_id: str) -> None:
        asyncio.run(revert_run(self.url, run_id, self.user, self.password))

    def revert_selection(self, run_id: str, selection: list[tuple[str, str | None]]) -> Any:
        return asyncio.run(revert_entities_selection(self.url, run_id, selection, self.user, self.password))

    def update_table(self, run_id: str) -> Any:
        return asyncio.run(update_table_from_uwazi(self.url, run_id, self.user, self.password))

    def preflight(self, run_id: str, rows: list[Suggestion] | None = None) -> Any:
        chosen = self.suggestions(run_id) if rows is None else rows
        ids = [row.id for row in chosen if row.id is not None]
        return preflight_selection(self.url, run_id, ids, self.user, self.password)

    def table_update_time(self, run_id: str) -> datetime | None:
        return get_table_update_time(self.url, run_id)

    # --- cleanup -------------------------------------------------------------

    def cleanup(self) -> None:
        if self._cleanup_done:
            return
        self._cleanup_done = True
        problems: list[str] = []

        known = set(self._known_entity_ids) | set(self.entity_ids) | set(self.catalog_entity_ids)
        for run_id in dict.fromkeys(self.run_ids):
            with contextlib.suppress(Exception):
                self._seeded_manifest_ids(run_id, known)

        for task_id in dict.fromkeys(self.task_ids):
            try:
                build_task_store(self.url).delete_task(task_id)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"task {task_id}: {exc!r}")

        for run_id in dict.fromkeys(self.run_ids):
            try:
                delete_run(self.url, run_id)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"run {run_id}: {exc!r}")
            if (self._paths().runs_path / run_id).exists():
                problems.append(f"run folder still exists: {run_id}")
            with contextlib.suppress(Exception):
                prompt_file = self._paths().prompts_path / f"{run_id}.yaml"
                if prompt_file.exists():
                    prompt_file.unlink()

        for shared_id in sorted(known):
            try:
                self.client.entities.delete(shared_id)
            except Exception as exc:  # noqa: BLE001 — a 404 is already gone
                message = str(exc).lower()
                if "404" not in message and "not found" not in message:
                    problems.append(f"entity {shared_id}: {exc!r}")
        if known:
            self.invalidate_entity_cache(sorted(known))

        template_ids = [tid for tid in (self.template_id, self.catalog_template_id) if tid]
        for template_id in template_ids:
            self._delete_template(template_id, problems)

        if self.thesaurus_id is not None:
            try:
                self.client.thesauris.delete_unassigned(self.thesaurus_id, self.default_language)
            except Exception as exc:  # noqa: BLE001
                message = str(exc).lower()
                if "404" not in message and "not found" not in message:
                    problems.append(f"thesaurus {self.thesaurus_id}: {exc!r}")
            with contextlib.suppress(Exception):
                self.client.thesauris.clear_cache(self.default_language)
                if any(t.id == self.thesaurus_id for t in self.client.thesauris.get(self.default_language)):
                    problems.append(f"thesaurus {self.thesaurus_id} still exists")

        if self.relation_type_id is not None:
            for attempt in range(4):
                try:
                    self.client.relationships.delete_relation_type(self.relation_type_id, self.default_language)
                    break
                except Exception as exc:  # noqa: BLE001
                    message = str(exc).lower()
                    if "404" in message or "not found" in message:
                        break
                    if attempt == 3:
                        problems.append(f"relation type {self.relation_type_id}: {exc!r}")
                    else:
                        time.sleep(0.5)

        active_path = self._paths().runs_file
        try:
            if self._active_run_before is None:
                if active_path.exists():
                    active_path.unlink()
            else:
                active_path.parent.mkdir(parents=True, exist_ok=True)
                active_path.write_text(self._active_run_before, encoding="utf-8")
        except OSError as exc:
            problems.append(f"active_run.yaml restore: {exc!r}")

        if problems:
            raise AssertionError(f"scenario {self.scenario!r} cleanup left residue:\n" + "\n".join(problems))

    def _seeded_manifest_ids(self, run_id: str, known: set[str]) -> None:
        manifest = build_backup_store(self.url).load_manifest(run_id)
        for entry in [*manifest.created, *manifest.deleted]:
            if entry.shared_id:
                known.add(entry.shared_id)
            if entry.restored_shared_id:
                known.add(entry.restored_shared_id)

    def _delete_template(self, template_id: str, problems: list[str]) -> None:
        for _attempt in range(3):
            try:
                self.client.templates.delete_empty_template(template_id)
                return
            except Exception as exc:  # noqa: BLE001
                message = str(exc).lower()
                if "404" in message or "not found" in message:
                    return
                time.sleep(0.5)
        problems.append(f"template {template_id} could not be deleted")


class ScenarioLab:
    """Factory for isolated :class:`ScenarioWorld` contexts."""

    def __init__(self, config: LabConfig | None = None) -> None:
        self.config = config or LabConfig.from_env()
        require_local_e2e_target(self.config.url)

    @contextlib.contextmanager
    def world(self, scenario: str) -> Iterator[ScenarioWorld]:
        world = ScenarioWorld(self, scenario)
        try:
            yield world
        except BaseException:
            try:
                world.cleanup()
            except Exception:  # noqa: BLE001 — keep the scenario's own failure visible
                logger.exception("scenario {!r} cleanup failed after an exception", scenario)
            raise
        else:
            world.cleanup()


__all__ = [
    "FULL_PROPERTY_SPECS",
    "FileUpload",
    "LabConfig",
    "ScenarioLab",
    "ScenarioWorld",
    "TemplateInfo",
    "WorldSnapshot",
    "comparable",
]
