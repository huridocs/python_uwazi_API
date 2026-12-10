<h3 align="center">Python Uwazi API</h3>

<p align="center">
  A Python client for the <a href="https://www.uwazi.io/">Uwazi</a> API with Pydantic models and pandas support.
</p>

---

## Installation

### From Git
```bash
pip install git+https://github.com/huridocs/python_uwazi_API@2026.12.10.2
```

### Local Development
```bash
git clone https://github.com/huridocs/python_uwazi_API.git
cd python_uwazi_API
uv sync
```

**Requirements:** Python >= 3.12

---

## Quick Start

```python
from uwazi_api.client import UwaziClient

# Authenticated client (full access)
client = UwaziClient(user="admin", password="admin", url="http://localhost:3000")

# Authenticated client with two-factor authentication (TOTP)
# Generate a fresh TOTP code before constructing the client.
client = UwaziClient(user="admin", password="admin", url="http://localhost:3000", token="123456")

# Public client (read-only, no credentials needed)
client = UwaziClient.public("https://public.uwazi.org")

# Search entities by text
results = client.search.search_by_text(search_term="Malawi")

# Get an entity
entity = client.entities.get_one(shared_id="shared_id", language="en")

# Export to DataFrame
import pandas as pd

df = client.exports.to_dataframe(start_from=0, batch_size=100, template_name="template_name", language="en", published=False)
```

---

## Admin Agent Web UI

`src/uwazi_admin_agent` ships a NiceGUI web app for creating and running Uwazi
admin agent tasks from a browser. It is **not** part of the library above — it
runs as its own server on port `5055`.

### Configuration

Create a `.env` file in the repo root with:

```
UWAZI_URL=http://localhost:3000
UWAZI_USER=your-admin-account
UWAZI_PASSWORD=your-admin-password

# LLM backend: ollama (default) | opencode | openrouter
LLM_PROVIDER=ollama
OLLAMA_API_KEY=<api-key>

# when LLM_PROVIDER=opencode (instead of OLLAMA_API_KEY)
# OPENCODE_API_KEY=oc_sk_...
# OPENCODE_MODEL=deepseek-v4.1-flash
```

- `UWAZI_URL`, `UWAZI_USER`, `UWAZI_PASSWORD` — required; validated at the web
  login gate. **There is no default account**: an empty username or password is
  refused without ever contacting the Uwazi instance.
- `LLM_PROVIDER` — which backend every agent LLM call uses: `ollama` (default),
  `opencode` (OpenCode Console's OpenAI-compatible gateway), or `openrouter`.
  An unknown value is refused when the LLM is built instead of silently falling
  back to ollama.
- `OLLAMA_API_KEY` — required when `LLM_PROVIDER=ollama` (the default). This is
  a key for the hosted API at `https://ollama.com/v1`, not a local Ollama
  install.
- `OPENCODE_API_KEY` — required when `LLM_PROVIDER=opencode`; a Console API key
  (`oc_sk_...`). `OPENCODE_MODEL` (default `deepseek-v4.1-flash`) and
  `OPENCODE_BASE_URL` (default `https://opencode.ai/inference/openai/v1`; use
  `https://opencode.ai/inference/go/openai/v1` for a Go subscription) are
  optional. Free-tier `*-free` models are refused with HTTP 403 outside the
  `opencode` CLI, so use a paid model here.
- `OPENROUTER_API_KEY` — required when `LLM_PROVIDER=openrouter`, together with
  `OPENROUTER_MODEL` (OpenRouter has no default model).
- `LLM_MODEL` — overrides the active provider's default model (it wins over
  `OLLAMA_MODEL` / `OPENCODE_MODEL` / `OPENROUTER_MODEL`).
- `LLM_MAX_OUTPUT_TOKENS` — per-call output ceiling, 262144 by default for
  every provider.
- `LLM_PRICE_INPUT_PER_MTOK`, `LLM_PRICE_OUTPUT_PER_MTOK` — rates behind the
  dollar cap on generated-script LLM calls. The provider's default model is
  priced from the catalog automatically; any other model stays "pricing
  unconfigured" (the dialog says so and no dollar cap is projected) until you
  set these explicitly.
- `ADMIN_WEB_PORT` (default `5055`), `ADMIN_WEB_STORAGE_SECRET`,
  `ADMIN_WEB_PUBLIC_URL`, `UWAZI_ADMIN_FILE_CACHE=0` (disables the per-instance
  disk cache, which can grow up to 4 GiB under
  `src/uwazi_admin_agent/data/file_cache/`) are all optional.
- `ADMIN_WEB_PUBLIC_URL` is this app's public address (e.g.
  `https://admin.example.org`). It is the declared origin for a remote
  deployment (the host guard refuses another host without it). When unset, the
  app is loopback-only.
