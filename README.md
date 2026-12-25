# Memory MCP — Memory Vault

A self-hosted MCP (Model Context Protocol) server that gives AI agents a **persistent memory layer** using vector embeddings and a Knowledge Graph. Includes an advanced editable web dashboard with relationship tracking, a client/project scoping model, and an admin surface for the operations that act on the whole vault rather than one account.

## Architecture

```
mem-mcp/
├── server.py              # Entry point – unified FastAPI server (Port 8080)
├── memory.py              # Facade: re-exports from common, fact_manager, diary_manager, client_manager
├── common.py              # Config, DB clients (Qdrant, Neo4j, Ollama), helpers
├── asr_corrections.py      # Stdlib-only: per-client ASR mishear corrections, on save and retroactively
├── fact_manager.py        # Fact CRUD, search, dedup, graph operations
├── diary_manager.py       # Diary CRUD, search, keyword extraction, consistency
├── client_manager.py      # Client/Context nodes, scope inference, status management
├── timeline_manager.py    # One engagement's story: meetings, decisions, closed commitments, facts
├── roster_manager.py      # Stakeholder roster: People facts, their mentions, last-seen
├── brief_manager.py       # Assembles a brief's material, then has the model polish it
├── brief_jobs.py          # The brief as a background job: registry, SSE phases, audio gate
├── migrate_client_context.py  # One-time migration: Client/Project facts → Client/Context nodes
├── mcp_tools.py           # FastMCP tool definitions
├── mcp_skills.py          # MCP prompts and resource definitions for skills
├── skill_catalogue.py     # Stdlib-only: reads skills/, front matter, fallback descriptions
├── mcp_logging.py         # MCP tool call logging/monitoring
├── call_context.py        # The in-process user bridge for MCP tool calls (ContextVar)
├── gui.py                 # FastAPI web app: REST API, Landing Page, and Dashboard
├── auth.py                # Credentials, the bearer ladder, auth routes and the MCP guard
├── deps.py                # Request-scoped identity helpers shared by gui.py and the route modules
├── middleware.py          # The HTTP middleware chain, installed in one explicit order
├── routes_memories.py     # Memory, duplicate-cluster and category routes
├── routes_diary.py        # Diary routes: entries, mentions, people candidates, scope and search
├── routes_clients.py      # Client and context routes: CRUD, roster, brief and timeline
├── routes_graph.py        # Knowledge-graph routes: graph view, neighbours, focus, connections, insights
├── routes_sharing.py      # Share links, grants, the audit feed and the share landing page
├── routes_admin.py        # Admin, settings, maintenance, status, events and skills routes
├── routes_backup.py       # Backup and restore routes: savepoints, run, restore, status
├── routes_live.py         # Live note routes: transcriptions, segments, corrections, languages, WebSocket proxy
├── chat_manager.py        # Chat with your data: presets, read-only tool registry, job loop, routes
├── matching_utils.py      # Dependency-light matching, merge, prompt and date parsing helpers
├── roster.py              # Stdlib-only: role parsing, staleness, roster Markdown
├── timeline.py            # Stdlib-only: the merge, month grouping and ordering rules
├── deliverables.py        # Stdlib-only: kind inference, status markers, register ordering
├── briefing.py            # Stdlib-only: the meeting-prep brief's layout rules
├── chunking.py            # Splitting a long record into several vectors, and searching them
├── llm_harness.py         # The generic LLM conversation harness: seeded messages, tool loop, invariable prefix
├── prompts.py             # The shipped prompt prose (templates/prompts/), read through one loader
├── scoped_ids.py          # The one place client/context ids are derived (uuid5)
├── sessions.py            # Stdlib-only: sessions, access keys, credential store, registration
├── sharing.py             # Stdlib-only: the visibility/permission policy for a grant
├── audit.py               # Share links, grants and the access trail, in their own audit.db
├── backup.py              # Savepoints: Qdrant snapshot + graph export, and restore
├── status_monitor.py      # Ollama status snapshot, change fingerprint, SSE subscribers
├── live_notes.py          # Stdlib-only: live-note prompts, budgets, pause tail, audio gate
├── live_transcript.py     # Dependency-light: transcript reconstruction prompt, parser, renderer, note adapter
├── live_manager.py        # Facade re-exporting the live storage, corrections, jobs and pipeline surface
├── live_jobs.py           # Job machinery: registries, locks, lifecycle, scheduling
├── live_storage.py        # Live notes Neo4j persistence: transcriptions, segments, blocks, note links
├── live_corrections.py    # Live notes correction rules: CRUD, client rules, preview/apply, change summaries
├── live_pipeline.py       # LLM orchestration: transcript reconstruction and note generation jobs
├── google_auth.py         # OAuth 2.0 authorization-code client over stdlib urllib
├── migrate_vault_user.py  # CLI: hand one user's whole vault to another
├── reindex_chunks.py      # CLI: backfill chunking for existing long records
├── reindex_diary_keywords.py  # CLI: backfill keyword extraction for existing diary entries
├── model_bench.py         # CLI: run every chat model against every app role's real prompt
├── search_diagnostics.py  # CLI: trace one query through Neo4j, Qdrant and the merge, to a jsonl log
├── search_batch_test.py   # CLI: run a fixed query suite and print a pass/fail summary table
├── search_report.py       # CLI: render that jsonl log as a markdown report
├── test_*.py              # 37 dependency-light regression suites (see Testing)
├── skills/                # Markdown skill workflows, loaded at request time
├── templates/             # Landing page, the split dashboard (entry template, css, partials/, js/), chat and live frontends, prompt files
├── requirements.txt
├── Dockerfile
└── .dockerignore
```

## Features

