# AGENTS.md

## Workflow

- **Delegate to agents when possible.** Use subagents for independent, parallelizable, or well-scoped exploration/implementation tasks to keep the main context focused.
- **Prefer built-in tools over shell scripts.** Use `read`/`edit`/`write`/`glob`/`grep` for file inspection and changes; reserve `shell` for commands that actually require execution (tests, git, build, docker, runtime checks). Avoid ad-hoc Python/sed scripts when a built-in tool can do the job.

## Dev Commands

```bash
# Setup
cp .env.example .env
# Edit .env: set MEM_NEO4J_PASSWORD and NEO_PASS, and the MEM_LLM_URL /
# MEM_EMBEDDER_URL endpoints (external LAN Ollama by default; local fallback
# in docker-compose.ollama.yml)

# Infra (must run first: Qdrant, Neo4j, mem-mcp)
docker compose up -d
# Optional local Ollama container only when not using the external server:
# docker compose -f docker-compose.ollama.yml up -d
# Pull the configured models into whichever Ollama the .env points at
# (nomic-embed-text, granite3.3:2b, and the judgement/live models).

# Local dev (infra must be running)
source .venv/bin/activate
python mem-mcp/server.py
```

## Code Quality

After completing any code changes:
1. Run `python -m py_compile <file.py>` to verify syntax
2. If successful, commit and push to git
3. If running in Docker, rebuild and restart: `docker compose up -d --build mem-mcp` (or pull + rebuild on the target machine)
4. **Docker runs on this instance** (the stack is up via `docker compose`): after code changes you may rebuild and restart the app with `docker compose up -d --build mem-mcp`. Do not access the databases directly outside the running app, and do not push to git unless asked.

### Focused Tests

The dependency-light regression suites cover matching, scope, auth, sharing, doc trees and more; **the full per-suite account lives in [`docs/focused-tests.md`](docs/focused-tests.md)**. Run them with:

```bash
cd mem-mcp
python3 -m unittest -v tests.test_matching_regressions tests.test_embedding_reliability tests.test_chunking tests.test_cypher_safety tests.test_backup_compression tests.test_people_extraction tests.test_graph_scope tests.test_mobile_layout tests.test_llm_reliability tests.test_llm_harness tests.test_env_wiring tests.test_status_monitor tests.test_sessions tests.test_auth_guard tests.test_google_auth tests.test_registration tests.test_vault_migration tests.test_sharing tests.test_share_endpoints tests.test_sharing_readpaths tests.test_live_notes tests.test_live_transcript tests.test_skill_catalogue tests.test_briefing tests.test_roster tests.test_model_bench tests.test_decision_log tests.test_timeline tests.test_asr_corrections tests.test_docs_trees tests.test_prompts tests.test_dashboard_theme tests.test_dashboard_ia tests.test_dashboard_split tests.test_dashboard_history
```

Run `git -c core.whitespace=cr-at-eol,-blank-at-eof diff --check` after documentation or code edits (the `cr-at-eol` avoids false positives on the CRLF files, and `-blank-at-eof` allows the prompt files under `templates/prompts/` that deliberately end with a blank line to reproduce a prompt ending in a newline). The suites use pure helpers and fake callbacks so they do not require Neo4j, Qdrant, or Ollama, and none imports a DB driver.

**A test of a helper is not a test of its call site.** Whenever a bug is a wrong call rather than a wrong function, pin the call. See [`docs/focused-tests.md`](docs/focused-tests.md).

### Image Build

The three backing-service images are pinned to exact tags — `qdrant/qdrant:v1.19.1` and `neo4j:5.26.0` in `docker-compose.yml`, and `ollama/ollama:0.40.22` in the optional `docker-compose.ollama.yml`. An unpinned upgrade can silently move the Ollama embed route or Qdrant's snapshot API; `backup.py` depends on Qdrant's snapshot create/download/upload API, so an unpinned major bump could make a savepoint unrestorable rather than fail visibly. When bumping, change the tag deliberately and expect to re-run the backup round trip.

