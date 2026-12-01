"""Offline simulator for a bulk extraction pass — the memory probe.

The real problem is the SHAPE of a 7 000-entity pass: how much a script holds,
where, and at which phase the RSS climbs. Reproducing that through the web UI +
LLM takes an hour per attempt. This driver runs the REAL pass
(``GeneratePredictionsUseCase``: the real namespace binding, gate, recorder,
hydration, SQLite merge) against DETERMINISTIC in-memory ports, and samples RSS
while it runs — so a shape can be measured in minutes, offline.

Two shapes are simulated:

- ``streaming`` — the ``for_each_entity`` script (one entity in flight);
- ``legacy``    — discover the whole set, then read/retain per entity (the shape
  that reached 14–18 GB), with the memory gate bypassed so the growth is visible.

Usage (from the repo root):

    .venv/bin/python -m uwazi_admin_agent.drivers.simulate_scan --mode gate
    .venv/bin/python -m uwazi_admin_agent.drivers.simulate_scan --mode streaming --entities 7000
    .venv/bin/python -m uwazi_admin_agent.drivers.simulate_scan --mode legacy --entities 2000 --guard-mb 0

The fake ports are sized to the production measurements: one page's text is
~38 k chars and one primary PDF is ~300 KB, so the numbers are comparable to
plan-px rather than arbitrary.

This is a dev/diagnostic driver: no Uwazi, no LLM, no network.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, cast

from loguru import logger

from uwazi_admin_agent.adapters.sqlite_suggestion_store.store import SqliteSuggestionStore
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.suggestion import SuggestionFilter
from uwazi_admin_agent.use_cases import pass_memory
from uwazi_admin_agent.use_cases.generate_predictions_use_case import GeneratePredictionsUseCase
from uwazi_admin_agent.use_cases.script_exec_namespace import namespace as namespace_module
from uwazi_admin_agent.use_cases.script_safety import materialisation_problem
from uwazi_agent.domain.agent_entity import AgentEntity
from uwazi_agent.domain.agent_entity_search_result import AgentEntitySearchResult
from uwazi_agent.domain.agent_entity_summary import AgentEntitySummary
from uwazi_api.domain.segmentation import Paragraph, Segmentation


# --------------------------------------------------------------------------- #
# Fake ports (deterministic, sized like production)
# --------------------------------------------------------------------------- #
class SimulatedEntityApi:
    """Paged discovery over a synthetic template; generates rows on demand."""

    def __init__(self, count: int, files_per_entity: int) -> None:
        self.count = count
        self.files_per_entity = files_per_entity
        self.searches = 0

    def _rows(self, start: int, limit: int, language: str, template_name: str) -> list[AgentEntity]:
        stop = min(start + limit, self.count)
        return [
            AgentEntity(
                shared_id=f"sim{index:06d}",
                title=f"Simulated document {index}",
                template_name=template_name,
                language=language,
                metadata={"document_type": [{"value": "decision"}], "year": []},
            )
            for index in range(start, stop)
        ]

    async def search_entities_by_filter(
        self,
        template_name: str,
        filters: list[Any],
        language: str,
        limit: int,
        published: bool | None = None,
        start_from: int = 0,
    ) -> AgentEntitySearchResult:
        return self._result(self._rows(start_from, limit, language, template_name))

    async def get_entities_by_template(
        self, template_name: str, language: str, limit: int, start_from: int = 0
    ) -> AgentEntitySearchResult:
        return self._result(self._rows(start_from, limit, language, template_name))

    async def get_entities_by_shared_ids(self, shared_ids: list[str], language: str, limit: int) -> list[AgentEntity]:
        wanted = set(shared_ids[:limit])
        return [
            AgentEntity(shared_id=sid, title=f"Simulated {sid}", template_name="Document", language=language)
            for sid in wanted
        ]

    @staticmethod
    def _result(rows: list[AgentEntity]) -> AgentEntitySearchResult:
        result = AgentEntitySearchResult(
            summary=AgentEntitySummary(count=len(rows), shared_ids=[row.shared_id for row in rows[:3]]),
            examples=[],
        )
        result._all_entities = rows
        return result


class SimulatedEntityRepository:
    """Raws for hydration: one small dict per entity, like the real search."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_raw_by_shared_id(self, shared_id: str, language: str) -> dict[str, Any]:
        self.calls += 1
        return {
            "shared_id": shared_id,
            "title": f"Simulated {shared_id}",
            "template": "Document",
            "language": language,
            "metadata": {"document_type": [{"value": "decision"}], "year": []},
            "documents": [
                {
                    "_id": f"file-{shared_id}-{i}",
                    "filename": f"{shared_id}-{i}.pdf",
                    "originalname": f"{shared_id}-{i}.pdf",
                    "size": 300_000,
                    "language": "en",
                }
                for i in range(3)
            ],
            "attachments": [],
        }


