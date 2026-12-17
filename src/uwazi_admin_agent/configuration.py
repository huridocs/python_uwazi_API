import os
from pathlib import Path

from dotenv import load_dotenv

from uwazi_agent.llm_catalog import (
    DEFAULT_PROVIDER,
    PROVIDERS,
    ProviderSpec,
    resolve_max_output_tokens,
    resolve_model,
    resolve_prices,
    resolve_provider,
)

# The package directory (``src/uwazi_admin_agent/``). The admin agent's runtime
# data lives in a self-contained ``data/`` subdir here so it is clearly scoped to
# this package and does not collide with the other packages in the repo.
ROOT_PATH: Path = Path(__file__).parent.parent.parent.resolve()
DATA_DIR: Path = ROOT_PATH / "data"

# ``.env`` is loaded here (idempotent; an already-exported value wins) because
# the LLM prices and output budget below are resolved once, at import, for the
# ACTIVE provider selected with ``LLM_PROVIDER``.
_ENV_LOADED: bool = load_dotenv(ROOT_PATH / ".env")


def _active_llm() -> tuple[ProviderSpec, str]:
    """The selected ``(provider, model)`` pair.

    A resolution error falls back to the catalog default HERE (the UI must still
    render prices and model labels); the hard failure happens when the LLM port
    is actually built, where the error names the variable to set.
    """
    try:
        spec = resolve_provider(os.environ)
        return spec, resolve_model(spec, os.environ)
    except RuntimeError:
        spec = PROVIDERS[DEFAULT_PROVIDER]
        return spec, spec.default_model


_LLM_PROVIDER, _LLM_MODEL = _active_llm()
LLM_PROVIDER_NAME: str = _LLM_PROVIDER.name
# The model id selected for that provider (shown beside the provider in the UI).
LLM_MODEL_NAME: str = _LLM_MODEL
# The label the operator sees: ``<provider>/<model>``.
LLM_ACTIVE_MODEL: str = f"{LLM_PROVIDER_NAME}/{_LLM_MODEL}"

# Per-instance data root. ``UWAZI_URL`` may name ONE instance or a
# comma-separated LIST of them; every instance gets its own tree under
# ``data/instances/<slug>/`` (see ``domain/instance_paths.py``):
# ``active_run.yaml`` names the active run, its prompt YAML lives in
# ``prompts/<name>.yaml``, per-run artifacts (prompt snapshot, generated
# script, manifest, snapshots) live under ``runs/<name>/``, tasks in
# ``tasks/<task_id>.yaml`` and the suggestions in ``suggestions.db``.
INSTANCE_IDS_DIR: Path = DATA_DIR / "instances"

# Hard cap on LLM requests per script-generation run (passed to pydantic-ai's
# ``UsageLimits``). Mirrors ``browser_agent``'s ``MAX_LLM_CALLS``; generous because
# discovery (``query_entities``) + script writing both consume requests.
MAX_LLM_CALLS: int = 70

# Output token budget per LLM call (pydantic-ai ``ModelSettings["max_tokens"]``).
# The adapter builds the model with NO ``settings``, so pydantic-ai falls back to
# the provider's default output limit. A long script (a multi-group merge can be
# 100+ lines) plus the ``GeneratedScript`` JSON wrapping + reasoning exceeds that
# default, and pydantic-ai aborts the whole ``generate`` with
# ``UnexpectedModelBehavior: Model token limit (provider default) exceeded before
# any response was generated`` on the final emit. Short scripts fit the default -> the
# failure is intermittent. We set ``max_tokens`` on the admin agent's generation
# ``Agent`` (not the shared adapter) so the fix is scoped to this package. This is a
# per-call OUTPUT budget; it is independent of ``MAX_LLM_CALLS`` (a per-run REQUEST
# count), so raising it does not lower the request budget. It is 262144 for
# every provider and ``LLM_MAX_OUTPUT_TOKENS`` overrides it. It is a ceiling,
# not a target (shorter outputs cost nothing more).
LLM_MAX_OUTPUT_TOKENS: int = resolve_max_output_tokens(_LLM_PROVIDER, os.environ)

# Total attempts for one upstream call (LLM request, or a script's
# llm_complete/llm_map) when the failure is a temporary 5xx/timeout. The Uwazi
# HTTP client already retries 5xx internally; this covers the model provider
# and the case where that retry budget was exhausted during a long read. Two
# attempts ride out a single blip without multiplying a real outage's wait.
TRANSIENT_RETRY_ATTEMPTS: int = 2