`mem-mcp/Dockerfile` pins `# syntax=docker/dockerfile:1` and installs Python deps with `RUN --mount=type=cache,target=/root/.cache/pip`. Do not reintroduce `--no-cache-dir` — it disables the BuildKit cache mount, so every source-only rebuild re-downloads PyPI. `mem-mcp/.dockerignore` keeps `__pycache__`, `logs/`, and `backup/` out of the build context, since `COPY . .` would otherwise ship them into the image.

## Task Tracking

Two files at the repo root, and the split is the point:

- **`tasks.md`** holds **open work only** — the task, its acceptance criteria and
  any decisions already made. It is read at the start of a session to find what
  to do next, so it must stay short enough to read in full.
- **`task_history.md`** holds **completed work**, newest first, each entry naming
  the commit that shipped it.

**When a task is finished, move it — do not tick the boxes and leave it in
place.** A `tasks.md` full of ticked boxes is indistinguishable at a glance from
a list of open items, and it grows until nobody reads it. The move is part of
"done": write the completion entry (what shipped, the commit, the one thing a
future reader would otherwise rediscover the hard way) into `task_history.md`,
then delete the section from `tasks.md`. A task that is partly done stays in
`tasks.md` with its remaining boxes unticked and an explicit `in progress` note.

## Architecture

| Component | Port | Notes |
|-----------|------|-------|
| App | 8086 (Docker), 8080 (internal) | Unified: GUI `/gui`, MCP `/mcp`, REST `/api/*` |
| Qdrant | 6333 | Internal only, not exposed to host |
| Neo4j | 7687 | Internal only |
| Ollama | 11434 | External LAN server per `.env`; optional local fallback in `docker-compose.ollama.yml` |
| nginx | /mem-mcp | Proxy mount point (must include in all URL configs) |

**Source layout** (`mem-mcp/`): app modules live in `src/mem_mcp/` grouped by
role -- `core/` (common, matching_utils, chunking, scoped_ids, sessions, audit,
mcp_logging, status_monitor), `domain/` (memory, the `*_manager` modules,
migrate_client_context, sharing, skill_catalogue), `api/` (gui -- the
composition root -- auth, deps, middleware, routes_* (memories, diary, clients,
registers, graph, sharing, admin, backup, live), mcp_tools, mcp_skills,
google_auth, live_manager (the facade over live_storage, live_corrections,
live_jobs and live_pipeline), live_notes, asr_corrections, backup).
Tests live in `tests/` (run dotted, `tests.test_*`, from `mem-mcp/`) and dev/ops
scripts in `scripts/` (model_bench, reindex_*, search_*, migrate_vault_user).
`server.py` stays at the package root as a shim: it puts the three src subdirs
on `sys.path` so bare imports keep working -- a new entry point must do the
same (or imports become package-relative throughout). Put new modules in their
group's subdir; `templates/` (including the prompt prose under
`templates/prompts/`) and `skills/` stay at the package root.

The dashboard front end is an entry template, `templates/dashboard.html`: it
includes `partials/*.html`, links `dashboard.css` and loads the ordered classic
scripts in `js/` (`core.js` first; they share one global scope, no ES modules).
The shell is one navigation DOM for two layouts -- a desktop sidebar and, on a
phone, a topbar plus a bottom bar whose More button opens that same sidebar as a
drawer -- with a light/dark theme applied before paint and toggled from two
buttons, and the single status widget mounted in the sidebar footer. Browser
history covers main tab switches and content selections as well as followed
record links (namespaced `#record/...`, `#client/...`, `#context/...`,
`#live/...`, `#tab/...` hashes with the shared 22-key snapshot); pushes are
muted during restore/boot, composite actions push once, and filter/search
changes never push. The memories and diary filter sidebars collapse filters
only, never `#memories-list`/`#diary-dates-list`, and the client scope panel
fills its height and splits 50/50 with a rendered brief via `has-brief`. Four
suites pin it: `tests.test_dashboard_split` the structure (load order, headers,
`DASHBOARD_ASSETS`) and the wiring guards (every inline handler names a
declared function; every queried id is in the markup, created by a script, or
a documented runtime injector), `tests.test_dashboard_theme` the token blocks
and the theme runtime, `tests.test_dashboard_ia` the shell's information
architecture, and `tests.test_dashboard_history` tab/selection history and
restore. `tests.test_mobile_layout` keeps the phone-layout invariants,
including the merged filter sidebars and scope-panel fill.