- **Semantic Memory** — Store and search facts by vector similarity using Qdrant.
- **Knowledge Graph** — Facts are linked in Neo4j, enabling relationship tracking and graph traversal.
- **Advanced Metadata** — Facts support rich JSON metadata (tags, source, confidence, etc.).
- **Knowledge Patterns** — Automatically identifies recurring themes and associations via graph analysis.
- **Diary** — Narrative entries with Markdown support, LLM-powered keyword extraction, and vector similarity search.
- **Live Notes** — Point a microphone at a meeting and get a reconstructed continuous transcript plus one growing, enriched note out of it. Audio is transcribed through `asr-mcp`; raw ASR batch segments are kept in Neo4j as editable evidence (never embedded, never rewritten by reconstruction), while background reconstruction turns them into faithful speaker-paragraph speech streamed to the open panel over SSE (`live_transcript_updated` / `live_transcript_job`). Every transition to **Pause** (including Stop) triggers a server-side reconstruct-then-incremental-note pass in the background, folding the new speech into the same `Fact` in category `Notes`, so the note is an ordinary fact — searchable, visible in Memories and Graph, and in every savepoint — and no note update runs while recording (Update now/Rebuild are disabled and refused). Notes are about the meeting's topic: small talk and side conversations are dropped, and the facts a note cites are replaced on each pass so early over-linking can be corrected. By default a hard audio gate keeps every LLM and embedding call off the GPU while a recording socket is open; the startup option `MEM_LIVE_BACKGROUND_SUMMARIZE=1` permits continuous transcript reconstruction while recording continues (debounced, coalesced, and keeping both live and ASR models resident), while the note still updates only on pause. Each committed note snapshot is pushed over SSE (`live_note_updated`), reusing Ollama's prompt cache through bounded continuation history. A pause sends real silence then a flush frame — in that order, because a bare close loses the last utterance. A level meter beside the recording state shows whether audio is actually flowing, computed from the same block that was sent: a recorder that is open but silent is otherwise indistinguishable from a quiet room.
- **Smart Search** — LLM query rewriting (see `MEM_EXTRACT_MODEL`) decomposes natural language into keyword phrases; multi-query expansion merges results from multiple vector searches.
- **Memory Deduplication** — Scope-aware multi-signal similarity clustering (vector, name, alias, email) with weighted fuzzy evidence, core-member filtering, and a guided merge workflow.
- **Model Benchmark** — `model_bench.py` runs every installed chat model against every app role's *real* prompt shape — read from the same shipped prompt files the app loads, and lifted out of the source with `ast` only for the one sentence that stays a literal in `matching_utils`, so a moved prompt fails loudly instead of silently measuring a stale copy — and reports what a human needs to compare them. It scores only what is objective (JSON validity, name recall, retention, filter echo, degenerate decode) and prints the raw answers for the judgement a regex cannot make. Each model is sent the sampling its own model card specifies, because a harness that pins temperature 0 measures itself rather than a model tuned for 0.7. This is the repeatable version of the hand-measured comparisons behind the four-roles-across-two-models split.
- **LLM-Assisted Resolution** — LLMs review bounded People and duplicate candidates with diary, scope, metadata, and record context; returned IDs are validated before use.
- **Recoverable Merges** — Neo4j/Qdrant merge cleanup records pending Qdrant deletions and retries them through startup orphan reconciliation when a store is temporarily unavailable.
- **Dashboard Deduplication** — The Service → Maintenance sub-tab scans scope-compatible clusters, lets you select the records to merge, generates an editable consolidated draft with the LLM, and requires confirmation before merging.
- **Split Chat Model Roles** — High-volume extraction — diary keywords, people names, search-query rewriting — runs on `MEM_EXTRACT_MODEL`; the judgement calls, scope classification and merge drafts, run on `MEM_SCOPE_MODEL` and `MEM_MERGE_MODEL`. See [Chat models](#chat-models) for why the split is not a preference.
- **Skills System** — Pluggable skill workflows loaded from Markdown files, no restart needed. `find_skills` returns each skill's **name, description and path** (from its front matter, falling back to the first heading), so an agent can tell what a skill does before loading it; every skill is also addressable as a `skill://` resource, derived from the directory rather than hand-registered. The shipped set splits into write workflows (`process-transcription`, `process-directory`, `memory-deduplication`, `meeting-prep`) and read workflows (`search-and-recall`, `vault-orientation` for a first session in an unfamiliar vault, `client-context-hygiene` for auditing which records are filed where and what must not be "fixed" from an agent session, and `weekly-review` for the cross-client page that answers "where are we across everything?"). The Setup page's **Available Skills & Workflows** card lists the same catalogue through `GET /api/skills`, so the workflows an MCP client is offered are visible to a human before anything is loaded.
- **Unified Web UI** — A modern, proxy-aware dashboard to manage memories, view diary history, and explore insights.
- **Record Link Navigation History** — Following a linked fact or diary mention from a fact or diary entry pushes `#record/fact/<id>` / `#record/diary/<id>` browser history with a view snapshot, and main tab switches, fact/diary selections (including repeated selections), client/project selections, live transcription selections and live/Service sub-tabs push `#tab/...`, `#record/...`, `#client/...`, `#context/...` and `#live/...` entries using the shared 22-key snapshot. Back/Forward restores the tab, selection, search, category, letter and scope filters instead of leaving `/gui`. Deep links resolve on load; restores/boot are muted, composite actions push once, and menus/action links stay outside history.
- **Filter sidebars & brief split** — Memories categories and A–Z share one collapsible filter sidebar whose collapse hides filters only, leaving search, sort and the list visible; diary has one sidebar holding the collapsible calendar above the searchable entry list, so collapse hides the calendar only. The client scope panel fills the remaining screen height, and when a brief is rendered the brief and tabs/panes split that space 50/50 stacked. On mobile the sidebars stay bounded — the diary sidebar scrolls internally (`.memories-sidebar` is clipped at `40vh`) — and the client detail scrolls as one page.
- **Multi-user Isolation** — Secure per-user vaults, resolved from a verified dashboard session, a password-checked `Basic` credential, or an access key. Nothing else names a user.
- **Project/Context Sharing** — Hand one client or one project to another signed-in user, read-only or read-write, with a revocable link token (`MEM_SHARING_ENABLED`, off by default). A grantee sees their own vault plus the records under what was shared with them — including records that only *mention* it — and never the owner's other clients, sibling projects, or the owner's scope names. A write through a grant keeps the record in the owner's vault and stamps who actually changed it, and every grant decision lands in an audit trail an owner can read. Off by default, and with the flag off every share route answers 404 and every read path is byte-identical to its pre-sharing shape.
- **Client & Context Scoping** — Facts and diary entries can be scoped to a Client (e.g. "Deutsche Bank") and a Context within it (e.g. "SAP Implementation") via `FOR_CLIENT` / `IN_CONTEXT` graph links.
- **Scope-Priority Search** — An explicit `client`/`context` **prioritises** results (sort key `(scopeStrength, score, confidence)`) but **never excludes** them. A record filed under another client, or under none, still comes back — ranked lower. That is what makes it work with two people called John at the same bank: asked for one project, the right one comes first and the other is still findable.
- **Scope Inference** — When no explicit client is passed, search infers the client from the query text.
- **Time- and Person-Bounded Search** — `search_facts` and `diary_search_entries` also take `after` / `before` / `person`, and these **narrow** where scope only ranks: a record outside the window is a wrong answer, not a lower-ranked one. A window widens the fetch before filtering, so a narrow range cannot read as "nothing recorded"; `person` resolves through the same confidence gate that guards automatic `MENTIONS` links, and a name that resolves to nothing filters literally rather than matching the nearest stranger. An explicit range beats date phrasing in the query — the rewriter is told not to invent one.
- **Inactive Client & Context Handling** — Clients untouched for 90 days are auto-deprioritized (−0.15 score, never hidden). Status can be manually pinned via `PUT /api/clients/{id}` or the Clients-tab toggle; pinned clients are never auto-changed. Similarly, projects (contexts) can be toggled active/inactive, applying the same search ranking penalty unless explicitly requested.
- **Clients & Projects Tab** — The client list with activate/deactivate, rename, delete, and the projects nested under each client. An active client / project filter is stated on the tab bar itself and clearable in one click, so the scope you are looking at does not depend on remembering that the default reads "All clients". Each client and project panel answers six questions through a segmented switcher — the count of each is in its pill, so nothing has to be opened to be counted:
  - **Overview** — the **📋 Brief** button (a one-page meeting-prep brief assembled from what is already recorded: where the engagement stands, what is open, recent meetings, and what is known; it renders the plain brief *before* calling the model, so a model failure costs polish rather than the document) and the facts and diary entries filed under the scope. This is the default.
  - **Timeline (N)** — the engagement's date-ordered narrative, with decisions nested under the meeting that took them.
  - **Actions (N)** — the commitments filed against that engagement.
  - **Decisions (N)** — what was decided, by whom, and what replaced it.
  - **Roster (N)** — who is in the room, what they do, when you last spoke to them, and how many open commitments they own.
  - **Deliverables (N)** — the artifacts the client received, and in what state.
  An empty register says what to write to fill it (`## Actions`, `## Decisions`, `## Deliverables`) rather than rendering a blank tab.
- **Open Commitments** — Every meeting produces promises, and they used to die in a Markdown bullet. `## Actions` and `## Open Questions` are now parsed into `:ActionItem` nodes on every diary save and edit — deterministically, with no model call, because the one field that must be exact is the date. Each item carries an owner, an optional due date, and a status (`open` / `done` / `dropped`); a re-save reconciles rather than appends and never reopens something a human marked done. A record with no action section closes nothing, so re-saving minutes under a different heading cannot empty the register. The **✅ Actions** tab lists open commitments in a table, filtered by the global client filter.
- **Decision Log** — `## Decisions` was prose, and prose is where "why did we choose X, and who signed off?" goes to be forgotten. Decision bullets are parsed into `:Decision` nodes on every diary save and edit, each carrying a decider, a date, a status and a link back to the record that stated it. Supersession is **explicit, never inferred**: a decision becomes `superseded` only from a sentence a human wrote (`(superseded by: …)`) or an explicit click, because a decision that quietly stops being followed is worse than one that was never logged — the log then says something false. Superseded rows stay in the list, struck through, so the history stays readable; `withdrawn` is revivable when the bullet returns, while `superseded` and `reversed` never silently reopen. A decision's date defaults to the record's own date, never the wall clock.
- **Engagement Timeline** — “Where did this get to?” is the question you ask before handing an engagement to a colleague. The timeline merges four streams that already exist — the meetings (with their participants and the decisions taken in them), the decisions themselves, the commitments that closed, and the records that were added — into one date-ordered narrative grouped by month, newest first. A decision is not repeated as its own row when the meeting that produced it is in the same view; it is nested under the meeting, and only promoted to a top-level row when that meeting is not visible, because a decision with no readable origin still has to be readable. Nothing is inferred and nothing is written: scope comes from the `FOR_CLIENT` / `IN_CONTEXT` edges (never a `clientId` property, which is a Qdrant key and answers `None` for every node), and a shared engagement shows its meetings and records while saying plainly that the owner's decision log and commitments are not included — an empty list there would read as “this engagement has no decisions”, which is false.
- **Deliverables Register** — A consultant is paid for artifacts, and until this existed the only trace of one was `original_file` in a diary entry's metadata: a filename that cannot say what the artifact was, whether it was sent, or which engagement it belonged to. A `## Deliverables` section is now parsed into `:Deliverable` nodes on every diary save and edit, each with a name, a kind (`assessment` / `roadmap` / `deck` / `report` / `other`, inferred from the name), a status (`draft` / `in-review` / `sent` / `approved`) and the entry it came from. Three rules make the register trustworthy: the status is **read** from a marker somebody wrote, never inferred, because "was this sent" is a fact about the world; a re-save never resets a status a human set; and **silence never un-ships an artifact** — unlike a commitment, a deck that was delivered was delivered, so extraction only adds and updates. Each client and project panel lists its own artifacts newest first, and the diary entry carries a badge back to what it produced.
- **Stakeholder Roster** — People are `:Fact` rows in category `People`, and the people extractor already links them from diary entries, so "last seen" is a read of edges that already exist — no roster table, no migration. Both scope halves are read (a person scoped directly, or reachable only through a meeting that mentioned them), because a roster that reads one half is short *and* looks complete. A role is read from the fact body, never inferred; a person nobody has written about has no date at all rather than an invented one, and sorts first.
- **Setup Tab** — MCP connection details and **Access Keys** (revocable `Bearer mvk_…` credentials for MCP clients), plus your live browser sessions.
- **Admin-Only Service Tab** — Operations that act on the whole vault or the whole server rather than on one account live here, behind `MEM_ADMIN_USER`, in five sub-tabs:
  - **Users** — every account from all three credential stores (registered signups, Google-linked vaults, and the operator's `htpasswd` file) with enable/disable and an irreversible delete. Also shows whether signup is currently on, read-only.
  - **Models** — what Ollama holds in memory, and the controls to unload it. On a shared GPU card two resident chat models evict each other, so unloading the one you are not using is the cheapest way to stop paying the cold-load cost.
  - **Backup** — savepoints: what the scheduler keeps, a back-up-now button and restore.
  - **Maintenance** — scope reclassification, deduplication, and a consistency check plus a repair pass over the graph and the vector index.
  - **Audit** — the audit log of shared targets: every grant decision on this vault's clients and projects, newest readable first.
- **Consistency Management** — The graph and the vector index are two stores holding the same records. A read-only check reports every place they disagree, and a repair fixes what has an automatic fix: filling in missing diary titles and timestamps, deleting vector points with no record behind them, re-embedding records with no vector, and pruning links that cross between vaults. Both used to run only at boot and only to the log.
- **Persistent Sessions** — Login survives a server restart and a container rebuild; sessions live in SQLite on a bind-mounted volume rather than in the cookie, and the plaintext password is no longer stored.
- **Daily Backups & Restore** — An in-process scheduler writes a vault-wide savepoint (graph + both vector collections) each night, keeps the last `MEM_BACKUP_KEEP`, and Service → Backup can take one immediately or restore any of them.
- **Long-Record Chunking** — A fact or diary entry that runs past the embedding budget is indexed as several vectors, so a query about a detail in the middle of a 40k-char transcription can still find the record. Search collapses a chunk family back to one result and returns the full text.
- **Lazy-Loaded Lists** — Memories and diary sidebar render in batches of 50 with infinite scroll; calendar has a 📅 jump-to-today button.

## Ports & Access

The server is **unified** on port **8080** (mapped to **8086** in Docker).

| Component | Path | Description |
*   **Landing Page** | `/` | Onboarding, MCP setup instructions, and auto-detected credentials.
*   **Web Dashboard** | `/gui` | The main interactive dashboard (Memories, Diary, Graph, Clients, Projects, Setup, and a Service tab only for the configured admin).
*   **MCP Endpoint** | `/mcp` | The Model Context Protocol entry point for AI clients.
*   **REST API** | `/api/*` | Backend endpoints used by the GUI.

## Authentication

Two gates check credentials, and they do not accept the same ones:

| Credential | Where it is verified | Use it for |
|---|---|---|
| Dashboard session cookie | Issued by `POST /api/auth/login`, against the registered-account table then `htpasswd` | Browsing the dashboard and `/api/*` from a browser |
| `Authorization: Basic <base64 user:pass>` | `auth_guard`, against the same store: `credentials` first, `htpasswd` only for accounts the app does not own | Scripted calls to `/api/*` |
| `Authorization: Bearer mvk_…` | `McpAuthGuard`, against the access-key store | **All MCP clients** — the only thing `/mcp` accepts |
| Google sign-in (OAuth redirect) | `GET /api/auth/google/start` → `…/callback` | Signing in from the browser; ends in the same session cookie |

MCP requests are authenticated **by the application**, not by nginx. This is a
change from earlier versions, where nginx's `auth_basic` on the `/mem-mcp/mcp`
location was the only check and the app trusted whatever it was handed.

The MCP endpoint takes only a **per-call access key**. It refuses a session
cookie, a `Basic` header and a Google sign-in, and that is deliberate:
a cookie is a credential the browser replays on its own and cannot be scoped to
one device, and Basic is the account password, which also unlocks `/api/*` and
cannot be revoked for one lost laptop without changing it for everyone. So an MCP
client that used to send a username and password needs a key instead. Your
dashboard login is unaffected; it authenticates `/gui` and `/api/*` exactly as
before, and signing in with Google is a browser flow that ends in the same
session cookie.

**Access keys** are created in **Setup → Access Keys**. A key is shown exactly
once, at creation: only a SHA-256 hash is stored, so it cannot be displayed
again or recovered. Revoking one takes effect immediately, with no file to edit
and no restart. Give each device its own key so a lost laptop is one revoked key
rather than a changed password.

```bash
# Setup → Access Keys → create one, then:
claude mcp add --transport http memory-vault https://<your-host>/mem-mcp/mcp \
  --header "Authorization: Bearer mvk_..."
```

**Sessions** are stored server-side (SQLite) rather than inside the cookie, so
they survive a container rebuild: the cookie carries only an opaque random id
and the record lives in `MEM_SESSION_DIR`, which compose bind-mounts to
`./mem-mcp-data/sessions`. A session is valid for 30 days from creation (not
sliding) and can be ended by logging out. The session no longer stores your
password — that is what the access key replaced.

### Google sign-in

Sign in from the front door: the landing page's **Continue with Google** button
runs a normal **OAuth 2.0 authorization-code redirect**. Set `GOOGLE_CLIENT_ID` and
`GOOGLE_CLIENT_SECRET` in `.env` (both are required — the secret is what makes the
code redemption confidential), register `{BASE_URL}/api/auth/google/callback` as the
callback in Google Cloud, and the button appears.

A first-time Google account needs no setup at all: the app creates the vault,
keyed on the email address Google reports, and signs you in. A returning account
resolves to the same vault. No paste box, no token, no Setup section.

### Registration

Self-service sign-up is **off unless you turn it on**: set
`MEM_REGISTRATION_ENABLED=1` and restart. With it off the signup card is not
rendered and the routes answer 404, so nothing is exposed by upgrading. Each
method has its own further requirement, so turning the flag on is not the same as
having a usable form:

- **Email and password** — a **username**, an address and a password of at least
  10 characters. Needs an SMTP server (`MEM_SMTP_HOST`, `MEM_SMTP_USER`,
  `MEM_SMTP_PASSWORD`, `MEM_SMTP_FROM`, and `MEM_SMTP_STARTTLS`); with SMTP
  unconfigured the form is **not shown at all**, because a form whose only job is
  to send a confirmation mail would take an address and then refuse to use it.
- **Continue with Google** — needs `GOOGLE_CLIENT_ID` *and*
  `GOOGLE_CLIENT_SECRET`, as above.

**Your username is the account name**, and every account gets its own vault —
accounts share only the server, nothing in the data. A Google sign-in is named
after the address Google reports, since there is no username to choose.

**The address is verified by a confirmation link**, so the account cannot sign in
until it is clicked. **There is no password reset** and no address change; the
landing page says so, because a user who does not know that will eventually rely
on "reset it with that address".

Registered passwords are stored as **scrypt hashes in the app's own SQLite
database**, not in `htpasswd`, which stays read-only. Existing htpasswd accounts
are therefore completely unaffected, and an account registered here cannot
overwrite one that already exists — a name or address already known is refused.

The signup route is rate-limited per client address (10 attempts / 10 minutes).
That is in-process, so a deployment behind more than one worker wants a limit in
the proxy as well.

`/mcp` is **unchanged** by this: it still accepts only an access key, never a
session cookie. Signing up gives you a dashboard, not an MCP credential.

### Proxy header trust

**The GUI, the REST API and `/mcp` all require a verified credential.** A
dashboard session, a `Basic` password checked against the app's credential store
or its `htpasswd`, or an access key. Nothing else names a user.

The one exception is `/api/auth/*` — login, logout, signup, email confirmation
and the two Google OAuth routes — which is unauthenticated *by design*, because
it is where you exchange a credential for a session. That is also why those
routes carry their own rate limiter rather than inheriting one: with the
registration flag off, that limiter is the only thing between a script and the
signup route.

In particular, `Authorization: Basic` is *verified*. It used to be decoded and
its username trusted without ever checking the password, which meant
`base64(alice:anything)` authenticated as alice and reached every route,
including the vault-wide restore endpoint. If you have a script that was relying
on a wrong password working, it will now get a `401`.

The proxy identity headers (`Remote-User`, `X-Remote-User`, `X-User`,
`X-Forwarded-User`) are **no longer a way to authenticate**. They were the
weakest link in the chain — a proxy that forwards a client-supplied `Remote-User`
lets anyone name any user — and the app now strips the requirement instead of
the risk: the header-reading resolver survives only on the `/mcp` path, where it
reads the app's own verified `X-Vault-User` stamp and nothing else. If you were
running an authenticating proxy in front of this app and relying on it to supply
identity, that no longer works; put it in front of `/mcp` and have it inject
`X-Vault-User` only if you have read the section above on why that header is
stripped on ingress.

`nginx_snippet.conf` sets none of these headers on either location — `$remote_user`
is empty now that `auth_basic` is gone — and the app stamps the verified
identity itself as `X-Vault-User` after stripping any inbound copy.

## MCP Tools (Advanced Suite)

| Tool | Description |
|---|---|
| `add_fact` | Store a new fact with optional category, rich metadata, and client/context scope (auto-created). |
| `search_facts` | Semantic search for facts with optional category and client/context **ranking**, plus `after` / `before` / `person` **narrowing**, and LLM query rewriting. |
| `list_clients` | List all clients with their contexts for the current user. |
| `create_client` | Explicitly create a new client (idempotent). |
| `link_facts` | Create semantic relationships (e.g., `WORKS_ON`) between two facts or diary entries. |
| `unlink_facts` | Remove a relationship between two facts or diary entries. |
| `get_fact_neighborhood`| Traverse the knowledge graph around a fact (context exploration). |
| `update_fact` | Partial updates to text, category, or metadata of existing facts. |
| `delete_fact` | Remove a fact from both vector and graph stores. |
| `list_categories` | List all distinct categories currently used in the vault. |
| `find_patterns` | Discover recurring themes and category clusters in the graph. |
| `find_duplicates` | Find potential duplicate entries using multi-signal similarity clustering. |
| `suggest_merge` | Analyze a cluster of duplicates and suggest a master record for merging. |
| `merge_facts` | Execute a merge: update master, move relationships, delete duplicates. |
| `diary_save_entry` | Create/update a narrative diary entry with automatic keyword extraction and optional client/context scope. |
| `diary_search_entries` | Semantic search across diary entries with keyword boosting and optional client/context scoping. |
| `list_diary_entries` | List diary entries within an optional time range. |
| `diary_delete_entry` | Delete a diary entry by ID. |
| `find_skills` | Scan the skills directory and list each skill's name, description and path. |
| `get_skill_workflow` | Retrieve the detailed Markdown workflow for a specific skill. |
| `list_action_items` | List commitments — what is owed, by whom, and by when. `client`/`context` here **filter** rather than rank. |
| `list_decisions` | The decision log for an engagement, newest first, including what each replaced. |
| `client_timeline` | One engagement's story, newest first and grouped by month: meetings, decisions, closed commitments and records added. |
| `stakeholder_roster` | Who is on this engagement, what their role is, and when each was last mentioned. |

## Quick Start (Docker)

1. **Configure secrets**: `cp .env.example .env` and set `MEM_NEO4J_PASSWORD`.
2. **Launch the base stack**: `docker compose up -d` starts Qdrant, Neo4j and `mem-mcp`. Ollama is not in the base file — production points `MEM_LLM_URL`/`MEM_EMBEDDER_URL` at an external server.
3. **Optional local Ollama fallback** (skip when using an external Ollama): start the base stack first (it creates `mem-mcp_memory-net`), then run `docker compose -f docker-compose.ollama.yml up -d`. On a CPU-only host use `docker compose -f docker-compose.ollama.yml -f docker-compose.cpu.yml up -d` and set `MEM_GPU_EXPECTED=0` in `.env`; that overlay needs Compose ≥ 2.24 (`!reset`) and costs roughly tens of times the latency of the GPU path.
4. **Verify local Ollama actually got the card** (GPU hosts using the local container): `docker exec ollama ls /dev/nvidia0` must succeed and `docker exec ollama ollama ps` must say `100% GPU`. `100% CPU` on a GPU host means the model loaded with no GPU layers; see "Critical Config" in `AGENTS.md`, because that has two causes and only one of them is a deploy mistake.
5. **Initialize the embedder**: `docker exec ollama ollama pull nomic-embed-text` for a local container, or pull `nomic-embed-text` on the external Ollama server.
6. **Initialize the chat models**: the four roles are split across two models, and
   the split is deliberate — see the model table below.
   ```bash
   docker exec ollama ollama pull hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest   # judgement: scope/query/merge
   docker exec ollama ollama pull granite3.3:2b                                      # extraction
   ```
   Other GPU sizes are covered in [Tiny-model recommendation](#tiny-model-recommendation-4gb--8gb--16gb--24gb-cards).
   `MEM_EXTRACT_MODEL` covers the high-volume extraction work (diary keywords,
   people names, search rewriting) and `LLM_QUERY_MODEL` / `MEM_SCOPE_MODEL` /
   `MEM_MERGE_MODEL` cover the judgement work. Do not collapse them onto one
   model: a scope verdict is stamped and never revisited, so a **null** there is
   recoverable and a **guess** is permanent, which is what decided the split. A
   2b model also completes fields rather than reasoning about them — it will
   confidently name a project the record never mentions. On a 4 GB card these
   two cannot both stay resident, so expect a cold load when a search follows a
   reclassify.
7. **After code changes**: rebuild the image with `docker compose up -d --build mem-mcp` (dependency downloads are cached by BuildKit, so this is fast after the first build)

Visit **http://localhost:8086/** for the interactive setup guide.

### Chat models

Four roles, split across two models. The split is not a preference — it is the
asymmetry between an error you can repeat and one you cannot.

| Role | Variable | `.env.example` | Job |
|---|---|---|---|
| Extraction | `MEM_EXTRACT_MODEL` | `granite3.3:2b` | Diary keywords, people names, search-query rewriting |
| Query | `LLM_QUERY_MODEL` | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` | Fallback when no model is given for a role |
| Scope | `MEM_SCOPE_MODEL` | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` | Classifying a record's client and project |
| Merge | `MEM_MERGE_MODEL` | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` | Dashboard merge-draft generation |

The **code defaults** are narrower: `LLM_QUERY_MODEL` falls back to
`qwen3.5:0.8b`, `MERGE_MODEL` to `gemma4:e2b`, and `EXTRACT_MODEL`/`SCOPE_MODEL`
to `LLM_QUERY_MODEL`. So a bare install with an empty `.env` gets one small
model for all four roles, and the split above is something `.env.example` opts
you into rather than something the app does by default.

That asymmetry is why the split exists. Extraction failures are recoverable —
re-running the extractor is cheap and overwrites the bad result. **A scope null
is not**: it is stamped with `scopeCheckedSig` and never revisited, so it is
permanent scope loss. Recoverable-versus-permanent, not speed, is what decided
it.

Two of these cannot stay resident on a 4 GB card at once, so a role change
evicts the other. That is the intended trade — the cheap high-volume role
reloads fast, the expensive one stays warm across a reclassify — but it means a
search immediately after a reclassify pays a load.

**`MEM_EMBEDDER_MODEL` is not one of these.** It must stay an embedding model
(`nomic-embed-text`). Pointing it at a chat model silently invalidates every
vector already in Qdrant, and nothing errors.

If your `.env` disagrees with `.env.example`, the `.env` is what is running —
the example is the recommendation, not the enforced default. In particular,
check that `MEM_SCOPE_MODEL` is the **reasoning** model. Putting it on
`granite3.3:2b` is not a speed-up: that model answers quickly and confidently,
and a scope verdict is stamped and never revisited, so every wrong one is
permanent.

### Tiny-model recommendation (4GB / 8GB / 16GB / 24GB cards)

The measured defaults are the same quality choices wherever they fit; larger
cards buy residency and headroom, not a different model. `nomic-embed-text`
stays the embedder on every card. Sizes below are the pulled tag sizes
(~weights); leave room for the KV cache, Ollama overhead, and ASR's ~1.25 GB
when transcription shares the card.

| Card | Extraction (`MEM_EXTRACT_MODEL`) | Judgement (`LLM_QUERY_MODEL`, `MEM_SCOPE_MODEL`, `MEM_MERGE_MODEL`) | Live (`MEM_LIVE_MODEL`) | Residency notes |
|---|---|---|---|---|
| **4 GB** | `granite3.3:2b` (1.55 GB) | `nemotron-3-nano:4b` (2.84 GB) | `granite3.3:2b` (inherits extraction; 1.55 GB) | QAT's 4.3 GB tag does not fit a 4 GB card; expect role switches to evict the other chat model (one resident at a time, cold-load on switch). `MEM_LIVE_MODEL` left unset defaults to extraction. |
| **8 GB** | `granite3.3:2b` (1.55 GB) | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` (4.34 GB) | `granite3.3:2b` (inherits extraction) | Extraction + QAT judgement + embedder fit together (~6.2 GB weights); leave live on extraction to preserve headroom. This is the `.env.example` split. |
| **16 GB** | `granite3.3:2b` (1.55 GB) | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` (4.34 GB) | `nemotron-3-nano:4b` (2.84 GB) | All three chat models + embedder + ASR fit resident (~10.3 GB); set `MEM_LIVE_MODEL=nemotron-3-nano:4b` for the best live-note quality. |
| **24 GB** | `granite3.3:2b` (1.55 GB) | `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` (4.34 GB) | `nemotron-3-nano:4b` (2.84 GB) | Same model set as 16 GB, resident concurrently with parallel requests and ASR. Larger tested candidates did not earn a swap (granite3.3:8b is slower with weaker fixed-sampling keywords; E4B QAT is slower with weaker/inconsistent merge; granite-4.2-3b has weak bind/merge). |

Why these defaults: `granite3.3:2b` is the fastest tested model and has the
best manual keyword/extraction results (it also stays 100% GPU on small
cards). Gemma-4 E2B QAT has the best manual merge score (4.70/4.80) with
strong scope and clean people extraction, so it is the judgement default
from 8 GB up. Nemotron-3-nano:4b is the only strong judgement/live model
that fits a 4 GB card, and it has the best measured live-note quality where
it can stay resident (16-24 GB). Q6_K Gemma variants (E2B and E4B) were
also tested in December 2026; neither earned a swap (E2B Q6 was heavier/slower
with lower vendor scope and bind; E4B Q6 was slower with a fixed-sampling
merge collapse). Larger 8B candidates `granite4.2:8b` and `Ministral-3-8B`
also failed to displace QAT in 2026-12-17 tests (slower; weaker manual
merge, and Ministral's bind/conflict handling was unstable). The next
follow-up `qwen3.5:9b`, `Falcon-H1-7B` and `rnj-1:8b` likewise did not
earn a swap; `rnj-1:8b` additionally failed every call in the Ollama
0.40.22 runner. Gemma-4 26B-A4B MoE was also tested: regular q4_K_M led
on scope/merge (16/15/10 scope fixed, 4.80 manual merge) but ran at only
~20-23 answer tok/s on the P40; the MTP build was only faster in fixed
mode. Regular is kept on the server for reference, no production swap.
Keep `MEM_EMBEDDER_MODEL` on `nomic-embed-text` regardless of card size.

## Testing

Run the focused dependency-light regression suite. Any `python` or `python3` on
`PATH` runs all thirty-seven of them, and none of them needs Neo4j, Qdrant or
Ollama:

```bash
cd mem-mcp
MEM_SESSION_DIR=/tmp/mem-vault-test-sessions python3 -m unittest -v \
  test_call_context test_chat \
  test_matching_regressions test_embedding_reliability test_chunking \
  test_cypher_safety test_backup_compression test_people_extraction \
  test_graph_scope test_mobile_layout test_llm_reliability test_llm_harness \
  test_env_wiring \
  test_status_monitor test_sessions test_auth_guard test_google_auth \
  test_registration test_vault_migration test_sharing test_share_endpoints \
  test_sharing_readpaths test_live_notes test_live_transcript test_skill_catalogue \
  test_briefing test_roster test_model_bench test_decision_log \
  test_timeline test_asr_corrections test_prompts test_docs_trees \
  test_dashboard_theme test_dashboard_ia test_dashboard_split test_dashboard_history
```

`MEM_SESSION_DIR` matters: without it the session and PSK tests write a
`sessions.db` into the source tree.

The suites cover scope-aware duplicate matching, weighted scoring,
bridge-cluster rejection, merge target ownership, merge mutation ordering,
People candidate resolution, scope-name and `Client:`-header resolution, LLM
prompt contracts, the prompt loader and its shipped files, the chunking split, embedding retry/fallback behaviour, the
Cypher written in each module, snapshot compression, the diary people/keyword
extraction windowing, graph scope and capping, the mobile stylesheet, LLM chat
timeouts and log content, the LLM conversation harness (prefix stability,
tool-round handling, retry reset), that every documented variable actually reaches the
container, the session and PSK stores, which credential each gate accepts, the
OAuth redirect flow, the registration routes, the vault-move planner, the
sharing policy and its read paths, the live-notes gate, pause tail and transcript reconstruction, skill
discovery and registration, the commitments register and its reconciliation,
the brief's rendering and its degrade-don't-raise contract, the stakeholder
roster's query shape, the dashboard shell/theme/wiring, the merged filter
sidebars and brief split, and browser Back/Forward for followed record links,
tab switches and content selections.

Most suites cannot import their subject — `gui.py`, `common.py` and
`backup.py` need FastAPI, httpx and the database drivers. Those suites lift the
real functions out of the source with `ast.get_source_segment` and run them
against stubs, so they test the shipping code rather than a copy. A growing set
(`sessions.py`, `matching_utils.py`, `prompts.py`, `google_auth.py`, `status_monitor.py`,
`skill_catalogue.py`, `briefing.py`, `roster.py`) is stdlib-only by design
precisely so it *can* be imported and called directly — the rules worth testing
are the ones with no database in them.

## Backups

The vault writes a **savepoint** every day and keeps the most recent
`MEM_BACKUP_KEEP` of them. Manage them from **Service → Backup**, which requires
the admin account.

- A savepoint holds the whole vault: the graph plus both vector collections. It
  lives in `mem-mcp-data/backup/` on the host (bind-mounted to `/app/backup`).
- **Back up now** takes an immediate one instead of waiting for the nightly slot.
- **Restore** replaces all current data with the selected savepoint. Take a fresh
  savepoint first if you have recent work you want to keep.
- Restoring a savepoint that did not finish is not possible — incomplete
  savepoints are listed as *Unusable*.
- Everything in a savepoint is gzipped — both the graph export and the two
  vector-collection snapshots. The vector snapshots compress well because a long
  record is stored as several vectors that share the same payload, so the raw
  file is mostly repetition. Savepoints taken before compression were added
  still restore normally.

Schedule and retention are controlled in `.env`:

| Variable | Default | Meaning |
|---|---|---|
| `MEM_BACKUP_ENABLED` | `1` | `0` disables the nightly run; manual backups still work |
| `MEM_BACKUP_HOUR` / `MEM_BACKUP_MINUTES` | `3` / `0` | Local server time of the nightly run |
| `MEM_BACKUP_KEEP` | `14` | How many completed savepoints to keep |
| `MEM_BACKUP_DIR` | `<dirname LOG_DIR>/backup` | Where savepoints are written |

Savepoints are copies, not a live mirror — if the host disk is lost, they are
lost with it. Copy `mem-mcp-data/backup/` off the machine if you need a
disaster-recovery copy.

## Administration

Operations that act on the **whole vault or the whole server** rather than on
one account are not gated on "whoever is logged in". A restore overwrites every
vault, a reclassify rewrites every client assignment, a backup snapshots both
collections and the graph, and unloading a model evicts it from a GPU other
people are paying a cold load for. So they require the one account named in:

```bash
MEM_ADMIN_USER=your-admin-username
```

Leave it **empty** and the Service tab is not rendered and no admin endpoint is
reachable — which is the right default for a shared vault. With it set, the
server decides (`ctx["IS_ADMIN"]` comes from the verified session, never from a
request parameter), so the tab is **not rendered for other users at all**, not
merely hidden: every handler behind it independently answers `403` to a
non-admin. Hiding the UI is the friendly half; the guard is the boundary.

### Service → Users

Every account is a row, drawn from **all three credential stores**, because a
user is three stores and the admin table is the only place they are seen
together:

| Store | How the account got there | Suspend | Delete |
|---|---|---|---|
| Registered signup | `POST /api/auth/register`, then the email link | ✅ | ✅ |
| Google sign-in | First sign-in creates the vault, keyed on the verified address | ❌ no password row | ✅ |
| Operator's `htpasswd` | Edited by hand on the host | ❌ | ❌ |

The two ❌ cases are different failures, and the UI names which is which:

- An **`htpasswd`** account is managed on the host. The file is mounted `:ro` on
  purpose, so a Disable here would close the password path and leave the
  `htpasswd` path still working — worse than saying plainly that nothing here
  can change it.
- A **Google-only** vault has no password to suspend. Delete still works, since
  it removes the identity link as well.

**Disable** suspends a *registered password* account: it cannot sign in, and its
vault stays exactly where it is. Enable puts it back. This is the reversible
option. A Google-only or `htpasswd` account has no `Disable` at all — there is
no password to suspend — and the row says which of the two reasons applies
rather than just showing no button.

**Delete is irreversible** and removes the account together with *every*
credential attached to it: the credentials row, the Google link, every access
key, and every browser session. It does **not** delete the records — the facts,
diary entries and clients stay in the graph and the vector store, because they
are keyed by `userId` and nothing here deletes by it. The response says so
(`vault_records_kept`), and the UI says so before it asks twice.

Deleting every credential rather than just the password is deliberate: `/mcp`
accepts **only** an access key, so removing the credentials row while leaving a
key behind would leave a client able to read a vault whose account no longer
exists. Two deletions are refused outright — the configured `MEM_ADMIN_USER` and
the account you are signed in as — because either would leave the deployment
with no admin at all.

The signup flag is shown **read-only**. `MEM_REGISTRATION_ENABLED` is read once at
startup, so a runtime toggle would be a second source disagreeing with the one
the landing page actually renders from.

### Service → Models

What Ollama currently holds in memory, updated live, with the controls to
unload it. Unloading is safe — the next request that needs the model reloads it, at a
cost of 9-20s (measured on the 4 GB card this ships against, not a constant in
the code). Unload validates the name against the live snapshot first,
because unloading a model Ollama has not loaded answers `200` and does nothing,
which would otherwise be an operation that reports success and changes nothing.

Every signed-in user can already see the resident models in the sidebar status
widget; this panel is the admin-only detail and the controls.

### Service → Backup

Backups and restores (see above): the scheduler's savepoints, a back-up-now
button and restore.

### Service → Maintenance

Scope reclassification, deduplication, and the consistency tools.

The consistency check is **read-only** and reports every place the graph and the
vector index disagree. Expect the count mismatches to be non-empty and expect
them to be *fixed by a repair rather than by a check*: the boot order runs the
checks before the reconcile step, so a mismatch means "the repair has this many
to fix", not "data is lost". The repair fills in missing diary titles and
timestamps, deletes vector points with no record behind them, re-embeds records
with no vector, and prunes links that cross between vaults. It takes the
maintenance lock, and it re-embeds records — so run the check first, and read it
before you press the button.

### Service → Audit

The sharing audit feed: who did what to which shared target, newest first. An
owner sees only the rows about their own shared targets; the admin reads
everything, because the Service tab owns the server rather than one vault.

## Embedding Reliability

Every fact and diary entry is embedded through a single choke point. Ollama is
flakier than the rest of the stack — a model still loading, a GPU under memory
pressure, a container mid-restart — so the client retries transient failures and
tries both the legacy `/api/embeddings` and the modern `/api/embed` route.

If it still cannot embed, the save is rejected **before** anything is written, so
a failed embedding never leaves a record without a vector. The error names the
model and the reason Ollama gave, instead of a bare `500`.

| Variable | Default | Meaning |
|---|---|---|
| `MEM_EMBED_RETRIES` | `2` | Retries per route for a transient failure |
| `MEM_EMBED_RETRY_BACKOFF` | `1.5` | Seconds multiplied by the attempt number |
| `MEM_EMBED_MAX_CHARS` | `8000` | Character budget per embedding (measured: the embedder refused 11189 chars, accepted 6000) |

A missing model is not retried — the error tells you to run
`docker exec ollama ollama pull <model>`.

Ollama serves embedding models with a smaller context window than the model
advertises, so a long fact or diary entry can exceed it — and Ollama reports
that as a `500`, not a `413`. Text over the budget is truncated before sending
(the beginning and the end are kept, since that is where the subject and the
conclusions live), and if Ollama still rejects the length the input is halved
and retried. That case is never retried with backoff, because re-sending the
same oversized text is what made the first two production failures take five
requests each and still fail.

### Log levels

Embedding is the high-volume path, so it does not log at `WARNING` per call.
At `LOG_LEVEL=WARNING` (the production setting) you get:

- `WARNING` — the input was over budget and got truncated, which means the
  stored vector is a lossy summary of a long record. Rare, and worth knowing.
- `ERROR` — the embed failed. Logged once, with Ollama's own reason and the
  `ollama pull` command to fix it. Nothing is written in this case.
- `DEBUG` — every individual attempt and retry, if you turn the level down.

`WARNING` otherwise belongs to the chat/LLM traffic, which is what you are
usually looking for.

## Long Records & Chunking

One vector for a 40k-char transcription is a lossy average of the whole thing: a
query about a decision in the middle scores poorly against it and against
everything else. Truncating to fit the embedding window bounds the damage but
discards the middle entirely. So a record that runs past the budget is indexed
as **several vectors**, one per chunk.

- A short record is stored exactly as before — one point, and nothing to
  migrate. Only records that exceed the budget get chunked.
- A long record becomes N points sharing the record's category, client, context
  and keywords, so filtering behaves identically whichever chunk matched.
- Search collapses a family to its best chunk, so a record still appears once,
  and the full text is returned regardless of which chunk matched.
- Updating a record replaces the whole family. Shortening the text removes the
  now-stale trailing chunks.

| Variable | Default | Meaning |
|---|---|---|
| `MEM_CHUNK_CHARS` | `3000` | Target characters per chunk |
| `MEM_CHUNK_MAX` | `16` | Embedding calls per save (a cost budget, not a coverage cap — the chunk size grows to keep every part covered) |
| `MEM_CHUNK_OVERLAP` | `200` | Characters repeated between neighbouring chunks so a sentence on a boundary is not lost |
| `MEM_CHUNK_FETCH_MULTIPLIER` | `3` | Widens the vector result window, since one record can now occupy several slots |

Existing long records are converted with:

```bash
python mem-mcp/reindex_chunks.py --dry-run   # report only, writes nothing
python mem-mcp/reindex_chunks.py             # rewrite the long ones
```

The script is idempotent — it skips anything already chunked — and each record
costs one embedding call per chunk, so start with the dry run.

You do not actually need to run it: the server converts these records itself on
the next start, in the background, so a restart is usually enough. `MEM_RECHUNK_ENABLED=0`
turns that off, and `MEM_RECHUNK_LIMIT` caps how many records a single restart
converts — the rest carry over to the following one.

## Claude Desktop Setup

Run this command to add the vault to your Claude configuration:
```bash
# Create a key first in Setup → Access Keys, then paste it in place of <key>:
claude mcp add --transport http memory-vault https://<your-host>/mem-mcp/mcp --header "Authorization: Bearer <key>"
```
*(The Setup page fills this command in with your real key when you create one, and
the landing page links straight to it. `/mcp` accepts this header and nothing
else — a client still configured with a username and password will get a 401
naming the access-key header it needs.)*

## Tech Stack

- **Frameworks**: FastAPI, FastMCP
- **Databases**: Qdrant (Vector), Neo4j (Graph)
- **AI/ML**: Ollama (`nomic-embed-text` for embeddings; `granite3.3:2b` for extraction, `hf.co/google/gemma-4-E2B-it-qat-q4_0-gguf:latest` for scope/search/merge — see [Chat models](#chat-models) and [Tiny-model recommendation](#tiny-model-recommendation-4gb--8gb--16gb--24gb-cards))
- **Frontend**: Vanilla JS, Modern CSS3

## Project/Context Sharing

A vault owner can share a single client or context with another signed-in user via a link or direct grant, with read or read-write permission.

- Feature flag `MEM_SHARING_ENABLED` (default 0). Enable to turn on.
- Endpoints: `POST /api/share/links`, `GET /api/share/links`, `DELETE /api/share/links/{id}`, `POST /api/share/accept/{token}`, `POST /api/share/grants`, `GET /api/share/grants`, `PUT /api/share/grants/{id}`, `DELETE /api/share/grants/{id}`, `GET /api/share/mine`, `GET /api/audit`, plus `GET /share/{token}` (the landing page a link opens).
- MCP tools: none (sharing is managed through the GUI/API).
- Records created under a shared target are stored under the owner's userId with `createdBy`/`updatedBy` set.
- Audit log in a separate SQLite DB (`MEM_AUDIT_DB`), 90-day retention (`MEM_AUDIT_KEEP_DAYS`). The grants are the sole source of truth — there is no Neo4j mirror, so `audit.db` is copied into every savepoint.
- Link TTL default 30 days (`MEM_SHARE_LINK_TTL_DAYS`), max 50 recipients (`MEM_SHARE_MAX_RECIPIENTS`).
- **What a grantee sees:** their own vault plus records under the granted client or project — including records that only *mention* it via `RELEVANT_TO`. A project grant keeps its parent client visible for navigation, but only that project underneath; sibling projects are never shared. A record reachable only through a related project shows `(private)` instead of the owner's own client/project names.
- **What a grantee cannot do on read-only:** rename, delete, reclassify, extract participants, change scope, or link. The controls are hidden rather than offered and refused.
- A link opens `/share/{token}`, which asks an anonymous visitor to sign in and offers a signed-in visitor an Accept button. The token is stored as a SHA-256 digest and its plaintext is shown once, at creation.