- `ADMIN_WEB_ALLOW_INSECURE=1` lets a non-loopback bind serve plain HTTP (for a
  trusted VPN or private LAN). It drops the HTTPS requirement and never marks
  the session cookie `Secure`; `ADMIN_WEB_STORAGE_SECRET` is still required.
  Leave it unset when a reverse proxy terminates TLS.
- `ADMIN_WEB_STORAGE_SECRET` signs the session cookie. **Set it in any shared
  deployment:** the cookie's session id is the only thing naming the
  server-side session, so a well-known value would let a leaked id be replayed
  as a login. When unset, a random per-start secret is used and a warning is
  logged (sessions then end on restart).
- The **Uwazi password is never written to disk.** Login credentials are kept
  in the server process's memory, keyed by a random, non-secret token that is
  the only credential-related value in the persisted session document
  (`.nicegui/storage-user-*.json`). A restarted server therefore logs everyone
  out: log in again after a restart.

#### Several Uwazi instances

`UWAZI_URL` may hold **one URL or a comma-separated list**:

```
UWAZI_URL=http://localhost:3000,https://uwazi.example.org
```

- The admin web serves **one URL prefix per configured instance**:
  `http://localhost:5055/localhost` for `http://localhost:3000`,
  `http://localhost:5055/upr-info` for `https://www.upr-info.org`, … There is
  **no instance picker** and no instance list anywhere. A path is a TOKEN
  matched against the configured list (host name, host, host with port, the
  netloc as configured, and the full URL) and the CONFIGURED url is what is
  used, so a path can never point the login at another host. A path that names
  no configured instance — or several — answers with a minimal dummy page,
  which never discloses which instances exist.
  Opening a bare `http://localhost:5055/` shows guidance to use the full link
  instead of a login form.
- The login screen **shows where the credentials are going**: a compact card
  above the form prints the instance's full url, and the account named by the
  link's `user` parameter, so the operator can verify the target before typing
  a password.
- **Every task and run belongs to the instance that created it.** Switching
  instances shows an empty task table, because a run's shared ids only make
  sense on their own instance. To switch, log out and open the link of the
  other instance.
- **The instance stays in every in-app URL.** After login the app navigates to
  `/localhost/app` (and the review/task pages live under the same prefix), so
  a reload — including one after a restart dropped the in-memory credentials —
  returns to the **login page of that same instance** instead of the dummy
  page. A page whose prefix names a different instance than the session's is
  sent to that instance's login page rather than serving the wrong instance's
  data.
- **Isolation is enforced, not just intended.** Toasts and table refreshes
  reach only clients whose session is still logged in to that same instance;
  a page whose session logged out (in any tab) stops reading that instance's
  runs, tasks and executions; the in-app log viewer was removed because a
  process-wide log shares every instance's run ids; and run/task names are
  validated so a name can never step outside its instance's directory.
- The credentials (`UWAZI_USER`/`UWAZI_PASSWORD`) are **shared** by all listed
  instances — there is no per-instance credential model.
- Each instance gets its own on-disk tree, so nothing bleeds across them:

  ```
  src/uwazi_admin_agent/data/instances/<slug>/
    active_run.yaml      # the active run
    prompts/<name>.yaml  # the prompt source of truth
    runs/<run_id>/       # manifest, snapshots, script.py, audit.jsonl
    tasks/<task_id>.yaml
    suggestions.db
  ```

  The slug is the instance URL's host (plus port) with a short digest suffix.
  The old flat `data/` layout is **not** migrated — it is simply no longer
  read.
- The CLI (`uwazi-admin-agent …`) is single-instance: it targets the **first**
  configured URL.
- The **property filler** is single-instance too: it targets
  `PROPERTY_FILLER_UWAZI_URL` when set, otherwise the **first** URL (with a
  startup warning). Set `PROPERTY_FILLER_UWAZI_URL=https://one.instance` when
  running the filler alongside the admin agent and it should administer a
  different instance than the first one.
- **Every consumer accepts either shape.** A one-instance consumer (the CLIs,
  the property filler, the REST API, the E2E suites) resolves a comma-separated
  `UWAZI_URL` to its **first** entry through
  `uwazi_api.instance_urls.first_instance_url`, so a shared list value never
  reaches a client as a URL. `PROPERTY_FILLER_UWAZI_URL` accepts the same shape.
- `docker-compose.yml` passes `UWAZI_URL=${UWAZI_URL}` through unchanged, so a
  comma-separated value reaches the admin agent as-is; the property filler also
  receives `PROPERTY_FILLER_UWAZI_URL` (empty by default) to override which
  single instance it targets.

### Linux

```bash
uv sync
uv run uwazi-admin-web
```

### Windows

Requirements: Python >= 3.12 and uv (e.g. `winget install astral-sh.uv`).
No Postgres, Docker, or WSL is needed for this app; all its data paths are
resolved relative to the package and work on NTFS.