## Document Map

AGENTS.md keeps only cross-cutting rules. Topic detail lives in `docs/`; each stub below names the subdocument and what it covers:

| Subdocument | Covers |
|---|---|
| [`docs/authentication.md`](docs/authentication.md) | the two auth gates, bearer ladder, Basic verification, `x-vault-user` stamp, CORS/docs disabling; sessions (server-side, middleware order, absolute expiry), access keys (PSK hashing, `mvk_` prefix, single-return plaintext) |
| [`docs/sharing.md`](docs/sharing.md) | sharing flag, SQLite-only truth, the single visibility rule, widen-then-filter read paths, grant UI withholding, audit trail, sharing test guards |
| [`docs/critical-config.md`](docs/critical-config.md) | every `MEM_*` knob and why (GPU reservation + CPU overlay, context sizing, model role split and measured bars, timeouts, caches, admin surface, registration/SMTP/sharing/Google knobs) |
| [`docs/scope-reclassification.md`](docs/scope-reclassification.md) | startup consistency order; scope classifier reliability (evidence snapshot, `context_named_in_text` guard, `scopeManual`, stamped-null discipline, JSON client list, whole-item windowing) |
| [`docs/backup-and-restore.md`](docs/backup-and-restore.md) | savepoint format/ordering, gzip snapshot traps, fingerprint skip, maintenance lock (incl. the vault-move exception) |
| [`docs/chunking-embeddings-and-llm.md`](docs/chunking-embeddings-and-llm.md) | long-record chunking, embedding retry/truncation/logging rules, query-rewrite cache, LLM chat reliability (timeouts, degenerate-answer guard) |
| [`docs/llm-harness.md`](docs/llm-harness.md) | the generic LLM conversation harness (prefix rule, conversation id, tool loop) |
| [`docs/server-status-widget.md`](docs/server-status-widget.md) | one SSE poller, wall-clock-free fingerprint, processor labels, CPU-fallback warnings, unload via `keep_alive: 0`, the single sidebar-footer mount |
| [`docs/gotchas.md`](docs/gotchas.md) | env-wiring, middleware order, credential parsing, substring-guard and Cypher traps, Python 3.11/3.14 annotation and CRLF hazards, JS validation, mobile layout traps |
| [`docs/search.md`](docs/search.md) | matching/merge safety, `score` vs `confidence` vs `evidence`, scope-priority ranking (never filtering), narrowing filters (dates/people remove) |
| [`docs/focused-tests.md`](docs/focused-tests.md) | per-suite accounts |
| [`docs/features.md`](docs/features.md) | feature contracts |
| [`docs/live-notes.md`](docs/live-notes.md) | live transcription |
| [`docs/asr-corrections.md`](docs/asr-corrections.md) | mishear corrections |
| [`docs/vault-migration.md`](docs/vault-migration.md) | vault moves |
| [`docs/tiny-model-tests.md`](docs/tiny-model-tests.md) | measured model evaluations |

When a rule is topic-specific, write it in its subdocument and keep only the cross-cutting part here.

## Nginx Config

**IMPORTANT**: Update `nginx_snippet.conf` before deploying. Three locations:

- `/mem-mcp/mcp/` → MCP (**authenticated by the app**, see Authentication below)
- `/mem-mcp/api/live/stream/` → live transcription audio (**WebSocket upgrade**;
  nginx drops the hop-by-hop `Upgrade`/`Connection` headers without it — see
  Live Notes → "The reverse proxy must forward the Upgrade headers")