class SimulatedSegmentationRepository:
    """Builds a FRESH Segmentation per call (real parsing cost, real duplication)."""

    def __init__(self, page_chars: int, paragraphs: int) -> None:
        self.page_chars = page_chars
        self.paragraphs = max(1, paragraphs)
        self.calls = 0

    async def get_by_shared_id(self, shared_id: str, language: str) -> Segmentation:
        self.calls += 1
        per = max(1, self.page_chars // self.paragraphs)
        body = "22 December 2025 resolution of the council " * (per // 43 + 1)
        return Segmentation(
            id=f"seg-{shared_id}",
            fileId=f"file-{shared_id}-0",
            documentId=f"doc-{shared_id}",
            filename=f"{shared_id}-0.pdf",
            status="ready",
            paragraphs=[
                Paragraph(
                    left=0.0,
                    top=float(index * 20),
                    width=500.0,
                    height=18.0,
                    pageNumber=1 if index < self.paragraphs // 2 else 2,
                    text=body[:per],
                    type="Text",
                )
                for index in range(self.paragraphs)
            ],
        )


class SimulatedFileRepository:
    """Allocates a fresh blob per call (sharing one object would hide the leak)."""

    def __init__(self, pdf_kb: int) -> None:
        self.pdf_kb = pdf_kb
        self.calls = 0

    async def get_file_bytes(self, filename: str) -> bytes:
        self.calls += 1
        return b"%PDF-1.4 simulated\n" + b"x" * (self.pdf_kb * 1024)


# --------------------------------------------------------------------------- #
# RSS sampling + timeline
# --------------------------------------------------------------------------- #
class RssSampler(threading.Thread):
    """Sample RSS in the background, print it live, and keep a timeline."""

    def __init__(self, interval: float = 0.5, print_seconds: float = 2.0) -> None:
        super().__init__(name="sim-rss", daemon=True)
        self.interval = max(0.05, interval)
        self.print_seconds = print_seconds
        self._stop_event = threading.Event()
        self.start_mb = pass_memory.current_rss_mb()
        self.peak_mb = self.start_mb
        self.timeline: list[tuple[float, float]] = []
        self._t0 = time.monotonic()
        self._last_print = 0.0

    def run(self) -> None:
        while not self._stop_event.wait(self.interval):
            self.sample()
            elapsed = time.monotonic() - self._t0
            if self.print_seconds > 0 and elapsed - self._last_print >= self.print_seconds:
                self._last_print = elapsed
                print(self._live_line(elapsed), flush=True)

    def _live_line(self, elapsed: float | None = None) -> str:
        seconds = time.monotonic() - self._t0 if elapsed is None else elapsed
        rss = self.timeline[-1][1] if self.timeline else self.start_mb
        return (
            f"[{seconds:6.1f}s] rss={rss:7.0f} MB ({rss - self.start_mb:+.0f})  peak={self.peak_mb:.0f} MB"
        )

    def sample(self) -> float:
        rss = pass_memory.current_rss_mb()
        self.timeline.append((time.monotonic() - self._t0, rss))
        self.peak_mb = max(self.peak_mb, rss)
        return rss

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2)
        self.sample()

    def phase(self, text: str) -> None:
        """Print one phase marker WITH the RSS at that moment (live)."""
        self.sample()
        print(f"{self._live_line()}  | {text}", flush=True)

    def report(self, *, step_mb: float = 500.0) -> None:
        print(f"\nRSS timeline (start {self.start_mb:.0f} MB, peak {self.peak_mb:.0f} MB):")
        shown = 0.0
        for seconds, rss in self.timeline:
            if rss - shown >= step_mb or rss == self.peak_mb:
                print(f"  {seconds:6.1f}s  {rss:7.0f} MB")
                shown = rss


# --------------------------------------------------------------------------- #
# Scripts
# --------------------------------------------------------------------------- #
def streaming_script(batch_size: int) -> str:
    return f'''
def handle(entity, read):
    text = read.page(1)
    if not text:
        return {{"skip": "no_page_1"}}
    return {{"metadata": {{"year": 2025}}, "context": text[:200]}}

summary = for_each_entity(handle, template_name="Document", filters=[], batch_size={batch_size})
result = summary
'''


def legacy_script(entities: int, files_per_entity: int) -> str:
    """The pre-fix shape: materialise the set, then read and RETAIN per entity."""
    return f'''
entities = query_entities_full(mode="by_template", template_name="Document", limit={entities})
kept = []
for d in entities:
    seg = get_segmentation(d["shared_id"])
    files = get_entity_files(d["shared_id"])
    blobs = [get_file_bytes(f["filename"]) for f in files[:{files_per_entity}]]
    kept.append((seg, blobs))
    update_entities([{{"shared_id": d["shared_id"], "template_name": "Document",
                      "metadata": {{"year": 2025}}, "context": (seg or {{}}).get("text", "")[:200]}}])
result = len(entities)
'''


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def _build_use_case(args: argparse.Namespace, store_path: Path) -> tuple[GeneratePredictionsUseCase, dict[str, Any]]:
    ports: dict[str, Any] = {
        "entity_api": SimulatedEntityApi(args.entities, args.files_per_entity),
        "entity_repository": SimulatedEntityRepository(),
        "file_repository": SimulatedFileRepository(args.pdf_kb),
        "segmentation_repository": SimulatedSegmentationRepository(args.page_chars, args.paragraphs),
    }
    use_case = GeneratePredictionsUseCase(
        entity_api=ports["entity_api"],
        entity_repository=ports["entity_repository"],
        file_repository=ports["file_repository"],
        segmentation_repository=ports["segmentation_repository"],
        url_fetcher=None,
        suggestion_store=cast(Any, SqliteSuggestionStore(store_path)),
        default_language="en",
    )
    return use_case, ports


def _budget() -> LlmBudget:
    # The simulated scripts never call the LLM; the deny-by-default budget is
    # exactly what a wizard run without the AI allowance gets.
    price = LlmPrice(model="simulated", input_per_mtok=0.0, output_per_mtok=0.0)
    return LlmBudget(max_cost=0.0, max_requests=0, price=price)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate a bulk extraction pass and sample its memory.")
    parser.add_argument("--mode", choices=["streaming", "legacy", "gate"], default="streaming")
    parser.add_argument("--entities", type=int, default=7000)
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--page-chars", type=int, default=38_000)
    parser.add_argument("--paragraphs", type=int, default=60)
    parser.add_argument("--pdf-kb", type=int, default=300)
    parser.add_argument("--files-per-entity", type=int, default=3)
    parser.add_argument("--guard-mb", type=int, default=2048, help="0 disables the memory guard (reproduction)")
    parser.add_argument("--sample-seconds", type=float, default=0.5, help="RSS sampling interval")
    parser.add_argument("--print-seconds", type=float, default=2.0, help="live RSS line interval (0 = off)")
    parser.add_argument("--verbose", action="store_true", help="keep the app's own log lines")
    args = parser.parse_args(argv)

    if not args.verbose:
        # No stderr sink: the simulator's own timeline is the output, and an
        # abort's traceback is noise here (the pass reports it as message text).
        logger.remove()

    # The guard limit is a module global read at call time.
    pass_memory.PASS_MAX_RSS_MB = args.guard_mb

    if args.mode == "gate":
        print("SIM mode=gate (the hard gate's verdict for each script shape):")
        print("  streaming:", materialisation_problem(streaming_script(args.batch_size)) or "ACCEPTED")
        print("  legacy:   ", materialisation_problem(legacy_script(args.entities, args.files_per_entity)) or "ACCEPTED")
        return 0

    script = (
        streaming_script(args.batch_size)
        if args.mode == "streaming"
        else legacy_script(args.entities, args.files_per_entity)
    )

    print(
        f"SIM mode={args.mode} entities={args.entities} batch={args.batch_size} "
        f"page_chars={args.page_chars} paragraphs={args.paragraphs} pdf_kb={args.pdf_kb} "
        f"guard={args.guard_mb or 'off'} MB"
    )

    if args.mode == "legacy":
        # Bypass the hard gate ONLY here: the point of the simulator is to
        # reproduce the shape the gate now refuses in production.
        namespace_module.materialisation_problem = lambda *a, **k: None
        print("gate: BYPASSED for the legacy reproduction (production refuses this script)")

    tmp_dir = Path(tempfile.mkdtemp(prefix="uwazi-sim-"))
    store_path = tmp_dir / "suggestions.db"
    use_case, ports = _build_use_case(args, store_path)

    # The script runs on a deadline thread; an abort there would also print a
    # raw "Exception in thread" traceback. The pass reports the abort itself.
    threading.excepthook = lambda _args: None  # noqa: E731

    sampler = RssSampler(args.sample_seconds, print_seconds=args.print_seconds)

    # The pass's own phase lines (for_each_entity progress, memory reports,
    # the watchdog, the pass verdict) are the timeline's anchors: print each
    # one WITH the RSS at that moment.
    def _phase_sink(message: Any) -> None:
        # First line only: an abort's message carries the script's traceback,
        # which the SIM reports separately (and does not need in the timeline).
        text = str(message.record["message"]).strip().splitlines()[0][:300] if message.record["message"] else ""
        if any(marker in text for marker in ("for_each_entity", "memory:", "prediction pass", "watchdog", "ScriptRejected")):
            sampler.phase(text)

    logger.add(_phase_sink, level="INFO", format="{message}")

    sampler.start()
    started = time.monotonic()
    print(f"\nBEFORE: rss={sampler.start_mb:.0f} MB — starting the pass ({args.mode}, {args.entities} entities)")
    print(f"        live RSS every {args.print_seconds:g}s; phases marked with |")

    try:
        result = asyncio.run(
            use_case.run(
                script,
                run_id="sim",
                budget=_budget(),
                plan_kind=None,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the simulator reports, never crashes
        elapsed = time.monotonic() - started
        sampler.stop()
        print(f"\nAFTER:  rss={pass_memory.current_rss_mb():.0f} MB (peak {sampler.peak_mb:.0f} MB)")
        print(f"PASS RAISED after {elapsed:.1f}s: {type(exc).__name__}: {str(exc).splitlines()[0]}")
        sampler.report()
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return 1
    finally:
        if sampler.is_alive():
            sampler.stop()

    elapsed = time.monotonic() - started
    suggestions = SqliteSuggestionStore(store_path)
    _rows, total = suggestions.query("sim", SuggestionFilter(limit=1))
    print(f"\nAFTER:  rss={pass_memory.current_rss_mb():.0f} MB (peak {sampler.peak_mb:.0f} MB)")
    sampler.report()
    print(
        f"\nDONE status={result.status.value} suggestions={total} elapsed={elapsed:.1f}s "
        f"peak={sampler.peak_mb:.0f} MB (start {sampler.start_mb:.0f} MB, delta {sampler.peak_mb - sampler.start_mb:.0f} MB)"
    )
    if result.error:
        print(f"pass error: {str(result.error).splitlines()[0][:300]}")
    print(
        f"port calls: segmentation={ports['segmentation_repository'].calls} "
        f"files={ports['file_repository'].calls} hydration_raws={ports['entity_repository'].calls} "
        f"searches={ports['entity_api'].searches}"
    )
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