# Base backoff between those attempts (seconds; doubles per retry).
TRANSIENT_RETRY_BASE_SECONDS: float = 2.0

# UsageLimits request cap for the extractor subagent (author_html_extractor).
# The extractor samples files, authors `def extract`, and self-proves it in
# process — fewer requests than a full generation run.
MAX_EXTRACTOR_LLM_CALLS: int = 40

# Per-file character truncation for peek_file_text (generation-time HTML
# sampling). HTML supporting files can be huge; the LLM context is not.
MAX_PEEK_CHARS: int = 200_000

# --- extraction strategy benchmark (benchmark_extractor) ----------------------
#
# Scoring a candidate extractor needs entities whose target properties ALREADY
# hold a known value (that value is the ground truth). Sampling is bounded like
# every other generation-time read: a handful of entities answers "does this
# strategy work?" — a full scan is the script's job, not the benchmark's.
MAX_BENCHMARK_SAMPLES: int = 30
# Per-sample text fed to the candidate extractor: the same head-and-tail window
# the peek tools use, so the benchmark exercises the same inputs a script sees.
MAX_BENCHMARK_CHARS: int = 200_000

# --- mismatch-driven extractor refinement (benchmark_extractor) -----------------
#
# When a benchmarked strategy still mismatches, the generation agent may go back
# and re-author the extractor. The refinement loop is BOUNDED so a turn lands in
# a reasonable time: a refinement step consumes real sample reads (each one a
# live raw-entity + file fetch) plus authoring LLM calls, so unbounded "improve
# until perfect" is both slow and overfitting-prone. Hard cap per turn:
MAX_REFINEMENTS_PER_TURN: int = 3
# Mismatch examples fed back to the extractor author, per refinement step. The
# evidence must stay a manageable SUBSET, not the full list: a handful of
# varied failures is enough to diagnose a strategy, and pasting every mismatch
# invites the author to special-case each one instead of fixing the rule.
MAX_REFINEMENT_MISMATCHES: int = 5
# When the samples are too few to judge a refinement at all, refinement is
# withheld rather than offered: an "improved" extractor validated against one
# or two entities is noise, not evidence. The full benchmark keeps running
# (its sample size is the operator's chosen floor); this only gates the
# refinement loop.
MIN_SAMPLES_FOR_REFINEMENT: int = 5

# --- external URL fetching (source-page HTML extraction) ---------------------
#
# The agent's read boundary is extended to operator-supplied ``http(s)`` URLs (an
# entity's Source Page URL — a ``link`` metadata property — or a URL attachment),
# so extraction runs even when an entity has no uploaded supporting file. Because
# these URLs are external and unbounded, every fetch is fenced by a scheme
# allow-list (http/https only), a timeout, and a byte cap. Truncation is a
# separate, authoring-time concern (``URL_FETCH_MAX_CHARS``) — the exec helper
# returns the full (byte-capped) text to the pure ``extract`` function.
URL_FETCH_TIMEOUT_SECONDS: float = 15.0
URL_FETCH_MAX_BYTES: int = 5 * 1024 * 1024
# Authoring-time character truncation for peek_url_text (LLM-context bound).
URL_FETCH_MAX_CHARS: int = 200_000

# Row locale used where no row language is known (a language-independent row's
# link, a default read). The generated script is target-agnostic.
DUMMY_LANGUAGE: str = "en"

# --- controlled LLM usage (prediction passes + script helpers) -----------------
#
# Generated scripts may call the LLM per entity (extraction/enrichment) through
# the bound ``llm_complete`` / ``llm_map`` helpers. Every such call is charged
# against a user-approved :class:`LlmBudget`: the DOLLAR cap is the
# AUTHORITATIVE limit (enforced before each call against the price-derived
# cost, aborting the pass cleanly); the request count is a backstop against
# cheap-call runaway loops. The prices below convert usage into that money.
# They are provider-aware: the catalog price of the provider's DEFAULT model
# (``LLM_PROVIDER``) applies, and any other model stays UNPRICED (0.0) unless the
# operator sets ``LLM_PRICE_*`` — pricing one model at another's rate would make
# the dollar cap silently wrong. ``LLM_PRICE_*`` always overrides.
LLM_PRICE_INPUT_PER_MTOK, LLM_PRICE_OUTPUT_PER_MTOK = resolve_prices(_LLM_PROVIDER, _LLM_MODEL, os.environ)

# Entities per ``llm_map`` call: the batch size the helper splits its input list
# into, so one LLM request covers many entities (and the request cap is spent
# per batch, not per entity).
LLM_MAP_BATCH_SIZE: int = 10