- `/mem-mcp/` → GUI/API (session auth via app, cookie passthrough)

**Do not re-add `auth_basic` to the MCP location.** nginx can only check a
username and password against a file on the host, so it rejects an access-key
PSK before the request is ever forwarded. The app authenticates MCP requests in
`McpAuthGuard` (`mem-mcp/src/mem_mcp/api/gui.py`), which accepts an **access key and nothing else** —
not a session cookie, not `Basic`. Re-adding `auth_basic` silently breaks PSK
support with nothing in the logs to say so.

The MCP location must not set `Remote-User`: with `auth_basic` absent nothing
sets `$remote_user`, and a stale header is worse than none because
`extract_user_from_headers` trusts it (see Authentication).

## Authentication

Two gates, different credentials: `/mcp` accepts **`Authorization: Bearer mvk_…` and nothing else**; `/gui` + `/api/*` accept session cookie → verified `Basic` → `Bearer`; `/api/auth/*` is the unauthenticated allow-list. Both gates resolve bearers through the one `resolve_bearer_token` ladder (no Google rung). Hard rules: never re-add `auth_basic` to the MCP location; `_user` must not parse headers (proxy identity headers authenticate nothing); strip `x-vault-user` inbound at `VaultSessionMiddleware` (lowercased compare). Full account: [`docs/authentication.md`](docs/authentication.md) — gate table, `Basic`-verification history, `_request_path`/`root_path` trap, CORS-from-`BASE_URL`, docs-endpoint disabling.

## Sessions & Access Keys

`mem-mcp/src/mem_mcp/core/sessions.py` is stdlib-only by design (importable and callable with no web framework/DB). Hard rules: `VaultSessionMiddleware` is raw ASGI and registered **after** both gates (final order CORS → session → `log_gui_requests` → `auth_guard` → routes, asserted at boot); sessions are server-side with absolute (non-sliding) expiry, persisted when they have *data* not a *user* (pre-auth OAuth state), expiry enforced on read; `session["pass"]` raises at every layer; login clears the session first. Access keys: SHA-256 hash + 10-char prefix stored, plaintext returned exactly once by `POST /api/psks`, `mvk_` prefix required before any DB lookup, revoked rows stay listed. Full account: [`docs/authentication.md`](docs/authentication.md) — sessions section.

## Project / Context Sharing

`MEM_SHARING_ENABLED=0` by default and stays off until an operator enables it (flag off → every share route 404s, read paths byte-identical). One client/context to one other user, read-only or read-write; no whole-vault sharing, no transitive re-share. **SQLite (`audit.db`) is the only source of truth — no Neo4j mirror.** The visibility rule is stated once (`_shared_record_visible`): any one of `FOR_CLIENT`, `IN_CONTEXT`, or a `RELEVANT_TO` target granted. Read paths widen then filter per row; a grant never widens to the owner's other records; `audit.db` rides in every savepoint. Full account: [`docs/sharing.md`](docs/sharing.md) — visibility rule, panel owner resolution, link-badge filtering, read-only UI withholding, write/audit rules, sharing test guards.

## Critical Config