```powershell
uv sync
set PYTHONUTF8=1
uv run uwazi-admin-web
```

`set PYTHONUTF8=1` avoids `UnicodeEncodeError` from the logging output on
cp1252 consoles (use `setx PYTHONUTF8 1` to make it permanent).

### Run it

Open `http://localhost:5055/<instance>` — one prefix per configured instance; the
server logs every one at startup, and a bare `http://localhost:5055/` only shows
guidance — and log in with your Uwazi credentials. The server
binds `0.0.0.0`, so other LAN hosts can reach it if port 5055 is opened on the
host firewall. Run data (prompts, runs, audit logs) lives under
`src/uwazi_admin_agent/data/`.

#### Failed-login lockout

Four wrong passwords lock the account (the instance + the username) out of the
login page. A locked account is refused **without contacting the Uwazi
instance**, and the block lasts until the admin agent service is restarted —
the counters live in process memory, so `docker compose restart uwazi-admin-web`
clears them. A successful login clears the account's counter.

Only a **refused** credential counts: an unreachable instance, a wrong URL or a
5xx is an operational failure and never locks anyone out.

#### The websocket is bound to your session

NiceGUI dispatches a browser event by `client_id` alone, so a websocket that
carries no session cookie could otherwise drive another browser's client — and
the server would execute it with that browser's Uwazi credentials. Every socket
is therefore bound to the browser session that owns its client:

- a websocket that carries no session cookie is refused at connect time;
- a websocket may only drive the clients of its own session, and may only
  join its own client's room.

Both web apps install the guard (`uwazi_api.socket_guard`), so the admin agent
and the property filler are covered.

### Login links

Each configured instance has its own URL path — and, optionally, a preselected
account — so a link can open the right instance with the username prefilled:

```
http://localhost:5055/upr-info?user=admin
```

- The path is a **token**, matched EXACTLY against the configured `UWAZI_URL`
  list: the host's first dot-label with a leading `www.` skipped (`upr-info`,
  `girlsrightsplatform`), the host (`upr-info.org`,
  `girlsrightsplatform.org`), the host with its port (`localhost:3000`), the
  netloc as configured (`www.upr-info.org`) or the full URL. Only a CONFIGURED
  url is ever used downstream, so a forged path can never point the login at
  another host — an unknown path, a path naming several instances, and any
  other address answer with a minimal dummy page and **no login form**.

  So with `UWAZI_URL=http://localhost:3000,https://www.girlsrightsplatform.org`:

  ```
  http://localhost:5055/localhost              # local instance
  http://localhost:5055/girlsrightsplatform     # www host, no "www"
  http://localhost:5055/localhost:3000          # the same, spelled with the port
  ```

  The canonical link of every instance is printed at startup (`open … to log
  in`); the other accepted spellings work too. Old `?instance=…` links are
  dead: that URL is the bare path plus a query, which renders the guidance
  page.
- The `user` query parameter is optional. With it, the username field is not
  shown; without it, the admin types their username. A link whose username is
  stale is fixed by dropping `?user=…` from the URL.
- **The link carries no credential.** The password is always typed by the
  admin and validated against Uwazi with a real `POST /api/login`.
- Links are written by hand or shared by any channel: this app no longer
  generates or prints them per recipient (there is no invite-links dialog and
  no `links` CLI step) — the URL above is the whole contract.

### Reviewing: selection scan → run → revert