# How many ``llm_map`` batch requests may be in flight at once. Batches stay
# ordered and each batch is still ``LLM_MAP_BATCH_SIZE`` entities; concurrency
# only overlaps their latency (a slow model answering 3 batches in parallel
# instead of one after another). It does NOT lower the request count or cost,
# and the ledger admits at most this many already-issued requests past the
# budget ceiling if the cap trips mid-flight.
LLM_CONCURRENCY: int = 3

# How many held-out entities the validation scoring pass may evaluate at once.
# Each concurrent pass is one isolated script invocation (its own entity, its
# own recorded writes) sharing the run's ONE LlmLedger, so this bounds the
# script work in flight without multiplying the approved budget. 1 keeps the
# old strictly-sequential behaviour.
VALIDATION_CONCURRENCY: int = max(1, int(os.environ.get("ADMIN_VALIDATION_CONCURRENCY", str(LLM_CONCURRENCY))))

# Default ceilings for a prediction pass, shown in the cost dialog and used as
# the enforced cap unless the operator tightens them before approving. The
# dollar cap is the one the operator edits; the request backstop bounds a
# pathological cheap-call loop.
PREDICTION_DEFAULT_MAX_COST: float = 10.0
PREDICTION_DEFAULT_MAX_REQUESTS: int = 2000

# Default hard caps for ONE prompt-improvement chat turn (the chat's LLM call).
# The turn is a single tool-free request; the caps are the enforced backstop.
IMPROVE_DEFAULT_MAX_COST: float = 0.05
IMPROVE_DEFAULT_MAX_REQUESTS: int = 1

# Hard caps on the GENERATED SCRIPT's own llm_complete/llm_map calls (the
# wizard's caps step; enforced by the planning pass's LlmLedger). They apply
# ONLY to the script's tool calls — never to script generation, which is
# capped by MAX_LLM_CALLS/LLM_MAX_OUTPUT_TOKENS. A script that computes in
# pure Python spends nothing under them.
#
# The defaults are ZERO on both dimensions (deny-by-default): a wizard run
# leaves them untouched, so the script's LLM tools abort cleanly on their
# first call. The operator opts in by raising either cap in the wizard.
SCRIPT_DEFAULT_MAX_COST: float = 0.0
SCRIPT_DEFAULT_MAX_REQUESTS: int = 0

# The wizard's AI-allowance prefill when the operator LETS the task use the AI.
# The checkbox is the opt-in, so a checked box must not prefill the
# deny-by-default zero: this small cap covers a typical summary-style run.
WIZARD_DEFAULT_AI_ALLOWANCE: float = 1.0

# Rows per page in the review table (server-side pagination over 10k+ rows).
REVIEW_PAGE_SIZE: int = 25

# The per-instance SQLite file holding every run's predictions (suggestions)
# and prediction-attempt rows lives under the instance's own tree
# (``data/instances/<slug>/suggestions.db``) — one DB (not per-run files)
# because the review grid needs SQL-side filtering/pagination/aggregation over
# ~10k rows. Multistep tasks: one YAML per task under the instance's
# ``tasks/`` directory.

# Safety cap: refuse to execute a run whose touch set exceeds this many entities.
MAX_ENTITIES_PER_RUN: int = 10000

# Uwazi's search API returns at most this many entities per request. The bound
# read helpers clamp a script's `limit` to it, so no script can ask for (or
# hold) a larger single result.
MAX_ENTITIES_PER_SEARCH: int = 10000

# Safety cap on a generated script's READ volume for one pass. A script can call
# query_entities repeatedly; without a bound one pass can page the whole instance
# into memory (and into the LLM's context). 20k covers a 10k-entity run with the
# discovery reads around it.
MAX_ENTITIES_READ_PER_PASS: int = 20_000

# Safety cap on dry-run recorder rows for one pass. A runaway loop that keeps
# writing is stopped by the wall-clock deadline too, but this bounds the memory
# a recorded pass can accumulate before that fires.
MAX_DRY_RUN_RECORDS: int = 200_000