The knob list itself lives in `.env.example` (and must reach the compose `environment:` block — an unwired knob does not exist; `tests.test_env_wiring` derives the set and fails on drift). Hard rules kept here: local Ollama is the optional `docker-compose.ollama.yml` (not the base stack); its GPU reservation lives there, and CPU-only local Ollama hosts use the `!reset` overlay `docker-compose.cpu.yml` + `MEM_GPU_EXPECTED=0`; the four chat roles split across two models — do not collapse; **`MEM_EMBEDDER_MODEL` must stay an embedding model** (`nomic-embed-text`), pointing it at a chat model silently invalidates every Qdrant vector. **LLM requests carry no `num_ctx` and no client-side sampling preset**: the serving server owns the context window per model, and sampling is inherited from the model's recommended settings (Ollama GGUF `general.sampling.*` via `/api/show`, Strata `/props` `default_generation_settings`), then the local server directive fallback/table when a card is silent (`granite3.3:2b` 0.2), unless an explicit knob/caller option or retry overrides it. Routing follows the same directives: tiny Granite for <=2K closed-label schema-validated calls, small Gemma for short fast context, large Qwen4 for >8K/exact/restructure/multi-turn/tool use/irreversible actions, escalating one tier up on validation failure — see `docs/critical-config.md`. Measured model evaluations: [`docs/tiny-model-tests.md`](docs/tiny-model-tests.md). Full account: [`docs/critical-config.md`](docs/critical-config.md) — every knob and why, current model assignments, `OLLAMA_CONTEXT_LENGTH` sizing, GPU/`cuInit` diagnosis, VRAM pinning, model-role measurements, timeouts, admin surface, registration/SMTP/sharing/Google requirements.

## Diary Consistency & Auto-Fix

Boot lifespan order: `migrate_client_context()` → `llm_backfill_scope()` → `run_consistency_checks()` → `run_diary_consistency_checks()` → `fix_diary_entries()` → `sync_orphans()`. A count mismatch at steps 1–2 is step 4's work list, not data loss (same mismatch every boot = step 4 failing). Encapsulation: diary persistence/consistency in `mem-mcp/src/mem_mcp/domain/diary_manager.py`, facts in `mem-mcp/src/mem_mcp/domain/fact_manager.py`. Full step list, guards and the count-mismatch reading: [`docs/scope-reclassification.md`](docs/scope-reclassification.md), first section.

## Scope Reclassification Reliability

Hard rules: capture the evidence snapshot **before** clearing links (`_capture_scope_snapshot`); a project the item never names is dropped in code (`context_named_in_text`), never by prompt prose; the classifier reads the whole item via `text_windows()` (never a prefix slice — a stamped verdict is permanent); `ok=False` (LLM/parse failure) is never stamped, a hallucinated name is stamped as a real null; `scopeManual` (bulk reclassify skips) is cleared **before** scope links on the single-item path, and every read coalesces it (`coalesce(n.scopeManual, false)`); reclassify is scope-only — it must not extract participants; a list in a MATCH property map matches nothing (id test is `IN`). Full account: [`docs/scope-reclassification.md`](docs/scope-reclassification.md) — evidence rules, header handling, JSON client list, marker ordering, windowing, prompt sentences pinned by tests.

## Backup & Restore

Savepoints are vault-wide directories (`manifest.json`, `neo4j.jsonl.gz`, gzipped Qdrant snapshots). Hard rules: **Qdrant snapshot first, Neo4j export second**; restore decides gzip by filename suffix and rebuilds the upload name as `<collection>.snapshot`; relationships resolve by business key, never `elementId`; temporal properties are type-tagged; `audit.db` is copied into every savepoint; the fingerprint skip applies to the scheduled loop only and an unreadable fingerprint never matches. Maintenance lock is per-user in-process (`claim_maintenance`); the scheduled backup defers while any user holds it; `mem-mcp/scripts/migrate_vault_user.py` is the one lock-free rewrite. Full account: [`docs/backup-and-restore.md`](docs/backup-and-restore.md) — scheduler, retention, renderer purity, lock semantics.

## Moving a Vault Between Users

`mem-mcp/scripts/migrate_vault_user.py` hands everything belonging to one vault user to another. It is a **dry run unless `--apply`** is passed. **Take a savepoint first.** Hard rules: client/context ids are derived in **`mem-mcp/src/mem_mcp/core/scoped_ids.py`** — do not re-inline the `uuid5`; Qdrant is written first and its scope retarget goes before the re-own; the run ends with a verification pass and **exits non-zero if it is not clean**; no vault names belong in this repository. The full account (four stores, refusal conditions, pagination, id remaps, the seven dirty conditions) is in [`docs/vault-migration.md`](docs/vault-migration.md).