Every task has a **review page** (`/review/<run_id>`, reachable from the runs
table's `fact_check` action or its row menu). The review flow is built on the
**two-script model** — a generation turn emits TWO scripts:

1. **Selection script** (`script.py`, read-only) — discovers the affected
   entities and declares one intended change per entity. Run it with **"Scan
   entities"**: a dry pass (real reads, zero writes) whose records become the
   review table's suggestions, grouped one row per affected entity and scored
   against the values Uwazi currently holds (stored in a local SQLite file,
   `data/suggestions.db`).
2. **Apply script** (`apply_script.py`) — applies the change to EXACTLY ONE
   entity via the bound `TARGET_SHARED_ID`. It is the only place LLM work
   (`llm_complete`/`llm_map`) survives generation, so the expensive pass never
   runs at task creation.

On the review page:

- the table lists ONE row per affected **entity** (the operation), with a
  checkbox; expanding the row (or **Expand all**) lists its **suggestions** —
  one per property value per language, one per relationship link — each with its
  own checkbox, status badge and actions. One entity written in two languages is
  still ONE row, with one part per language;
- **Run (N)** writes the checked suggestions through one accumulating,
  revertable *apply run* (`<run>-apply`). Property rows are pushed as batched
  partial updates; whole-entity rows (delete/publish/...) and creates go through
  their dedicated helpers. Ticking an operation ticks all its parts, and ticking
  its last part ticks the operation. An operation's own **Run** button runs its
  ticked parts (all of them when none is ticked); a suggestion's **Run** writes
  exactly that property. A locked part (delete/publish/merge) runs with its
  operation, since it is one action on Uwazi's side;
- **Revert** on an operation restores that entity to the backup the run made
  BEFORE any of its writes (all its languages share one backup). A written
  property suggestion also offers its own **Revert**, which puts back just
  that property and leaves the run's other writes in place. **Revert task** (or
  the apply run's own revert) undoes everything in one action. The **Value**
  column (and the entity window's `Value:` line) keeps the PRE-run value after a
  Run — it is the before-state the Revert restores, and running a row does not
  rewrite it; only **Sync with Uwazi** re-reads values from Uwazi;
- the entity window (click the title, or a suggestion's **Edit** icon) shows
  the primary PDF beside the entity's property rows; opening it from a
  suggestion highlights that property;
- filters (Status, Discarded, Op, Property with its accuracy, Language, Match,
  Search) are SUBOPERATION filters: an operation whose every part a filter
  removed is not shown, and a Run under a filter writes only the parts the
  filter left. **Discard (N)** (and the per-row **Discard**) marks the checked
  suggestions as discarded — "the end user does not want this executed". A
  discard is a MARK, not a delete: a Run never writes a discarded row, the
  reason the operator typed is stored with it, and **Restore** brings the
  operation back into the review queue. The **Discarded** filter reads both
  halves of that decision ("discarded" / "not discarded");
- **Show prompt** opens the prompt chat: the run's whole prompt context — the
  original prompt, the validation clarifications, and every revision with its
  answers and the clarification's understanding — then regenerates ONE fresh
  script from all of it. Nothing is replayed from an old generation conversation,
  so the CURRENT contract is always what the generator reads.

CLI equivalences: `scan` = the selection scan; `apply` = accept everything of
the latest attempt and push it into the apply run. There is deliberately no
`execute` step: a task-scope script never executes whole-set.

### Extraction helpers in the generated script

Bulk extraction over HTML files or a PDF's segmented text is the common task, and
its two hardest parts (matching a document's wording to a schema label, and
pulling a date out of prose) are now bound into the sandbox instead of being
hand-rolled by every regenerated script:

- `textmatch` — `ratio` / `partial_ratio` / `token_sort_ratio` /
  `token_set_ratio` / `wratio` returning `0..100`, plus `rank(query, choices,
  score_cutoff=…)` and `best(…)`. Backed by `rapidfuzz`; lexical only (a value
  that needs genuine judgment still goes through `llm_complete`/`llm_map` under
  the approved caps). `best` returns `None` below the cutoff, so a classification
  never writes the "closest" thesaurus label by accident.
- `dateparse` — `parse` / `find` / `is_date`, returning `"YYYY-MM-DD"` only for a
  date-SHAPED token that parses without fuzzy matching and names its year.
  Deliberately stricter than a generic parser: `dateutil`'s fuzzy mode turns
  `"section 4.2"` into a calendar day, and a fabricated date is a real write.

Both are deterministic, pure, and safe to call per entity — a bulk pass over
10 000 entities stays reproducible, and a rerun shows the operator the same
values.

**Choosing a strategy with evidence.** The generation agent (and its nested
extractor subagent) has a `benchmark_extractor` tool that scores 2–3 candidate
`def extract(text, ctx)` sources against the values the sampled entities ALREADY
carry, over the SAME samples. It reports accuracy, coverage, and the worst
mismatches per property. The distinction that matters: `missing` leaves an entity
untouched, while `mismatched` would WRITE A WRONG VALUE — so a strategy is ranked
by accuracy first, then by fewest mismatches. Ground truth can be overridden with
an explicit `known_values` map for properties that are still empty.

Two model-based alternatives were considered and **not** adopted:

| option | why not |
|---|---|
| GLiNER (zero-shot date/entity detector) | pulls `torch` + `transformers` + CUDA wheels (Torch's manylinux wheel alone is 539 MB) into a 414 MB app environment, and downloads model weights on first use; non-deterministic across model versions, while the date case — its strongest fit — is covered exactly by `dateparse` |
| SetFit (few-shot topic classifier) | same torch footprint plus a per-task TRAINING step requiring operator-supplied labelled examples; `textmatch.best` over the thesaurus labels answers the topic-mapping case for free, and `llm_map` covers the semantic cases lexical matching cannot |

### Controlled LLM usage

A script can call the LLM per entity through two helpers bound into the sandbox:
`llm_complete(instruction, text)` and `llm_map(instruction, items)` (batched).
Before any LLM-spending action — generating a script or a prediction pass — a
dialog shows the projected request/token counts and an *estimated* cost and lets
you tighten the **hard limits** that are enforced at runtime. When a limit is hit the pass aborts cleanly: predictions never write to
Uwazi, so everything recorded before the halt is kept and reviewable.

Pricing is a placeholder and must be set for your provider via
`LLM_PRICE_INPUT_PER_MTOK` / `LLM_PRICE_OUTPUT_PER_MTOK`; the enforced limits are
request/token counts, not money.

### Multistep tasks

The New Task wizard accepts extra step prompts (one per line) to create a
**multistep task** — one generated run (one planning script) per step
(`/task/<task_id>`). Each step card shows the status, its selection scan's
implication counts ("Refresh implications"), and a **"Review & apply"** link to
the step's own review page — reviewing there is what writes; the task page has
no whole-set Execute button. Reverting is **whole-task only**: a single
"Revert task" button undoes every executed step AND every accept in reverse
order (later steps first, a step's apply run before its own run), stopping at
the first failure so the remainder stays visible for retry. Standalone runs
keep their per-run revert in the runs table.

### End-to-end check: per-language text properties

`uwazi-admin-agent text-property-e2e` exercises the per-language text-property
path against the **live** instance, driving the UI's own steps in the UI's own
order (create the task → plan → Run → revert → verify). It is the regression
harness for the case where one entity carries a `text` property in two
languages (`en` and `es`) with a **different value per language** — Uwazi
stores one entity-language ROW per translation (same `sharedId`, different
`_id`), a text property holds exactly ONE value per row, and the write's
`locale` cookie picks the row.

```bash
uv run uwazi-admin-agent text-property-e2e --user admin --password admin
```

It creates **three** tasks, each a different angle on the same use case:

| task | shape | what it proves |
|------|-------|----------------|
| 1 | two steps — one per language, over the same entities | the two language rows are written independently, and the whole-task revert undoes both |
| 2 | one step covering both languages of every entity | a single run can write both rows without merging them |
| 3 | one step with a different batch size per language (2 vs 4) | the language groups are independent in count too |

Every task writes real values into real entities, so the driver is
**idempotent**: it captures the current values first, reverts through the
ordinary revert path, and restores anything the revert did not cover through a
direct write to the same endpoint. A second run therefore starts from the same
state as the first, and the report ends with an explicit
`idempotency: property values unchanged=True whole entities unchanged=True`
line. The run folders and the task files are deleted at the end unless
`--keep-runs` is passed.

### What it checks beyond the value itself

The driver compares the **whole entity raw** (every metadata property and
every top-level field), not just the property under test, so it answers the
data-loss question directly:

- **no data loss on the write** — "the run changed ONLY the target property",
  "the run changed no other field of the entity (title, files, ...)" and "the
  run changed NOTHING on the rows it did not select" (the sibling language's
  row is byte-identical);
- **the revert really restores** — "the task's revert restored the WHOLE
  entity (every property)" and "the task's revert restored every other field",
  plus the agent's own post-revert verification (`ok=True mismatches=0`).

`editDate` (server-managed, advances on every save) and `relations` (a
read-only denormalized view) are excluded from the comparison — exactly like
the agent's own verification does.

Options: `--template` (default `DOCUMENT`), `--property` (default: the
template's first non-title `text` property), `--entities` (entities per
language for tasks 1 and 2, default 2), `--keep-runs`.

---

## Property Filler Web UI

The property filler (`python -m uwazi_property_filler.drivers.web.app`, port
`PROPERTY_FILLER_PORT`, default `7050`) is the operator-facing app that fills
a document property from the document itself. It has its own login gate: the
operator signs in with their Uwazi credentials, and the app then talks to the
instance with those credentials.

### Suggestion sources

Precomputed suggestions are read from **JSON Lines files**. Every `*.jsonl`
file in a suggestions directory is one *source*, identified by its file stem,
and each row is one entity's suggestion:

```json
{"id": "<shared_id>:<object_id>", "predicted_labels": ["Family", "Identity"]}
```

- `id` — the Uwazi entity's shared id, **before the first colon** (`qt7fau6bu7p`
  in `qt7fau6bu7p:6a75c5bad410d2e28bd5e59c`); the trailing segment is the
  document's database ObjectId. A plain shared id is accepted too,
- `predicted_labels` — the suggested values (a list, or a single string),
- `property_name` — optional; defaults to the configured fill property,
- `confidence` — optional; defaults to `1.0`,
- `source` — optional; overrides the file stem as the source id.

A malformed row is logged and skipped: one bad line never hides the rest.

Two kinds of directories are scanned:

| Directory | Where | Purpose |
|-----------|-------|---------|
| **Packaged** | `src/uwazi_property_filler/resources/suggestions/` | Ships with the code and the container image. Always read, so a deployment has the precomputed predictions without copying a data file around. |
| **Runtime** | `data/suggestions/` (the repo's data dir) or `PROPERTY_FILLER_SUGGESTIONS_DIR` | Operator-owned. `PROPERTY_FILLER_SUGGESTIONS_DIR` takes a comma-separated list of directories. |

Dropping another `*.jsonl` file into either directory exposes another model's
predictions without changing the UI. The files are re-read on demand (the
reader caches on each file's mtime and size), so a replaced file is picked up
without a restart.

---

## Client Services

The `UwaziClient` provides access to these services:

| Service | Property | Description |
|---------|----------|-------------|
| Entities | `client.entities` | CRUD operations on entities |
| Templates | `client.templates` | Manage entity templates |
| Files | `client.files` | File upload/download operations |
| Thesauri | `client.thesauris` | Manage thesauri/vocabularies |
| Thesauri from DataFrame | `client.thesauri_from_df` | Add thesauri values from a DataFrame |
| Settings | `client.settings` | System settings and languages |
| Search | `client.search` | Search entities with filters |
| CSV | `client.csv` | CSV import operations |
| Relationships | `client.relationships` | Create entity relationships |
| Exports | `client.exports` | Export entities to DataFrame |

---

## API Reference

### Entities

```python
from uwazi_api.domain.entity import Entity

# Get entities
entity = client.entities.get_one(shared_id="id", language="en")
entity = client.entities.get_by_id(entity_id="internal_id")
entities = client.entities.get(start_from=0, batch_size=100, template_name="tpl", language="en", published=False)
entities = client.entities.get_shared_ids(template="tpl", batch_size=100, unpublished=True)

# Search
entities = client.entities.search_by_text(
    search_term="query", template_name="tpl", start_from=0, batch_size=100, language="en"
)

# Search with filters
from uwazi_api.domain.search_filters import SearchFilters, DateRange, SelectFilter

filters = SearchFilters()
filters.add("date_property", DateRange(from_=date(2026, 1, 1), to=None))
filters.add("select_property", SelectFilter(values=["value1", "value2"]))

entities = client.entities.search_by_filter(
    filters=filters, template_name="tpl", start_from=0, batch_size=100, language="en", published=False
)

# Create/Update
shared_id = client.entities.upload(entity=entity, language="en")
shared_id = client.entities.update_partially(entity=entity, language="en")

# Upload entity with files
# Build a list of files to attach. The `fieldname` decides how Uwazi classifies each file:
#   - FileFieldname.FILE       → primary document (what the entity is about)
#   - FileFieldname.DOCUMENT   → primary document (alternative name)
#   - FileFieldname.ATTACHMENT → supporting file (attachment)
# `content` is raw bytes, `content_type` any FileType MIME constant (FileType.PDF, .ODT, ...).
# `filename` is preserved intact (the `field[index]`/`originalname` convention keeps full names).
from uwazi_api.domain.entity_file_upload import EntityFileUpload
from uwazi_api.domain.file_fieldname import FileFieldname
from uwazi_api.domain.FileType import FileType

with open("document.pdf", "rb") as f:
    pdf_bytes = f.read()

files = [
    EntityFileUpload(
        fieldname=FileFieldname.FILE,  # → primary document
        filename="document.pdf",
        content=pdf_bytes,
        content_type=FileType.PDF,
    ),
    EntityFileUpload(
        fieldname=FileFieldname.ATTACHMENT,  # → supporting file
        filename="supporting.pdf",
        content=pdf_bytes,
        content_type=FileType.PDF,
    ),
]

# Create an entity and attach a primary document + supporting file in one request
shared_id = client.entities.upload(entity=entity, language="en", files=files)

# `update_partially` accepts files too:
shared_id = client.entities.update_partially(entity=entity, language="en", files=files)

# Bulk operations
responses = client.entities.create_or_update_entities_from_dataframe(df=df, language="en", template="template_name")
client.entities.publish_entities(shared_ids=["id1", "id2"])
client.entities.delete_entities(shared_ids=["id1", "id2"])
client.entities.delete_empty_template(shared_id="id")

# DataFrame export
df = client.entities.search_by_filter_to_dataframe(filters=filters, template_name="tpl", language="en", batch_size=100)
```

### Files

```python
# Download
pdf_bytes = client.files.get_document(shared_id="id", language="en")
pdf_bytes = client.files.get_document_by_file_name(file_name="doc.pdf")
client.files.save_document_to_path(shared_id="id", languages=["en"], path="/path/to/save")

# Upload
client.files.upload_file(pdf_file_path="/path/to/file.pdf", share_id="entity_id", language="en", title="Document Title")

# Upload from bytes
from uwazi_api.domain.FileType import FileType

with open("document.pdf", "rb") as f:
    client.files.upload_document_from_bytes(file_bytes=f.read(), shared_id="entity_id", language="en", title="document.pdf")

# Upload other file types
with open("document.odt", "rb") as f:
    client.files.upload_file_from_bytes(
        file_bytes=f.read(), shared_id="entity_id", language="en", title="document.odt", file_type=FileType.ODT
    )

# Images
client.files.upload_image(image_binary=image_bytes, title="image.jpg", entity_shared_id="entity_id", language="en")

# Delete
client.files.delete_file(file_id="file_id")
```

### Templates

```python
# Get templates
templates = client.templates.get()
template = client.templates.get_by_name(template_name="Template Name")
template = client.templates.get_by_id(template_id="id")

# Resolve template (accepts name or ID)
template_id = client.templates.resolve_template_id("Template Name or ID")

# Find property in template (pass template name or ID)
prop = client.templates.find_property(template_name_or_id="template_name_or_id", prop_name="property_name")

# Create/Update
client.templates.set(language="en", template=template)

# Delete template
client.templates.delete_empty_template(template_id="template_id")

# Clear cache
client.templates.clear_cache()
```

### Thesauri

```python
# Get thesauri
thesauri = client.thesauris.get(language='en')

# Add values
client.thesauris.add_value(
    thesauri_name='Thesaurus Name',
    thesauri_id='thesaurus_id',
    thesauri_values=['New Value 1', 'New Value 2'],
    language='en'
)

# Clear cache
client.thesauris.clear_cache(language='en')


### Thesauri from DataFrame

Automatically add new thesauri values from a DataFrame by matching columns to template properties:

```python
import pandas as pd

df = pd.DataFrame({
    'country': ['Malawi', 'Zambia', 'Mozambique'],
    'city': ['Lilongwe', 'Lusaka', 'Maputo'],
})

# Adds "Malawi", "Zambia", "Mozambique" to the thesaurus linked to the
# "country" property, and "Lilongwe", "Lusaka", "Maputo" to the thesaurus
# linked to the "city" property in the given template.
client.thesauri_from_df.execute(df=df, template_name='Template Name', language='en')
```

Existing values are preserved — only new, unseen values are added.

### Settings

```python
settings = client.settings.get()
languages = client.settings.get_languages()  # Returns list of language codes
```

### Search

The search service provides the same methods as `client.entities` for search operations:

```python
# Text search
entities = client.search.search_by_text(...)

# Filtered search
entities = client.search.search_by_filter(...)

# To DataFrame
df = client.search.search_by_filter_to_dataframe(...)

# Get entities (same as entities.get)
entities = client.search.get(...)

# Get shared IDs
ids = client.search.get_shared_ids(...)
```

### CSV

```python
import pandas as pd

df = pd.DataFrame({"title": ["Entity 1", "Entity 2"], "property1": ["value1", "value2"]})

# Upload DataFrame
client.csv.upload_dataframe(df=df, template_name="template_name")

# Upload and get shared ID
shared_id = client.csv.upload_dataframe_and_get_shared_id(df=df, template_name="template_name")
```

### Relationships

```python
from uwazi_api.domain.reference import Reference
from uwazi_api.domain.selection_rectangle import SelectionRectangle

reference = Reference(
    text="Reference text",
    selection_rectangles=[SelectionRectangle(top=172.94, left=335.66, width=155.34, height=17.62, page="1")],
)

client.relationships.create(
    file_entity_shared_id="source_entity_id",
    file_id="file_id",
    reference=reference,
    to_entity_shared_id="target_entity_id",
    relationship_type_id="relationship_type_id",
    language="en",
)
```

### Exports

```python
# Export entities to DataFrame
df = client.exports.to_dataframe(start_from=0, batch_size=100, template_name="template_name", language="en", published=False)
```

### Relationship Properties in DataFrames

When working with **relationship** properties in DataFrames, the format differs from other property types.

#### Receiving DataFrame (Export)

Relationship properties are exported with both the entity name and sharedId:

```python
# Single relationship
# "Entity Name (id:abc123)"

# Multiple relationships
# "Entity 1 (id:abc123)|Entity 2 (id:def456)"

# Example DataFrame output:
df = client.exports.to_dataframe(template_name="template_name")
# | title        | related_entities                          |
# |--------------|-------------------------------------------|
# | My Entity    | Target Entity (id:abc123)|Other (id:xyz) |
```

#### Uploading DataFrame

When uploading a DataFrame, relationship properties can be provided in multiple formats:

```python
import pandas as pd

df = pd.DataFrame(
    {
        "title": ["Entity with Relationship"],
        # Format 1: Using "name (id:sharedId)" format
        "related_entities": ["Target Entity (id:abc123)"],
        # Multiple relationships with new format
        "related_entities": ["Entity A (id:abc123)|Entity B (id:def456)"],
        # Format 2: Using just sharedId (works both ways)
        "related_entities": ["abc123"],
        # Multiple with just sharedIds
        "related_entities": ["abc123|def456"],
        # Format 3: Mixed (some with name, some without)
        "related_entities": ["Target Entity (id:abc123)|def456"],
    }
)

# Upload
responses = client.entities.create_or_update_entities_from_dataframe(df, language="en", template="template_name")
```

The upload parser automatically extracts:
- The sharedId from `name (id:sharedId)` format
- Raw sharedIds from `sharedId` or `sharedId|sharedId` formats
- Strips extra whitespace from `sharedId | sharedId` format

### Create or Update Behavior

The `create_or_update_entities_from_dataframe` method automatically determines whether to **create** or **update** based on the presence of the `sharedId` column in the DataFrame:

```python
import pandas as pd

# CREATE: sharedId column is NOT present or is empty
df_create = pd.DataFrame(
    {
        "title": ["New Entity 1", "New Entity 2"],
        "template": ["template_name", "template_name"],
    }
)
responses = client.entities.create_or_update_entities_from_dataframe(df_create, language="en", template="template_name")

# UPDATE: sharedId column IS present with values
df_update = pd.DataFrame(
    {
        "sharedId": ["existing_id_1", "existing_id_2"],
        "title": ["Updated Title 1", "Updated Title 2"],
    }
)
responses = client.entities.create_or_update_entities_from_dataframe(df_update, language="en", template="template_name")

# MIXED: Some rows have sharedId (update), some don't (create)
df_mixed = pd.DataFrame(
    {
        "sharedId": ["existing_id", None, None],
        "title": ["Updated", "New Entity 1", "New Entity 2"],
        "template": [None, "template_name", "template_name"],
    }
)
responses = client.entities.create_or_update_entities_from_dataframe(df_mixed, language="en", template="template_name")
```

**Logic:**
- If `sharedId` column exists in the DataFrame and has a value → **UPDATE** existing entity
- If `sharedId` column is NOT present or is empty/NaN → **CREATE** new entity

**Important:** The `template` column is required for creating new entities but is ignored when updating (existing template is preserved).

The `template` parameter (passed as function argument) is used to resolve property type mappings for proper DataFrame column-to-entity property conversion. Pass the template name or ID. This parameter is optional but recommended for accurate property type handling.

## Data Models

All responses use Pydantic models for type safety and validation.

### Entity

```python
class Entity(BaseModel):
    id: str | None  # Internal ID
    shared_id: str | None  # Shared ID across translations
    title: str | None
    template: str | None
    language: str | None
    published: bool | None
    creation_date: Any | None
    edit_date: Any | None
    documents: list[Document]
    attachments: list[Attachment]
    metadata: dict[str, Any]
```

### Template

```python
class Template(BaseModel):
    id: str
    name: str
    properties: list[PropertySchema]
    common_properties: list[PropertySchema]  # Defaults to: title, creationDate, editDate
```

By default, templates include three common properties:
- **title** (text) - The entity title
- **creationDate** (date) - Date the entity was created
- **editDate** (date) - Date the entity was last modified

### Property Types

Available property types: `text`, `date`, `select`, `numeric`, `daterange`, `multidate`, `link`, `image`, `multidaterange`, `markdown`, `media`, `generatedid`, `multiselect`, `geolocation`, `relationship`, `preview`, `nested`

Note: `preview` is a template-only property that tells Uwazi to render the entity's primary document (the file the entity is about) as an image at the top of the entity view — Uwazi auto-generates it from the file itself. It never carries an entity-side value.

Note: `nested` is a template-only parent group that gathers a repeatable sub-set of other properties under one parent key. The parent itself never carries an entity-side value — only its child properties do.

### Thesauri

```python
class Thesauri(BaseModel):
    id: str
    name: str
    values: list[ThesauriValue]


class ThesauriValue(BaseModel):
    label: str
    id: str
```

---

## Configuration

### Environment Variables

Create a `.env` file in your working directory (only needed for authenticated instances):

```
UWAZI_USER=your-account
UWAZI_PASSWORD=your-password
UWAZI_URL=http://localhost:3000
```

### Authentication

Authentication is handled automatically when `user` and `password` are provided. The client logs in via `/api/login` and stores the session cookie for subsequent requests.

There is **no default account**: passing an empty username or password raises before any request is made, so a missing credential can never turn into a login attempt against an instance that still ships default credentials.

For **public instances**, no credentials are needed — simply use `UwaziClient.public(url)` or `UwaziClient(url=url)`. Public endpoints like search work without authentication, while write operations will return a 401 error.

---

## Error Handling

The library defines custom exceptions:

- `AuthenticationError` - Login failed
- `EntityNotFoundError` - Entity not found
- `UploadError` - Upload failed
- `SearchError` - Search failed
- `TemplateNotFoundError` - Template not found
- `DomainError` - Base exception for all domain errors

---

## Architecture

The library follows Clean Architecture:

- **domain/** - Pydantic models and exceptions
- **ports/** - Abstract interfaces
- **adapters/** - HTTP client implementation with retry logic
- **use_cases/** - Business logic, repositories, and services

---

## Development

```bash
# Create the venv and install the project + dev group
uv sync

# Run tests
uv run pytest

# Format code
ruff format

# Lint
ruff check .
```

---

## License

MIT