# --- memory guard + lazy bulk results ------------------------------------------
#
# A generated script decides how much of the instance it holds at once: the bulk
# read helpers used to return a dict of EVERY fetched value, so a script that
# passed the whole scope to ``get_segmentation_parallel``/``get_file_bytes_parallel``
# grew with the scope. A real production pass reached ~4.9 GiB of RSS and the
# HOST OOM killer took the admin server (and every operator's session) with it.
#
# Two independent bounds now exist:
#
# 1. Above ``LAZY_RESULTS_THRESHOLD`` ids the bulk READ helpers return a lazy,
#    dict-like view (``use_cases.lazy_results.LazyResults``) that fetches on
#    access through the existing on-disk cache and keeps only a small window in
#    RAM. Small results stay plain dicts, so short runs and tests are unchanged.
# 2. The pass checks its own RSS between batches and ABORTS CLEANLY above
#    ``PASS_MAX_RSS_MB`` — keeping every row recorded so far (the same path a
#    budget halt takes) instead of being killed mid-write.
#
# The ceiling sits below the smallest production container we know of, so the
# abort happens while there is still headroom to finish the pass row and answer
# the browser. Override per host with ``ADMIN_PASS_MAX_RSS_MB`` (0 disables).
PASS_MAX_RSS_MB: int = int(os.environ.get("ADMIN_PASS_MAX_RSS_MB", "3584"))

# A task-creation worker runs in its OWN short-lived process, so the absolute
# ceiling above is measured from that worker's fresh ~180 MB baseline. The
# growth bound is what actually stops a greedy pass: once the worker has grown
# this much over its start RSS it aborts cleanly (rows recorded so far are
# kept). ``0`` disables the growth bound and leaves the absolute ceiling only.
PASS_MAX_GROWTH_MB: int = int(os.environ.get("ADMIN_PASS_MAX_GROWTH_MB", "3584"))

# --- task-creation workers (separate processes) -------------------------------
#
# Generation + the planning pass allocate the largest object graphs in the
# product. Running them in the web process left freed pages in that process's
# allocator arenas forever (RSS only returned on restart), and a runaway pass
# could take every operator's session with it. Each creation now runs in a
# short-lived worker process: its exit returns every page to the OS by
# construction. These settings govern the parent side.

# How many creation workers may run at once per web process. One is the safe
# default: each pass may allocate a GB or more, and concurrent passes would
# multiply the host's memory footprint (and the load on Uwazi). Different tasks
# queue FIFO and show "Waiting to start" on their row.
TASK_MAX_CONCURRENT: int = max(1, int(os.environ.get("ADMIN_MAX_CONCURRENT_TASKS", "1")))

# Wall-clock ceiling for ONE worker process (generation + validation sampling +
# the planning pass). The generated script's own deadline is
# ``SCRIPT_TIMEOUT_SECONDS``; this is the outer backstop that also covers a
# stuck model call. A worker that overruns is terminated and reported as failed.
TASK_TIMEOUT_SECONDS: float = float(os.environ.get("ADMIN_TASK_TIMEOUT_SECONDS", "18000"))

# Hard parent-side RSS ceiling for one worker process, as a last resort for a
# pass that grows outside Python's view (native buffers) or ignores its own
# guard. The worker is normally stopped first by ``PASS_MAX_GROWTH_MB``, which
# keeps the rows it recorded. The parent's hard kill cannot guarantee that, so
# it is deliberately much higher. ``0`` disables the parent monitor.
TASK_HARD_MAX_RSS_MB: int = int(os.environ.get("ADMIN_TASK_HARD_MAX_RSS_MB", "4096"))

# Ids above which a bulk read helper returns the lazy view instead of a dict.
# 200 is where a plain dict stops being cheap (a segmentation is ~75 KB); above
# it the view fetches in BATCHED_READ_CHUNK_SIZE pages and keeps a
# LAZY_RESULTS_CACHE_SIZE window (~15 MB) resident.
LAZY_RESULTS_THRESHOLD: int = int(os.environ.get("ADMIN_LAZY_RESULTS_THRESHOLD", "200"))

# Values a lazy view keeps in RAM (LRU). Must be at least one fetch chunk so a
# chunk is not evicted while it is being iterated.
LAZY_RESULTS_CACHE_SIZE: int = int(os.environ.get("ADMIN_LAZY_RESULTS_CACHE_SIZE", "200"))

# Ids per batch inside the batched read helpers (``get_page_text_parallel`` and
# one lazy-view page): fetch a bounded slice, keep only the extracted result,
# check the memory guard after each slice — peak memory is one batch plus the
# (small) result.
BATCHED_READ_CHUNK_SIZE: int = int(os.environ.get("ADMIN_BATCHED_READ_CHUNK_SIZE", "100"))

# Number of entities to apply per batch during execute. Consumed in Phase 5.
EXECUTE_BATCH_SIZE: int = 50

# Ids per ``POST /api/entities/multipleupdate`` call. Uwazi rejects more than
# 1000 ("You must provide at most 1000 entity ids for multiple update"), and the
# endpoint is all-or-nothing per call, so the review table's homogeneous
# property writes are chunked at this size and fall back per entity on refusal.
BULK_UPDATE_MAX_IDS: int = 1000