## Long Records & Chunking

`mem-mcp/src/mem_mcp/core/chunking.py` (dependency-light) splits long records into vector points: chunk 0 keeps the record id, 1..N-1 get deterministic `chunk_point_id()`s; every chunk carries the full payload, only chunk 0 carries `text`/`content`; `parent_of(point_id, payload)` is the only correct record-id derivation; updates delete the old family before upserting; scope is a property of the record, not the point (manual scope changes and client/context deletes fan out through `_scope_targets()`). Convert existing records with `mem-mcp/scripts/reindex_chunks.py` (dry-run first); startup re-chunking is automatic and bounded. Full account: [`docs/chunking-embeddings-and-llm.md`](docs/chunking-embeddings-and-llm.md), first section.

## Embedding Reliability

`get_embedding()` (`mem-mcp/src/mem_mcp/core/common.py`) is the single choke point: legacy route `/api/embeddings` first, then `/api/embed`; retry only recoverable statuses; an over-long input is a shrunk-and-resent deterministic failure, never a transient; truncation keeps head+tail inside the budget and the cache key stays the original text; final failure is a `RuntimeError` naming model, reason and the `ollama pull` fix. Log levels are contractual (attempts DEBUG, too-long WARNING, failure single ERROR). Every write path embeds+upserts to Qdrant **before** Neo4j — never call `get_embedding()` directly there; route through `_upsert_fact_points`/`_upsert_diary_points`. Tests lift the shipping functions (`tests.test_embedding_reliability`). Full account: [`docs/chunking-embeddings-and-llm.md`](docs/chunking-embeddings-and-llm.md), embedding section.

## Query Rewrite Cache

Cache the **rewrite**, not the results (results change with the vault). Only a real LLM answer is cached — heuristic fallback and exceptions are not; both cache exits return copies; `TTLCache` expires on read with an injectable clock; `ttl<=0`/`max_entries<=0` makes it inert, never unbounded. Full account: [`docs/chunking-embeddings-and-llm.md`](docs/chunking-embeddings-and-llm.md), query-cache section.

## LLM Chat Reliability

`get_llm_response()` (`mem-mcp/src/mem_mcp/core/common.py`) is the single chat choke point: read budget is its own knob (`MEM_LLM_TIMEOUT` 300 background / `MEM_SEARCH_LLM_TIMEOUT` 45 search rewrite), connect timeout short and independent; every failure logs at ERROR (model, prompt size, elapsed, knob) and raises `RuntimeError`; caller `options=` win over the `temperature 0.0` default; an empty answer is **logged, never raised**. Degenerate decodes (empty / repeated-token / repeat-abort 500) go through `get_extraction_response` with exactly one retry at stronger sampling, on both extraction hops (`_bind_people_llm` included) — see `docs/live-notes.md` for the live-rewrite sampling rule. A 503 must log its reason (`_service_unavailable`/`_conflict`); a single-item-reclassify 503 is usually a lock collision, not a failure. Full account: [`docs/chunking-embeddings-and-llm.md`](docs/chunking-embeddings-and-llm.md), LLM section.

## Server Status Widget

One process-wide poller (`status_monitor.broadcast_loop`), SSE to subscribers, stored snapshot for `GET /api/status`. Hard rules: the change fingerprint **excludes wall-clock fields** (`checked`/`expiresAt` in `VOLATILE_SNAPSHOT_KEYS`; countdown is client-side); only *resident* models get a processor label (recomputed from size/VRAM — `/api/ps` has no processor field); CPU-fallback warnings name the model and the `cuInit`/`device lost` log lines, gated by `MEM_GPU_EXPECTED` (split and cold models excluded); unload is `keep_alive: 0` after validating the name against the live snapshot; subscriber queues bounded to one; one widget only, mounted in the sidebar footer host (`#status-widget-host`, `flex: 0 0 auto; margin-top: auto`) and never re-added to a page rail, queried by class rather than a per-rail id. Full account: [`docs/server-status-widget.md`](docs/server-status-widget.md).

## Gotchas

The incident catalogue lives in [`docs/gotchas.md`](docs/gotchas.md): env-wiring (a knob not in compose `environment:` does not exist), middleware-order/CORS traps, decoded-vs-verified credentials, substring guards and `assertIn` traps (pin the property/call site, AST-walk instead), Python 3.11-vs-3.14 annotation hazard (`from __future__ import annotations`), CRLF round-trip hazards, Cypher cross-products and local-parse limits, dashboard JS/mobile-layout traps. Qdrant is not host-accessible (app only); collection `ea_memories` is hardcoded; LLM timeouts are long — don't timeout-hunt.

## Matching, Deduplication & Merge Safety

`mem-mcp/src/mem_mcp/core/matching_utils.py` (dependency-light) holds matching/scope/merge-validation/duplicate-scoring helpers. Duplicate candidates filter by compatible scope; fuzzy evidence blends with vector similarity and cannot override a weak vector alone; clusters need a threshold-qualified core member. LLMs adjudicate bounded candidate sets and return validated IDs — they never select arbitrary nodes or mutate storage. `merge_facts` resolves every target for the user first; the master records `pendingQdrantDeletes` and `sync_orphans()` retries/clears it — keep that recovery path intact (merge is cross-store, not transactional). Full account: [`docs/search.md`](docs/search.md), first section.

## Search Scoring & Confidence

Three independent numbers per result — never confuse them: `score` ranks only (never threshold it); `confidence` is what `top_p` filters on; `evidence` labels identity strength; `scopeStrength` measures fit to the requested client/project and **must never be folded into `confidence`**. `top_p` gates with a weak-tail escape hatch; conflicting first names are vetoes, not deductions; `people_match_allowed` is the MENTIONS trust boundary. When a query scores wrong and the log can't explain it, run `mem-mcp/scripts/search_diagnostics.py`/`search_batch_test.py`/`search_report.py` (dev tools, not request path). Full account: [`docs/search.md`](docs/search.md), scoring section.

## Scope-Priority Search