# Default on-error policy for the execute step (Phase 6). Parsed into
# ``OnErrorPolicy`` by the CLI. "stop" leaves the partial run for the operator
# to revert explicitly; "stop-and-revert" auto-reverts whatever was backed up
# before the error. Kept as a string so ``configuration.py`` stays stdlib-only.
DEFAULT_ON_ERROR_POLICY: str = "stop"

# --- persistent cross-task file/entity cache ----------------------------------
#
# A generated extraction script does an N+1 read per entity (one raw-entity GET
# + one GET per supporting file), repeated across a turn's up-to-4 dry-run
# passes, the execute pass, and every later task (~2h per full pass on the
# production instance). The cache is rooted under DATA_DIR so it survives
# across processes, tasks, and runs, and is namespaced per Uwazi instance URL
# (the same sharedId on two instances means different data).
#
# File bytes are immutable per Uwazi storage filename (minted fresh on every
# upload — app/api/files/filesystem.ts — and never rewritten), so they cache
# forever EXCEPT that our own file deletes evict the deleted files' entries
# (the delete helpers own the eviction; it is lossless — the backup store
# captured the bytes before the delete). Entity raws are mutable (agent
# writes + direct human edits), so they carry a TTL plus write-path
# invalidation (CachedEntityRepository on save/delete; BackupIntercept for
# sandbox CRUD writes AND files-collection mutations — deletes + revert
# re-uploads; VerifyRevertUseCase refetches fresh). Set
# UWAZI_ADMIN_FILE_CACHE=0 to bypass the cache entirely for debugging.
FILE_CACHE_ENABLED: bool = True
FILE_CACHE_DIR: Path = DATA_DIR / "file_cache"
# Hard cap on total cached bytes (files + raws) per instance. The 15k x 2 x
# 60KB supporting-file working set is ~1.8 GB plus ~0.5 GB of raw JSONs, so
# 4 GiB keeps a full pass resident; the amortized LRU eviction trims older
# entries whenever the cap is exceeded.
FILE_CACHE_MAX_BYTES: int = 4 * 1024 * 1024 * 1024
# Puts between amortized eviction scans (one scan drops expired raws, then
# oldest-mtime entries until back under 90% of FILE_CACHE_MAX_BYTES).
FILE_CACHE_EVICT_SCAN_INTERVAL: int = 256
# Freshness window for cached entity raws, in seconds. Human edits made
# directly in Uwazi are invisible to write-path invalidation, so this bounds
# how stale a cached raw can be against a direct human edit.
ENTITY_CACHE_TTL_SECONDS: float = 600.0
# When True (default), BackupIntercept snapshot fetches bypass the raw cache
# (invalidate-then-refetch) so backups always capture live server truth — the
# revert path's correctness outweighs execute speed. The script's own reads
# still hit the cache. Flip to False to also serve snapshots from cache.
ENTITY_CACHE_FRESH_SNAPSHOTS: bool = True

# --- auto-throttled parallel bulk helpers --------------------------------------
#
# The generated scripts' bulk cost is serial HTTP: the update/create ports loop
# per entity inside ONE port call (one request per entity, minutes per 10 000 on
# a remote production instance), and the raw repositories block per fetch. The
# ``*_parallel`` script helpers run that work on up to THROTTLE_MAX_WORKERS
# worker threads and adapt the worker allowance after EVERY batch: a load
# complaint (429 / rate-limit text) drops it by one toward THROTTLE_MIN_WORKERS,
# and THROTTLE_PROMOTION_STREAK consecutive clean batches raise it by one back
# toward the cap. "4 processes" = these 4 concurrent workers: the sandbox
# helpers are closures (unpickleable) and share one logged-in session, so
# threads — not OS processes — are the parallel unit.
THROTTLE_MAX_WORKERS: int = 4
THROTTLE_MIN_WORKERS: int = 1
# Consecutive clean batches required before the allowance grows by one.
THROTTLE_PROMOTION_STREAK: int = 3
# Breather after a load complaint (the per-request retry layer already honors
# Retry-After; this lets the instance drain before the NEXT batch arrives).
THROTTLE_PENALTY_PAUSE_SECONDS: float = 1.0
# Entities per port call inside the parallel write helpers — the same "~50"
# granularity the sequential contract teaches, now one task per chunk.
PARALLEL_WRITE_BATCH_SIZE: int = EXECUTE_BATCH_SIZE

AI_TRANSLATED_MARKER = "(AI translated) "