`client`/`context` **prioritise and never exclude** in `search_facts`/`diary_search_entries` — out-of-scope records rank lower, they still come back (a design rule, not a knob). Resolution is pure (`plan_search_scope`: self-declared parenthetical abbreviation first, then the evidence ladder; context resolved only against the resolved client's own projects); tiers `assigned > relevant > inferred`, context worth double, floor deliberately non-zero; the context signal comes from record text; `RELEVANT_TO` is read explicitly per search. The opposite vocabulary: `after`/`before`/`person` **remove** records (window widens the fetch ×8; fact dates are read from Neo4j, diary dates from payload; `person` resolves through `people_match_allowed`). Full account: [`docs/search.md`](docs/search.md) — scope section incl. "Narrowing filters: dates and people are not scope".

## Features

Feature contracts live in [`docs/features.md`](docs/features.md): Access Keys & Sessions, Google sign-in, Registration, Build Graph Mode, Link Management, Dashboard Shell & Theme, Client Panel Navigation, Diary Screen Layout, Diary Metadata Without the Body, Write-Scope Matching, Diary Search, Markdown Editor, Open Commitments, Meeting-Prep Brief, Stakeholder Roster, Dashboard Deduplication, Backup & Restore, Skills System, Diary Keyword Extraction, People Candidate Resolution, Diary People Extraction. Read the relevant subsection there before changing that feature; this file keeps only cross-cutting rules.

## Live Notes

Live notes turn microphone audio into a reconstructed continuous transcript and one growing, enriched note per session (raw `:TranscriptionSegment` rows are Neo4j-only evidence, never embedded and never rewritten by reconstruction; reconstructed blocks live on `:Transcription`; the note is an ordinary `Fact` in category `Notes`; `REFERENCES` edges are one-way). Hard rules: **audio wins by default** — no LLM/embedding call may run while a recording socket is open (`LivePriorityGate`); `MEM_LIVE_BACKGROUND_SUMMARIZE=1` permits continuous **transcript reconstruction** while recording (a debounced, coalesced background job that yields between windows, no live/ASR model unload), **not note updates**; **no note updates run while recording** (automatic or manual Update now/Rebuild) — the transition to `paused` (Pause or Stop) triggers a server-side reconstruct-then-incremental-note pipeline in both modes, and flag off defers reconstruction to pause before the note; **the live stream is owned by the browser session that opened it** (claim persists while paused until the socket closes), so another browser can view but cannot start, pause, resume, stop, edit or delete that recording; raw ASR slices within 1s separation update the same raw segment in place (`live_segment_updated`); the old reconstructed block stays processed, only the added raw suffix (`pendingText`, measured from `reconstructedSourceText`) is appended in light gray until reconstruction replaces the block (`reconstructedSegmentIds`), and a segment changed mid-LLM still commits its processed snapshot but stays dirty so only the new suffix remains pending; background reconstruction is re-armed on the open segment at least every 10s; reconstructed speech is faithful continuous speech, not a summary (grammar corrected, punctuation and paragraph breaks encouraged for new thoughts, light text styling/cleanup removes spoken-language artefacts such as fillers and false starts, context-obvious ASR mishearings corrected, spoken self-corrections/editing instructions applied, original language preserved, no invented content); raw segment `reconstructedRevision` `0`/absent is the dirty marker (never compare it to the transcription revision), and block `notedRevision != modifiedRevision` selects incremental note input; **continuation history is bounded and invalidated** on note/scope/model/user/rebuild/delete/overflow changes, with the newest `EXISTING NOTE` authoritative over earlier turns; the note template is model-selected via the built-in `load_note_template` tool (fixed catalog: `general`, `todo_list`, `presentation_prep`) and stored on `:Transcription.noteTemplate` (reused on rebuild/windows; fallback `general`); templates control structure only and must not invent facts; all live state is SSE-only (`live_segment_added`, `live_transcript_updated`, `live_transcript_job`, `live_note_updated`, `live_note_job`, gate events; no `/status` polling); the browser `AudioContext` must be created **before any await** or the recorder runs silent; a pause ends the stream with silence -> `MSG_FLUSH` -> await `stats` ack -> close, in that order; pulled test models and running jobs must not be torn down mid-run. Files: `mem-mcp/src/mem_mcp/api/live_notes.py` (stdlib-only), `api/live_transcript.py` (dependency-light), `api/live_manager.py` (facade), `api/live_storage.py`, `api/live_corrections.py`, `api/live_jobs.py`, `api/live_pipeline.py`, `api/gui.py`, `mem-mcp/templates/dashboard.html`, `templates/live-worklet.js`; tests in `tests.test_live_notes` and `tests.test_live_transcript`. The full account is in [`docs/live-notes.md`](docs/live-notes.md).

## ASR Mishear Corrections

A correction is `wrong phrase -> right phrase`, scoped to one client (`:TermCorrection` nodes). The engine is `mem-mcp/src/mem_mcp/api/asr_corrections.py` (stdlib-only: case-insensitive, word boundaries, longest trigger first, one non-overlapping pass that never chains, right side verbatim). It runs **inbound** inside `db_save_diary`/`db_update_diary` and scoped facts (`db_add_memory`/`db_update_memory`) before anything derives from the text; the retroactive sweep is preview (writes nothing) then apply (segments patched in place, records through their ordinary updates). The panel markup lives at body level, outside every `.page`. Routes: `GET`/`POST /api/live/corrections`, `PATCH`/`DELETE /api/live/corrections/{id}`, `POST .../preview`, `POST .../apply`. The full account is in [`docs/asr-corrections.md`](docs/asr-corrections.md).
