# AGENTS.md

## Workflow

- **Delegate to agents when possible.** Use subagents for independent, parallelizable, or well-scoped exploration/implementation tasks to keep the main context focused.

## Dev Commands

```powershell
# Setup
cp .env.example .env
# Edit .env: set MEM_NEO4J_PASSWORD and NEO_PASS

# Infra (must run first)
docker-compose up -d
docker exec ollama ollama pull nomic-embed-text
docker exec ollama ollama pull granite3.3:2b
docker exec ollama ollama pull nemotron-3-nano:4b

# Local dev (infra must be running)
.\.venv\Scripts\Activate.ps1
python mem-mcp\server.py
```

## Code Quality

After completing any code changes:
1. Run `python -m py_compile <file.py>` to verify syntax
2. If successful, commit and push to git
3. If running in Docker, rebuild and restart: `docker-compose up -d --build mem-mcp` (or pull + rebuild on the target machine)
4. **Do NOT attempt to access Docker or databases directly** — containers run on a remote machine; only use git to push changes (the ops team deploys)

### Focused Tests

The dependency-light regression suites cover matching, scope, auth, sharing, doc trees and more; **the full per-suite account lives in [`docs/focused-tests.md`](docs/focused-tests.md)**. Run them with:

```bash
cd mem-mcp
python3 -m unittest -v test_matching_regressions.py test_embedding_reliability.py test_chunking.py test_cypher_safety.py test_backup_compression.py test_people_extraction.py test_graph_scope.py test_mobile_layout.py test_llm_reliability.py test_env_wiring.py test_status_monitor.py test_sessions.py test_auth_guard.py test_google_auth.py test_registration.py test_vault_migration.py test_sharing.py test_share_endpoints.py test_sharing_readpaths.py test_live_notes.py test_skill_catalogue.py test_action_items.py test_briefing.py test_roster.py test_model_bench.py test_decision_log.py test_timeline.py test_deliverables.py test_asr_corrections.py test_docs_trees.py
```

This was a Windows path (`C:/tools/miniconda3/python.exe`) with PowerShell `Push-Location`/`Pop-Location`, and it does not exist on the Linux host these files are edited from — every suite "failed" on an interpreter that is not there. Any `python`/`python3` on `PATH` runs all of them; none of them import a DB driver.

Run `git -c core.whitespace=cr-at-eol diff --check` after documentation or code edits (the `cr-at-eol` avoids false positives on the CRLF files). The suites use pure helpers and fake callbacks so they do not require Neo4j, Qdrant, or Ollama.


**A test of a helper is not a test of its call site.** `OllamaModelMatchTests` covers `_ollama_model_matches` directly, and re-injecting the old `if model in installed` into `ensure_ollama_models` left all of them green — the download bug lived in the caller. Whenever a bug is a wrong call rather than a wrong function, pin the call. See [`docs/focused-tests.md`](docs/focused-tests.md).

### Image Build

All three backing services are pinned to an exact tag — `qdrant/qdrant:v1.19.1`, `neo4j:5.26.0`, `ollama/ollama:0.40.22`. They were all `:latest` at one point, which meant `docker-compose up -d --build` silently upgraded them. Two concrete consequences, not hypothetical ones: Ollama moved its embed route across versions (hence the dual `/api/embeddings` + `/api/embed` client), and `backup.py` depends on Qdrant's snapshot create/download/upload API, so an unpinned major bump there would make a savepoint unrestorable rather than fail visibly. When bumping, change the tag deliberately and expect to re-run the backup round trip.

`mem-mcp/Dockerfile` pins `# syntax=docker/dockerfile:1` and installs Python deps with `RUN --mount=type=cache,target=/root/.cache/pip`. Wheels live in a BuildKit cache that survives rebuilds, so a rebuild after a source-only change no longer re-downloads PyPI. Do not reintroduce `--no-cache-dir` — it disables the mount and is the reason the layer grew on every build. `mem-mcp/.dockerignore` keeps `__pycache__`, `logs/`, and `backup/` out of the build context, since `COPY . .` would otherwise ship them into the image.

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
| Ollama | 11434 | Internal only |
| nginx | /mem-mcp | Proxy mount point (must include in all URL configs) |

## Nginx Config

**IMPORTANT**: Update `nginx_snippet.conf` before deploying. Three locations:

- `/mem-mcp/mcp/` → MCP (**authenticated by the app**, see Authentication below)
- `/mem-mcp/api/live/stream/` → live transcription audio (**WebSocket upgrade**;
  nginx drops the hop-by-hop `Upgrade`/`Connection` headers without it — see
  Live Notes → "The reverse proxy must forward the Upgrade headers")
- `/mem-mcp/` → GUI/API (session auth via app, cookie passthrough)

**Do not re-add `auth_basic` to the MCP location.** It used to be there, and
removing it is what lets `Authorization: Bearer mvk_…` reach the app at all:
nginx can only check a username and password against a file on the host, so it
rejects a PSK before the request is ever forwarded. The app took that job over
in `McpAuthGuard` (gui.py), which accepts an **access key and nothing else** —
not a session cookie, not `Basic`. Re-adding `auth_basic` silently breaks PSK
support with nothing in the logs to say so.

The MCP location also no longer sets `Remote-User`, because nothing sets
`$remote_user` once `auth_basic` is gone, and a stale header is worse than
none: `extract_user_from_headers` trusts it (see Authentication).

## Authentication

**There are two gates, and they no longer check the same credentials.**

| | gate | accepts | covers |
|---|---|---|---|
| `/mcp` | `McpAuthGuard` (gui.py), wrapping the mount | **`Authorization: Bearer mvk_…` and nothing else** | every route fastmcp registers |
| `/gui`, `/api/*` | `auth_guard` via `_check_session_auth` | session cookie → `Basic` (verified) → `Bearer mvk_…` | ~60 handlers |
| `/api/auth/*` | **none** — this *is* the allow-list | nothing, by design | login, logout, signup, email confirmation, and the two Google OAuth routes |

`/mcp` takes only an access key. A session cookie, a `Basic` header and a Google
sign-in are each refused with a 401 whose body names the one way in and whose
`WWW-Authenticate` header says `Bearer` (it used to say `Basic`, which pointed at
a credential this endpoint no longer accepts). On `/gui` and `/api/*` the order
is session → `Basic` → `Bearer`, and only `/api/auth/*` is reachable without a
credential, because that is where you exchange one for a session.

**Both gates resolve a `Bearer` token through one function,
`resolve_bearer_token` (gui.py), and the point of that survives the ladder
collapsing to one rung.** It had three once — access key, then two steps for a
Google ID token — and one shared function is what stopped the two gates drifting,
because one gate accepting a revoked key the other rejects is exactly the bug a
second copy of the ladder invites. **A Google sign-in is deliberately not a rung
here.** It was one, for as long as a pasted ID token was something an MCP client
could hold. The redirect flow ends in a session cookie instead, and a cookie is
not a credential a client presents — so a rung for it would be a way in that no
other gate offers. `BearerLadderTests` drives what remains and asserts the Google
store is **never consulted**, with two must-not-be-called counters, because "no
rung" is a property of what is *not* called. `BearerCallSiteTests` pins that both
gates call the ladder and that the MCP guard's own `__call__` resolves no identity
of its own.

**Every failure returns an actionable reason, not a bare 401**, because the
reason reaches the client body and a generic one is indistinguishable between the
ways a token can be wrong. "no token was presented" and "that is not a known
credential" name two different fixes — send a header at all, or mint a key. The
second is deliberately **not** phrased as an invalid credential, because a client
holding a Google ID token has to sign in through a browser and needs to be told
that; a remedy pointing at the wrong thing costs the reader more than the
rejection does. The reason never quotes the token
(`test_a_reason_never_quotes_the_token`).

**`google_auth.py` no longer parses or verifies a JWT, and that is the point of
the redirect flow.** It is an OAuth 2.0 authorization-code client over stdlib
`urllib`: build the authorization URL, redeem the code at Google's token endpoint
*with the client secret*, read the profile from userinfo. There is nothing to
verify locally because nothing arrives signed — the code and the userinfo both
cross TLS, and the secret is what makes the redemption confidential. Hand-rolled
RSA verification bought nothing here and cost two dependencies, one dead
`except jwt.DecodeError` branch (`PyJWKClientError` is not a `DecodeError`, so it
collapsed "that is not a JWT" into "could not resolve Google's signing keys"), and
a second credential to leak. **A leaked `GOOGLE_CLIENT_SECRET` is now a real
credential** — normal for a confidential client, and the reason it lives in the
environment rather than in SQLite where the Setup page used to write it.

**`/mcp` is token-only on purpose; the other two credentials are the point, not
an oversight.** A session cookie is a *bearer* credential the browser replays by
itself, so accepting one on the MCP path hands every client something that cannot
be scoped to a device and cannot be revoked without ending the user's own
dashboard session — the opposite of what an access key is for. `Basic` is not
refused for its mechanism, which is fine (per-call and stateless, same as a
key), but for its *credential*: it is the account password, so it also unlocks
`/api/*`, it rotates only when a human changes it, and one lost laptop cannot
have it revoked without changing it for everyone. Keeping it would have made
every access key revocable in name only. The dashboard keeps its sessions —
`auth_guard` is untouched, and `ApiAuthTests` pins that a cookie still opens
`/api/*`.

**`auth_guard` verifies the `Basic` password, and that is the whole point.** It
is now the only gate that accepts `Basic` at all, and it had **never** been
verifying it:

```python
decoded = base64.b64decode(auth_header.split(" ")[1]).decode("utf-8")
if ":" in decoded:
    return decoded.split(":", 1)[0]        # username trusted, password discarded
```

nginx has no `auth_basic` on the GUI location, so that decode was the entire
gate for every route — `Authorization: Basic base64(alice:anything)` was alice's
vault, including `POST /api/backup/restore/{id}` and `POST /api/psks`. A
username is not a secret and the header is client-supplied, so returning one is
not authentication. Verified with `_verify_account`, which consults the
`credentials` table first and only shells out to `htpasswd -vb` when the name is
not one registration created — a browser on the cookie path never pays it, a
registered user's Basic auth never pays it, and Basic is for scripted clients.

**`auth_guard` must match `/gui` and `/api` only, and `/api/events` must not be
on its allow-list.** The SSE stream used to be public. Its handler filtered
events per user correctly, but the *user it filtered by* came from the
unverified header sources below — so the filter selected an attacker-chosen
vault's change feed. Filtering by a value the caller chose is not access
control. The dead `/api/ping` entry went with it: an allow-list slot with no
route behind it is an allow-list slot waiting for someone to implement a public
health endpoint. `ApiAuthTests` pins the allow-list with an **AST walk, not a
substring search** — the explanatory comment above it names `/api/events` on
purpose, and a `#` comment is not in the tree.

**The gate must compare a path without `root_path` in it, and both prefixes were
false in the documented deployment.** `BASE_URL` carries `/mem-mcp`, so
`server.py` passes `root_path="/mem-mcp"` to uvicorn — and Starlette builds
`Request.url.path` as `root_path + path`. `startswith("/gui")` and
`startswith("/api")` were therefore both False, the middleware fell to its
final `else` and answered every GUI/API request with a redirect instead of
running `_check_session_auth`. Nothing failed loudly: each handler's own
`_require_user` still refused an anonymous caller, so the visible behaviour was
"the gate that was documented is not the one doing the work". `_request_path()`
strips `scope["root_path"]` when the path carries it and leaves an
already-stripped path alone, and both `auth_guard` and `log_gui_requests` use it.
**Do not reintroduce `request.url.path` for a prefix test**, and note the
`[GUI] GET /mem-mcp/api/...` line in the access log is this same value before
the fix — which is what made a WebSocket handshake look like an ordinary GET.
`ApiAuthTests.test_the_gate_still_runs_behind_a_base_url_path_prefix` drives the
guard with `root_path="/mem-mcp"` on `_Request` and fails on the old expression.
Fixing it is also what **exposed** the session-middleware ordering defect (see
Sessions & Access Keys): the gate had never run far enough to read
`request.session`. Expect that shape whenever a guard like this is repaired —
the code behind it has not been exercised in production either.

**`_user` must not parse headers.** It ended with `mem.extract_user_from_headers(...)`,
which made `_require_user` in every handler a "did somebody hand us a username"
check rather than an authentication check. The MCP path needs that function —
it is how the guard's verified stamp reaches the tools — but `/gui` and
`/api/*` must not, because nothing on those paths verified anything. It now
reads `session["user"]` and `request.state.user`, both verified upstream, and
nothing else. **Consequence: the proxy identity headers no longer authenticate
anything**, on any path. If a deployment was relying on an authenticating proxy
to supply identity, that has to change.

**`extract_user_from_headers` returns `"anonymous"` rather than raising**, and
that is load-bearing for the MCP tools, which call it with no guard beneath
them. A bare `Bearer` with no token must return `"anonymous"` and must **not**
fall through to `Remote-User` — a bad credential is not an absent one
(`HeaderPrecedenceTests`).

**The verified identity is stamped as header `x-vault-user`, and that header is
stripped from every inbound request** by `VaultSessionMiddleware` before
anything reads it. The two halves must stay together, and *both* must lowercase:
`extract_user_from_headers` gives `x-vault-user` top precedence because no
client can supply it. `VaultSessionMiddleware` used to compare against the
lowercase constant directly, so `X-Vault-User` sailed past — uvicorn happens to
lowercase header names in both its h11 and httptools implementations, which is
why nothing broke. `test_stripping_is_case_insensitive` was asserting
`b"x-vault-user" not in [b"X-Vault-User"]` and passed on the bug it was written
to catch; it now lowercases the surviving keys.

**CORS on `web_app` is derived from `BASE_URL`, not `["*"]`.** It was
`allow_origins=["*"]` + `allow_credentials=True` + `allow_headers=["*"]`, and
being registered last it is the **outermost** middleware — it answered before
either gate ran. Any site could then read and mutate a named user's vault from
the victim's browser with a `Basic` header. `SameSite=Lax` does not help,
because no cookie was needed. `_cors_origins()` (server.py:33) returns the
scheme+host of `BASE_URL`, and an unset or relative `BASE_URL` yields `[]` —
no `Access-Control-Allow-Origin` at all, which is correct, since same-origin
browser use never needed one. There is deliberately no knob: `BASE_URL` is
already required and already the value an operator gets right. The MCP CORS
(`mcp_cors`) keeps its wildcard on purpose — it sits *inside* `McpAuthGuard`, so
it only runs on an already-authenticated request.

**`FastAPI(docs_url=None, redoc_url=None, openapi_url=None)`.** FastAPI
registers `/docs`, `/redoc` and `/openapi.json` inside `__init__`, i.e. before
every route and before the `/` mount, and `auth_guard` only matches `/gui*` and
`/api*` — so all three were reachable with no credential and enumerated every
route, parameter and schema. Nothing consumes the schema, so they are off
rather than authenticated.

`monitor_mcp_tool` still only logs; the gates are what authorize. Do not add
per-tool checks to the decorator.

## Sessions & Access Keys

`sessions.py` is **stdlib-only by design** — no fastapi, no httpx, nothing from
`common` — so both stores can be imported and *called* by the test suites on a
machine with no web framework and no database. That is why it is importable
where `common.py` and `gui.py` are not, and why `test_sessions.py` asserts on
behaviour (expiry, revocation, ownership) instead of lifting source segments
with `ast.get_source_segment` the way most of the other suites must.

**`VaultSessionMiddleware` is raw ASGI, not `BaseHTTPMiddleware`, and that is
not a style choice.** `/api/events` and `/api/status/stream` are SSE; a
`BaseHTTPMiddleware` in that path buffers the stream it exists to pass through.
Wrapping `send` is what lets a `Set-Cookie` be appended to the response start
message without touching the body. It reads and writes `scope["headers"]`
directly, which is also what keeps the starlette import out of the file.

**It is registered *after* the two `@web_app.middleware("http")` gates, and that
ordering is the whole reason `request.session` works.** `add_middleware()`
inserts at position 0, so the middleware registered **last** is the **outermost**
one — registration order is the reverse of execution order. `VaultSessionMiddleware`
sat near the top of `gui.py` for a long time, which put it *inside* `auth_guard`,
and `auth_guard` calls `_check_session_auth` on every `/gui` and `/api` request:
it read `request.session` before anything had put `"session"` in the scope and
raised `AssertionError: SessionMiddleware must be installed` — a 500 on every
request. **Nothing noticed for the whole life of the bug, because the same gate's
path test was also broken** (`_request_path`, see Authentication): both prefix
tests were false, so the gate never reached that line. Fixing the path exposed
the ordering on the next deploy, which is what a second defect hiding behind the
first looks like — one layer up from the usual case. The registration now sits
immediately below `log_gui_requests`, `assert_middleware_order(web_app)` runs in
`server.py` once the stack is complete (so a reorder refuses to start instead of
serving 500s), and `test_auth_guard.MiddlewareOrderTests` pins the source order
with the guard itself driven against both lists in `MiddlewareOrderGuardTests`.
The final order is `CORS -> session -> log_gui_requests -> auth_guard -> routes`.

- **Sessions are server-side; the cookie is only an opaque id.** That is what
  makes login survive a container rebuild — but only because `MEM_SESSION_DIR`
  points at the bind mount. The dir defaults to `<dirname LOG_DIR>/sessions`,
  which is *inside the container* and therefore lost on rebuild. If you change
  the compose volume, change the default too.
- **`expires_at` is absolute, `last_seen_at` slides.** 30 days from creation.
  A sliding session means an attacker who steals a cookie keeps it alive by
  using it — which is indistinguishable, from the server, from the owner.
- **Login clears the session first** (`api_login` calls `request.session.clear()`
  before writing `user`). The middleware reads that as "delete the old row and
  mint a new id" — which is what defeats session fixation. An id planted in the
  browser before login must not still be the logged-in id afterwards.
- **`session["pass"]` raises.** `VaultSession.__setitem__` rejects
  `pass`/`password`/`passwd` at the point of writing, and `create_session` /
  `update_session_data` reject them too, because a dict-level guard alone would
  leave a direct `create_session(data={"pass": ...})` writing one layer down.
  The Setup page used to rebuild a Basic header out of the session password
  purely to display it; it now shows an access key instead, and there is no
  reason to restore the old behaviour.
- **Expiry is enforced on read.** A row past its deadline is deleted by the read
   that found it, so a dead cookie cannot be probed for existence by timing. The
   boot purge in `server.py` and `_session_gc_loop` are the belt to that braces;
   a failed write is logged and swallowed, never a 500. **That log line is
   load-bearing for diagnosis, not decoration:** a swallowed failure here emits
   no `Set-Cookie` at all, so the request succeeds and the flow only breaks one
   request later. A `NameError` in `_write_session` reproduces the exact
   user-visible symptom of the bug below while naming a different cause, so read
   the `session:` lines before believing the message on the landing page.
 - **A session is persisted when it has *data*, not when it has a *user*.** This
   is not a distinction anyone would invent, so here is why it exists. The OAuth
   flow stores `state` in the session between the consent redirect and the
   callback, and at that moment there is no user — the person is mid-sign-in.
   `_write_session` used to refuse to persist a session without a `user`, on the
   reasonable-sounding grounds that "a session with no identity is not a
   session". The consequence was that **every Google sign-in failed, always**:
   `/api/auth/google/start` set `oauth_state` and nothing else, so the middleware
   answered with `Max-Age=0`, and the callback arrived with a dead cookie, found
   no state, and reported *"the sign-in did not come back from the browser that
   started it"*. The empty session is what a logout looks like, and that is the
   only shape that must not become a row. `create_session` therefore accepts an
   empty username **only** when the payload carries no `user`, and skips
   `payload.setdefault("user", …)` for it — that skip is the security property,
   not a convenience, because `_check_session_auth` trusts `session["user"]`
   without asking how it got there, so a placeholder name would be a way in. The
   invariant is therefore **"a row that names somebody is only ever created from
   a real `user` value"**, and such a row stays unreachable through
   `active_sessions_for_user` / `delete_sessions_for_user`, which both refuse an
   empty name. A row that names nobody also gets `PRE_AUTH_MAX_AGE` (10 minutes)
   rather than the 30-day session lifetime: it exists to carry one `state` across
   one redirect, so the long window buys nothing, leaves a row behind for every
   abandoned sign-in attempt, and widens the replay window for a stolen state.
 - **A route test with a dict `session` stub cannot see any of this.** Every test
   of `api_google_start` / `api_google_callback` passes `_Request(session={...})`,
   a plain dict, so nothing in `test_registration.py` ever runs
   `VaultSessionMiddleware`. The state "survived" in every one of those tests
   while never surviving in production, and the suite was green. The fix was
   pinned from both ends: `test_sessions` asserts the middleware persists a
   pre-auth key, reaches the next request and carries no `user`, and
   `CallSiteTests.test_the_oauth_state_lives_in_the_session_and_nowhere_else`
   asserts the route writes the state *into the session* rather than a query
   string — because a state in a URL survives in browser history, in a `Referer`
   and in every proxy log on the way back from Google. **When two modules meet
   at a boundary, test each one's half and pin the seam; do not assume a test
   that drives one of them covers the other.**

**A PSK is stored as a SHA-256 hash and its plaintext is returned exactly once.**
Only a 10-char display prefix is persisted, and `resolve_psk` refuses a key that
does not carry the `mvk_` prefix *before* touching the database — a session id
is a bearer credential too, and without that check it would be hashed and
looked up, which is a cross-mechanism path from "stolen cookie" to "full MCP
access" waiting to be closed by accident.

`list_psks` keeps revoked rows visible (`status: revoked`) because a key that
vanishes from the list is indistinguishable from one that was never revoked.
`revoke_psk` returns one answer for "no such id", "not yours" and "already
revoked" so the endpoint cannot be walked to enumerate real key ids, and it
scopes by `user_id` in the UPDATE rather than reading a row and comparing in
Python.

## Project / Context Sharing

`MEM_SHARING_ENABLED=0` by default, and it should stay 0 until an operator
turns it on: with the flag off every share route answers 404 and every read
path is byte-identical to its pre-sharing shape. The feature is a **single
client or context** handed to another signed-in user, read-only or
read-write. Whole-vault sharing, transitive re-share, anonymous recipients
and per-record sharing are all deliberately out of scope.

**SQLite is the only source of truth. There is no Neo4j `ShareLink` /
`ShareGrant` mirror, and adding one is the wrong fix for anything below.**
`audit.py` owns the link/grant/audit tables in `audit.db`; every read path
computes the set of target ids it may reach and filters with it, so no Cypher
knows grants exist. That is what keeps the two stores from disagreeing about
who may read what — the failure mode a mirror node would make permanent.

### The visibility rule is stated once

`_shared_record_visible(owner, client_ids, context_ids, related_ids, owners)`
in `fact_manager.py` is the single statement of it. It was previously spelled
out at six call sites and one had already drifted. **A record is visible when
ANY ONE of these is granted**: its `FOR_CLIENT` id, its `IN_CONTEXT` id, or a
target of its `RELEVANT_TO` edges. The third is the one that is easy to miss
and the one the scope classifier depends on — it writes `RELEVANT_TO` *before*
it gives up on a primary client, so a null-primary record's only scope
evidence is that edge.

`sharing.py` holds the pure policy (`record_visible`, `record_visible_related`,
`record_permission_related`, `primary_scope_hidden`, `record_read_only`) and is
stdlib-only so it imports on a box with no DB drivers. `_shared_records_visible`
/ `_shared_records_visible_by_ids` / `_record_related_ids` /
`_record_related_ids_sync` are the batched graph passes.

**Read paths widen the raw match, then filter per row.** `readable_owner_ids()`
returns `None` for the fast path and `[user_id] + granted owners` otherwise;
the record's own owner is compared against `user_id` and an owner's row only
survives through a grant. A post-filter that is skipped leaks the owner's whole
vault; one applied to the caller's own rows hides the grantee's own vault. Both
are wrong in the same silent direction and neither raises.

**A project's item panel resolves the scope node's owner first.** A shared
`Context` belongs to its owner, so `_scope_items`' single-owner
`{userId: $userId}` existence test answered 404 for every shared project — the
grantee saw the row in the client list, clicked it, and got "could not load
items". It now resolves the owner over `readable_owner_ids` (never a bare id
lookup, which would read another user's node to decide) and filters the rows
through `_shared_records_visible`. **No grants at all short-circuits**: the
widened lookup would read the caller's own id back and find nothing, which is
one wasted query per panel open on a path that is supposed to be unchanged.

**The panel matches `RELEVANT_TO` as well as the primary edge.** A record that
only *mentions* a project is linked to it, and the primary-only match never
returned it — which is exactly the record a grant is most often worth having.
Two queries rather than `-[:FOR_CLIENT|RELEVANT_TO]->` in one: a record that is
both comes back twice, and de-duplicating that in Cypher means an aggregating
`WITH` per `OPTIONAL MATCH` in a query that already has three.

### A grant never widens to the owner's other records

- **A context grant keeps its parent client visible with only the granted
  context underneath.** `_shared_client_entries` runs three passes for this and
  the third is gated on an explicit `nested` flag. The line it replaced read
  `if ctx["id"] not in entries`, which looks like "this context has no parent
  to nest under" and is always true, because a Context id is never a key of
  `entries` unless that very line put it there. Every granted project appeared
  twice: nested where it belongs and again as a top-level row sorted in among
  the clients.
- **The parent's permission stays navigation-only.** A context grant covers the
  context and its records, never the client node — `audit.grant_permits`
  refuses exactly that — so the list must not advertise what a check will 404.
- **`primary_scope_hidden` blanks the owner's own client and project names** on
  a record reachable only through a related target. Rendering them would leak
  the owner's unshared scope on every such record, which is the whole thing a
  context grant withholds. The ids stay, because scope ranking and the
  `readOnly` decision both need them.

### Link badges are filtered to what the caller can open

A grantee reading an owner's record is offered MENTIONS / RELATED_TO badges for
the owner's *other* records. Those are exactly the ones a grant may not cover,
and clicking one fetched a fact the server then refused — an empty pane with
nothing to say why. `db_list_diary` and `db_list_memories` now run one batched
visibility pass over the page's link targets and **drop the badges the caller
cannot open**, which is the same rule as hiding a control the caller cannot
honour. Own rows are untouched: every target of an own record is in the
caller's own vault.

### The UI withholds what a read-only grant cannot honour

Every one of these handlers already answers 403, so the buttons "work" in the
sense that nothing is corrupted — they just cost a click, a toast and the
impression the vault is broken. Hiding them is the same principle as a disabled
route answering 404 rather than 403.

- Diary and fact hamburger menus are filtered against
  `_DIARY_MENU_WRITERS` / `_FACT_MENU_WRITERS`; navigating, copying and
  reloading stay, because those are reads.
- Diary VIEW mode gates the scope chips, mention deletes, add-relevant and the
  link form, and shows a `🔒 read-only` badge.
- **The Projects page is a second surface for the same rows the Clients page
  renders, and it was missed.** `loadProjects()` now hides Rename/Delete on a
  shared project; the client card had gated its actions from the start.
- "Add project" offers **owned** clients only, and the whole row goes when the
  caller owns none — creating a project under somebody else's client is a write
  into their vault, and the server refuses it.

**These are asserted by driving the render functions, not by reading their
source.** `ReadOnlyGatingTests` loads the dashboard's own inline script into a
node fake DOM and reads the HTML it produces. A source guard is satisfied by a
gated button whose `onclick` still names the handler, by a handler hidden
behind a style the CSS later overrides, and by a fragment that is built and
then discarded — three ways to ship the original report with a green suite.
The harness rebinds `showItemMenu` with a plain assignment, NOT `global.`:
node wraps the file, so the dashboard's declaration is module-scoped.

### Writes and the audit trail

A write through a grant keeps the record under the **owner's** `userId` and
stamps `createdBy` / `updatedBy` with the actor. `db_update_diary` /
`db_delete_diary` gate on `has_access(..., level="write")` and raise
`PermissionError`; the tool source must not reference `db_create_client` /
`db_create_context` / `db_resolve_client` / `db_resolve_context` at all — the
write-scope resolver (`resolve_write_scope`) resolves names through an evidence
ladder and one LLM approximation, and **creates nothing**. Creating on a
near-miss mints a second `Client` that the classifier will never link to.

Every grant decision is written to `audit.db` (`log_access`, `log_shared`),
retained `MEM_AUDIT_KEEP_DAYS` (90) and readable through `GET /api/audit`: an
owner sees the rows about their own shared targets only, and the admin
(`MEM_ADMIN_USER`) sees everything. **`audit.db` is copied into every
savepoint** — a restore that leaves the grants behind restores a vault whose
sharing has silently stopped working.

### The two tests that exist because of this feature

`test_sharing.py` and `test_share_endpoints.py` drive `audit.py` / `sharing.py`
directly (both are stdlib-only) and lift the endpoints out of `gui.py` with
`ast.get_source_segment`. `test_sharing_readpaths.py` covers the read paths,
which cannot be imported here, and holds two guards worth knowing about:

- **`UnboundGlobalTests`** resolves every name a read path READS against what
  the module and function actually bind. It exists because `db_list_diary`
  shipped calling `_shared_record_visible` with no import of it anywhere in
  `diary_manager.py` — invisible to every sharing suite, because the lift
  harness injects the helper into the exec namespace. **A test of a helper is
  not a test of its call site**, and this is that lesson in its purest form.
  Its self-check strips the import statement by locating it in the AST rather
  than by matching its text, because a self-check that hardcodes the line rots
  the moment the import is reformatted.
- **`ScopeItemsAccessTests`** stubs `fact_manager` into `sys.modules` for the
  function-local import. A namespace entry cannot reach a `from X import Y`
  inside a function body; the import is function-local because `fact_manager`
  imports `client_manager` at module level, so a module-level import here is a
  cycle.

## Critical Config

- `MEM_NEO4J_PASSWORD` (also mapped to `NEO_PASS` in docker-compose)
- Embedder: pull the configured `MEM_EMBEDDER_MODEL` into Ollama (defaults to `nomic-embed-text`)
- Query LLM: `LLM_QUERY_MODEL` (used for search rewriting, scope classification and both diary extractors). **Set `MEM_SCOPE_MODEL` as well** — the scope classifier is the slow path, and because `MEM_SCOPE_MODEL` defaults to the query model, setting only one of them leaves the expensive half of the work on a different quant than the one you measured.
- **The GPU reservation is in `docker-compose.yml`, and a CPU-only host is the one that carries an overlay.** It used to be a separate `docker-compose.gpu.yml` merged with `-f`, and the reason that was wrong is the failure it caused **twice**: a bare `docker compose up -d` recreated ollama with no reservation, so it started healthy, answered every request, and produced entirely plausible latencies — it was just CPU inference. 2026-09-29 (while reducing `OLLAMA_CONTEXT_LENGTH`, which looked like a clean change) and the 2026-10-27 note rewrite (`_ollama_timing`) were both this, and neither had anything in the log to say so. The default now *is* the GPU request, so that mistake cannot be made on a GPU host. On a host with no NVIDIA driver compose fails at create time instead — `could not select device driver "" with capabilities: [[gpu]]`, or `error gathering device information ... /dev/nvidia0: no such file or directory` — which is the safe direction for the mistake to happen in.
  - **That refusal is not a bug, and it is not Ollama's CPU fallback.** Ollama picks the CPU only once its container exists, and compose cannot omit a field conditionally, so the reservation is what has to go: `docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d`, where the overlay `!reset`s `deploy` and `devices` (Compose ≥ 2.24) and the operator also sets `MEM_GPU_EXPECTED=0` so the status strip stops reporting a fallback that is the intended state. Leave `OLLAMA_VULKAN` / `OLLAMA_IGPU_ENABLE` alone there — with no device nodes they are inert, and a second copy of them is a second thing to keep in step.
  - **The old rule — "adding a `deploy:` block to the base file is *not* the fix" — was about duplication, and merging is not duplication.** It was written when the alternative was a `deploy:` block in the base file *and* the overlay left in place, which drifts. There is one GPU statement now and no GPU overlay to drift from, so do not restore the split by quoting that sentence.
  - The only reliable check is still `docker exec ollama ollama ps`, and `100% CPU` means the model has no GPU layers. Read the bullet below before blaming the deploy for it.
- **A `100% CPU` label is not always the dropped overlay, and on 2026-10-28 it was not.** The ollama log showed `updated VRAM based on existing loaded models gpu=0 library=CUDA total="3.6 GiB" available="3.6 GiB"` — the reservation *was* applied and the scheduler saw the card through NVML — while the llama-server subprocess failed `cuInit` with `ggml_cuda_init: failed to initialize CUDA: unknown error`, listed no `CUDA0` device at all (`device_info` carried only the `CPU : Intel(R) Core(TM) i5-7600` row, and the memory breakdown only `Host`/`CPU_REPACK`), loaded zero GPU layers, and so reported `size_vram = 0`. The reservation was present — it is in `docker-compose.yml` and was never dropped — so nothing about the deploy was wrong. Read the two lines together before acting: `gpu=0 … library=CUDA total=3.6 GiB` means the card is *visible*, and a failed `cuInit` is the driver talking to the device, not memory pressure — it happens before any allocation, so over-commit is not the cause and `nvidia-smi` still answers. `OLLAMA_IGPU_ENABLE=0` drops Vulkan0 as well, so with neither CUDA nor Vulkan there is no GPU backend left and CPU inference is the only outcome. The cheap discriminator is to turn Vulkan on: a Vulkan model that runs means the card is alive and this is a CUDA/driver-layer fault; a Vulkan model that also dies means the device is wedged (Xid in `dmesg`, and a reboot or `nvidia-smi --gpu-reset`). Remedy order is `ollama stop` → `docker restart ollama` (which re-execs the runner) → host reboot; nothing inside the container fixes a `cuInit` failure. Detection is automated on both sides and the two halves are deliberately separate: the status strip warns (see "Server Status Widget"), and **`ops/gpu-watchdog.sh` with `ops/gpu-watchdog.{service,timer}` is host-side for the ops team** — no Docker socket and no `nvidia-smi` inside the app container, and the fault is driver/card state, so a container-side reset is not merely unsupported but aimed at the wrong layer. Its probe is behavioural (`size_vram` of a forced load, re-classified after `RECHECK_SECONDS` so a cold load does not fire it), it defaults to `ACTION=alert`, and `restart`/`reboot` are opt-in behind strike counting and a minimum interval.
- **The card can also be over-committed *with* the GPU, and that crashes the runner.** On 2026-10-27 a note rewrite (2422-token prompt) died with `ggml_vulkan: device lost on Vulkan0`; Ollama fell back to its CPU runner, that runner hit `GGML_ASSERT(batch.slot_batched || batch.size() == 0)` and dumped core, and every later call failed too — including plain searches, with nothing in the app to explain it. The defaults are what over-commit a 4 GB card shared with ASR (1.25 GB): `OLLAMA_MAX_LOADED_MODELS` defaults to 3×GPU count (granite 2.34 + nemotron 2.63 + embedder ≈ 5.2 GB) and `OLLAMA_NUM_PARALLEL` defaults to auto, multiplying the KV cache of a context already sized for the merge path. Compose now pins **`OLLAMA_MAX_LOADED_MODELS=2`** (embedder + one chat model — the most this card holds) and **`OLLAMA_NUM_PARALLEL=1`**; drop to 1 model if the device is lost again. `common._ollama_failure_hint()` turns that body into "restart ollama, then check `ollama ps`" instead of leaving a bare HTTP 500, and `OllamaFailureHintTests` pins it in both directions (`_ollama_timing`'s precedent: a hint that fires on every error sends the reader past the real one).
- **`OLLAMA_CONTEXT_LENGTH` must be sized against the merge path, not the extractors.** Everything else is windowed — `MEM_PEOPLE_WINDOW`/`MEM_KEYWORD_WINDOW` are *chars*, ~3.6 per token, and a call only ever sees one window, so a 30k-char diary entry costs ~2000 tokens regardless of its length. The merge draft is the one call that is not windowed: it `json.dumps` the full text of every selected record with no cap. Measured against real facts (longest 3055 chars), `max_cluster` 4/8/12/20 → 3783/6393/8801/**13103** prompt tokens. So 16332 covers the full allowed range — barely, 2.3k spare at 20 — and 8192 would have broken at `max_cluster=12`. Cutting it bought 3 points of GPU residency (80%→83%) and cost over half the merge headroom. The merge is the one path where a dropped tail is silent data loss, so it sets the ceiling, not the largest window.
- **A cold model load is 9-20s and is paid on the first call after any idle gap.** `OLLAMA_KEEP_ALIVE=30m` now pins it. Deliberately not `-1`: the card is 4 GB shared with ASR (1.25 GB), and holding a 3.3 GB chat model resident indefinitely starves the transcriber.
- **Verify the model is actually on the GPU before sizing anything against VRAM.** This was measured wrong for days: the Ollama service had no `deploy.resources.reservations.devices` and no `/dev/nvidia*` inside the container, so `ollama ps` reported `100% CPU` and every latency figure was CPU inference on 15 GiB of RAM with 7.1 GiB of swap already used. `docker exec ollama ls /dev/nvidia*` and `docker exec ollama ollama ps` are the two checks; `ollama ps` must say `100% GPU` for a model to be resident. Once the GPU was actually enabled, `qwen3.5:2b-q4_K_M` reported `100% GPU` and `gemma3:4b-it-q4_K_M` reported `49%/51% CPU/GPU` at 3.8 GB — i.e. the 4 GB card cannot hold it, so it pays a load per call. Registry sizes on a 4 GB card shared with ASR (1.25 GB): `qwen3.5:2b` 2.74 GB (Q8_0), `qwen3.5:2b-q4_K_M` 1.95 GB, `gemma3:4b-it-q4_K_M` 3.34 GB, `gemma4:e2b` 7.16 GB.
- **Correctness beats residency, and the deployment disagrees with the default.** `qwen3.5:2b` is the documented default but a 2b model completes fields rather than reasoning about them: on the same scope item, `qwen3.5:2b-q4_K_M` answered `{"client": "EPAM", "context": "PPC"}` in 32.4 s while `gemma3:4b-it-q4_K_M` answered the correct verdict in 5 consistent runs. The current `.env` sets **both** `MEM_SCOPE_MODEL` and `LLM_QUERY_MODEL` to `gemma3:4b-it-q4_K_M`. It also fixed a search-rewrite hallucination (`Thomas Kraikauer` → `["Thomas Kraikauer", "German actor", "film director"]` became `["Thomas Kraikauer", "Deutsche Bank"]`). That gemma3 run is now history — `.env` moved on to `phi4-mini` and then to `nemotron-3-nano:4b`, see above — but the reasoning stands: the model that answers correctly is the one to keep, and the gemma3 measurements are the evidence for why the 2b default was abandoned. Budget for the load cost: gemma3 stays warm, but a cold first call in each window is much slower, and a full reclassify is a multi-minute job under `MEM_LLM_TIMEOUT=300`.
- **The four chat roles are split across two models, and one knob cannot be right for all of them.** `MEM_EXTRACT_MODEL` (`granite3.3:2b`) covers extraction — diary keywords, people names, search rewriting — while `LLM_QUERY_MODEL`, `MEM_SCOPE_MODEL` and `MEM_MERGE_MODEL` stay on `nemotron-3-nano:4b` for judgement. `MEM_EXTRACT_MODEL` defaults to `LLM_QUERY_MODEL`, so an operator who sets nothing changes nothing.

  The split is not a preference; it is the asymmetry between an error you can repeat and one you cannot. Extraction failures are recoverable — re-running the extractor is cheap and overwrites the bad result. **A scope null is not**: it is stamped with `scopeCheckedSig` and never revisited, so it is permanent scope loss, and that is why the null count was the deciding measurement rather than speed or latency. Measured on this host, same prompts, against the real vault:

  | role | granite3.3:2b | nemotron-3-nano:4b |
  |---|---|---|
  | diary keywords | 99.0% precision, **0 invented** | 79.7%, 5 invented, 10 corrupted |
  | people names | F1 **0.938** | F1 0.920 |
  | speed on those two | **2.3-4.2x faster** | baseline |
  | scope nulls (permanent) | 2 | **0** |
  | merge adjudication | `review` on a true duplicate | **`merge`** (correct) |
  | merge draft retention | 90.7/5.1/9.3/14.6 — drops 3 of 4 records | 100/99.1/100/98.8 |

  **Do not collapse the split back to one model.** `ModelRoleRoutingTests` in `test_env_wiring.py` pins the call sites, and two of those tests are behavioural rather than source-shaped: they read the `model=` the lifted function was actually handed. That matters because the rewrite function swallows its own exceptions, so a missing `EXTRACT_MODEL` in the test's namespace degrades it to the heuristic fallback and the cache tests still pass while testing nothing.

  **Two models on one 4 GB card cannot both stay resident** (2.34 + 2.63 GB, plus ASR's 1.25 GB), so a role change evicts the other. That is the intended trade — the cheap high-volume role reloads fast and the expensive one stays warm across a reclassify — but it means a search immediately after a reclassify pays a load. `OLLAMA_KEEP_ALIVE=30m` covers the common case where one role dominates a session.

  **Search rewrite breaches `MEM_SEARCH_LLM_TIMEOUT=45` on a cold load on both models** (granite 65.5 s, nemotron 58.7 s; warm 2.6 s and 6.1 s). This is pre-existing and unchanged by the split, but it is now granite's load rather than nemotron's, and it is the one remaining measurement that argues for a higher `MEM_SEARCH_LLM_TIMEOUT`.

- **The live `.env` set all three chat models to `nemotron-3-nano:4b`** (now four roles across two models, above), and that replaced the `gemma3:4b-it-q4_K_M` recommendation below. It was changed because of a measured defect, not a preference. `phi4-mini` (the interim value, never documented) returned `[]` from the people extractor for *every* window of a 6.3k-char entry that opens with a `## Participants` heading naming six people — the answer was in the first 100 characters. Short inputs worked, so the failure was length-dependent, not a parsing bug and not truncation (`prompt_eval_count=1571` proves the prompt was fully evaluated). On the same entry, same prompt, same request shape, `nemotron-3-nano:4b` returned 20 names including all six participants. Search rewrite (12.5 s warm, inside `MEM_SEARCH_LLM_TIMEOUT=45`) and scope classification (16.2 s, valid `{"client", "context", "related"}`) were both re-verified on nemotron. **The people-extraction prompt needed no change** — the model was the defect. Do not "fix" that prompt.
- **A model swap is not free of re-verification.** The three chat roles have different contracts, and the one that was broken is not the one you would guess. Measure each role against the real input before declaring the swap good.
- **Two chat-model candidates were measured live (2026-12) and rejected** (Nanbeige4.2-3B,
  Tiny Aya Q4_K_M), each re-checked at vendor-recommended parameters, plus a full
  vendor-parameter rerun of every previously tested model and a fictional-sample rerun.
  The full measured record — parameters and their sources, residency/speed, probe
  outputs, verdicts, and the simplified-probe caveat — is in
  [`docs/tiny-model-tests.md`](docs/tiny-model-tests.md). Neither candidate is a swap
  for any role; the arbiter for future candidates remains `model_bench.py` per role.
- **Nemotron echoes the `(none)` context placeholder back as a context value.** This is the third string it (or its predecessor) has lifted out of the client list — see the list at `migrate_client_context.py:689-694`. The guard at `_classify_scope` drops an answered context when the client has no projects, so today this is harmless, but *only because all seven clients currently have zero contexts*. Give one client a project and that branch stops being a no-op.
- **What is not a chat model: `MEM_EMBEDDER_MODEL`.** It must stay an embedding model (`nomic-embed-text`). "Use the new model for everything" is not a safe reading of the chat knobs — pointing the embedder at a chat model silently invalidates every vector already in Qdrant, and nothing errors. Verified in the running container's env, not just in `.env`.
- Merge LLM: `MEM_MERGE_MODEL` defaults to `gemma4:e2b` and is used only for dashboard merge-draft generation; override it if the host GPU cannot run that model

- Scope backfill LLM: `MEM_SCOPE_MODEL` (defaults to the query LLM) classifies unlinked facts/diary entries against existing clients on startup; `MEM_SCOPE_BACKFILL=0` disables it, `MEM_SCOPE_CONCURRENCY` (default 3) caps parallel classifications
- Backups: `MEM_BACKUP_ENABLED` (default 1), `MEM_BACKUP_HOUR` / `MEM_BACKUP_MINUTES` (local server time, default 03:00), `MEM_BACKUP_KEEP` (default 14), `MEM_BACKUP_DIR` (default `<dirname LOG_DIR>/backup`)
- Graph: `MEM_GRAPH_MAX_NODES` (600) caps the records in one graph response, keeping the most connected — see "Build Graph Mode"
- Chunking: `MEM_CHUNK_CHARS` (3000), `MEM_CHUNK_MAX` (16), `MEM_CHUNK_OVERLAP` (200), `MEM_CHUNK_FETCH_MULTIPLIER` (3), and startup re-chunking `MEM_RECHUNK_ENABLED` / `MEM_RECHUNK_LIMIT` (200) / `MEM_RECHUNK_CONCURRENCY` (2) — see "Long Records & Chunking"
- Chat timeouts: `MEM_LLM_TIMEOUT` (default 300, background passes), `MEM_SEARCH_LLM_TIMEOUT` (default 45, search rewrite), `MEM_LLM_CONNECT_TIMEOUT` (default 10) — see "LLM Chat Reliability"
- Chat logging: `MEM_LLM_LOG_CHARS` (default 1000, `0` = sizes only) — how much of each prompt and answer reaches `memory-vault.log`
- Query rewrite cache: `MEM_QUERY_CACHE_TTL` (default 900s) and `MEM_QUERY_CACHE_MAX` (default 256 entries); either `0` disables the cache — see "Query Rewrite Cache"
- Embedding retries: `MEM_EMBED_RETRIES` (default 2) and `MEM_EMBED_RETRY_BACKOFF` (default 1.5, in seconds), `MEM_EMBED_MAX_CHARS` (default 8000) — see "Embedding Reliability"
- Server status widget: `MEM_STATUS_POLL_SECONDS` (default 10), `MEM_STATUS_HTTP_TIMEOUT` (default 8) and `MEM_GPU_EXPECTED` (default 1 — 0 silences the CPU-fallback warning on a host with no GPU) — see "Server Status Widget"
- Live notes: `MEM_ASR_WS_URL`, `MEM_LIVE_MODEL` (defaults to `MEM_EXTRACT_MODEL`), `MEM_LIVE_FACT_LIMIT` (100), `MEM_LIVE_REFERENCE_LIMIT` (12, the backstop on a note's links — see "The note is about the topic"), `MEM_LIVE_CONTEXT_TOKENS` (must track `OLLAMA_CONTEXT_LENGTH`), `MEM_LIVE_MIN_NUM_PREDICT` (1500, a refusal floor), `MEM_LIVE_NOTE_MAX_CHARS` (12000), `MEM_LIVE_WINDOW` (6000), `MEM_LIVE_TOOL_ROUNDS` (3, the tool-round ceiling — see "A pause is a thought"), `MEM_LIVE_TAIL_SILENCE_MS` (480, the pause tail — see "A pause ends the stream") and `MEM_LIVE_UNLOAD_ON_RECORD` — see "Live Notes"
- User vault resolved from a session cookie, `Authorization: Basic`, an access key, or proxy headers — see Authentication
- Sessions and access keys: `MEM_SESSION_DIR` (must be the bind mount, or a container rebuild logs everyone out) and `MEM_SESSION_SECURE` (adds `Secure` to the session cookie; only enable when the app is reached over HTTPS, since the process cannot detect the proxy's scheme and a `Secure` cookie on a plain-HTTP visit is silently dropped). `MEM_SESSION_SECRET` is no longer used to sign anything.
- Admin surface: `MEM_ADMIN_USER` names the one account that may reach the **Service** tab
  (model unload, backup/restore, reclassify, dedup, user management, consistency repair) — every
  one of those is vault-wide or server-wide rather than per-user, so they are gated on a single
  configured name rather than on "whoever is logged in". Empty (the default) means nobody is
  admin and the tab is not rendered at all. The UI hiding is UX: the endpoints enforce it with
  `_require_admin`, which answers 403 with a reason. `GET /api/status` and `/api/status/stream`
  deliberately stay open to every signed-in user — they are read-only monitoring feeding the
  sidebar status widget — and only `POST /api/status/models/unload` needs the admin.
- **The Service tab has three sub-tabs — Users, Models, Data — and they are a UX split only.** One
  `{% if IS_ADMIN %}` wraps the tab button, the page and all three panels; the gate is
  `_require_admin` on every handler. **Do not wrap a sub-tab in its own `{% if IS_ADMIN %}`**: it
  would read as if the panels were separately protected, and a panel that renders for a
  non-admin is a defect the endpoint guard makes obvious only after the fact.
- **A user is three stores, and only one of them is editable.** `credentials` (registered
  signups), `google_identities` (a vault created by a first Google sign-in) and the operator's
  `htpasswd` file. They produce **three different half-worked operations**, which is why
  `_user_table` returns `can_manage` and `can_delete` separately rather than one flag:
  - registered signup — suspend **and** delete;
  - Google-only — **no** credentials row, so there is no `disabled_at` to set and Disable
    404s, while delete still works because it removes the identity link too;
  - htpasswd — neither, and the reason is *not* "no password": the file is mounted `:ro`,
    so a suspend would close the password path and leave the `htpasswd` path working. `manage_note`
    names which of the two reasons applies, because a row with no button and no reason is the
    one an operator cannot act on.
  **A single `can_manage` boolean shipped this wrong** — it offered Disable on a Google-only
  vault and the route answered 404. The review that caught it is why the flag is now split, and
  `test_auth_guard.UserTableTests` pins each case.
- **Deleting an account removes four things and keeps a fifth.** Credentials row, Google identity,
  every access key, every session — **removed**; the vault records — **kept**, and the
  response says so (`vault_records_kept`). All four are removed because they are independent
  credentials: `/mcp` accepts *only* an access key, so dropping the password row alone would
  leave a client reading a vault whose account no longer exists. Two deletions are refused
  outright — the configured `MEM_ADMIN_USER` and the caller's own account — because either leaves the
  deployment with no admin and the only way back is an env edit plus a restart.
- **`enable_credentials` exists because `disable_credentials` had no inverse.** Its
  `AND disabled_at IS NOT NULL` guard is load-bearing twice: without it a re-enable bumps
  `updated_at` on an account that was never disabled, so "last changed" tracks how often
  somebody looked at the table.
- **The consistency checks and repairs return what they log.** `run_consistency_checks`,
  `run_diary_consistency_checks`, `fix_diary_entries` and `sync_orphans` were boot-only and
  log-only, so a graph/vector mismatch was discoverable only by reading `memory-vault.log` on
  the host. Each now returns a report dict **collected alongside the existing log lines**, never
  instead of them ” a version that replaced the logging would lose the boot-time trail for
  no reason. `sync_orphans`'s return goes **after** its summary logging; putting it before left
  three log lines dead.
- **A skipped check is not a clean check.** All four report `{"ok": False, "skipped": ...}`
  when the database is unavailable, and `renderConsistency` prints the skip rather than
  "the stores agree" ” which would be the one thing it could say that is untrue.
- Registration: `MEM_REGISTRATION_ENABLED` (default 0, and it should stay 0 — a route that creates accounts is something an operator turns on). The two methods have their own further requirements: email/password needs `MEM_SMTP_*`, Google needs `GOOGLE_CLIENT_ID` **and** `GOOGLE_CLIENT_SECRET`. Each is checked separately, so turning the flag on is not the same as having a usable form.
- Outbound mail: `MEM_SMTP_HOST`, `MEM_SMTP_PORT` (587), `MEM_SMTP_USER`, `MEM_SMTP_PASSWORD`, `MEM_SMTP_FROM`, `MEM_SMTP_STARTTLS` (default 1) and `MEM_SMTP_TIMEOUT` (20s). `smtp_configured()` needs only host and From, because those are what a signup attempt must have to be worth offering a form at all.
- Sharing: `MEM_SHARING_ENABLED` (default 0), `MEM_SHARE_LINK_TTL_DAYS` (30, blank/0 = never expires), `MEM_SHARE_MAX_RECIPIENTS` (50), `MEM_AUDIT_KEEP_DAYS` (90), `MEM_AUDIT_DB` (default `<dirname MEM_SESSION_DIR>/audit.db`) and `MEM_AUDIT_LOG_OWN` (default 0 — logging an owner's own reads is chatty and adds nothing an owner cannot see in the feed). See "Project / Context Sharing" above.
- Google sign-in (OAuth 2.0 redirect): `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, plus the callback `{BASE_URL}/api/auth/google/callback` registered in Google Cloud. **Both are required** — the secret is what makes the code redemption confidential. Note `test_env_wiring._DECL` had to grow a `GOOGLE_[A-Z0-9_]+` branch: without it a documented `GOOGLE_*` variable silently escapes the "every documented variable reaches the container" test, which is the same class of quiet as an unwired knob.
- `BASE_URL` must include `/mcp` prefix when behind nginx

## Diary Consistency & Auto-Fix

On startup, the lifespan runs in this order:

0. `migrate_client_context()` — Client-category facts → Client nodes, `WORKS_FOR` → `FOR_CLIENT`, Project facts → Context nodes (idempotent, skips migrated users)
0b. `llm_backfill_scope()` — Ollama classifies every fact/diary WITHOUT a `FOR_CLIENT` link against existing clients/contexts and links matches (self-limiting; model can only pick existing names-or-null)
1. `run_consistency_checks()` — Neo4j/Qdrant fact count mismatch, dangling MENTIONS, orphan categories, untitled facts (fact_manager.py, read-only)
2. `run_diary_consistency_checks()` — diary entry count mismatch, dangling MENTIONS, untitled/bad-timestamp entries (diary_manager.py, read-only)
3. `fix_diary_entries()` — sets `name = 'Untitled Diary Entry'` and/or `timestamp = now` on null/empty properties (diary_manager.py)
4. `sync_orphans()` — deletes Qdrant-only points, re-embeds Neo4j-only entries, `DETACH DELETE` orphan categories (fact_manager.py)

Encapsulation rule: diary persistence and consistency logic lives in `diary_manager.py`, not `fact_manager.py`. The server calls both independently.

**A count mismatch logged at steps 1–2 is not data loss.** The checks run *before*
`sync_orphans()`, so by construction they report the work step 4 is about to do.
Production log on a normal boot: `Diary count mismatch — Neo4j: 447, Qdrant: 371`
followed by 76 `in Neo4j only` entries, which are then re-embedded. Read the
mismatch as "step 4 has that many to repair", and the number of `Ollama embed
input too long` lines immediately after it as the ones that cost a retry. It
only becomes a real problem if the same mismatch appears on *every* boot with
the same count, which means step 4 is failing — check for a `sync_orphans` error
below it.

## Scope Reclassification Reliability

The full reclassify (`POST /api/maintenance/reclassify`) and the single-item paths rewrite every `FOR_CLIENT` link. The fixes below each address a way that used to silently produce wrong or missing scope.

- **Evidence snapshot before clearing.** The classifier's strongest signal is the `[client: X]` tag on a neighbouring fact, and those tags come from links the run is about to delete. `_capture_scope_snapshot()` reads the current assignments into memory first, so the signal is constant for the whole run instead of decaying as links disappear. Removing this is what made a long run progressively "forget" earlier items' clients.
- **Being named on an item is not evidence against being its client.** This is the rule to get right, and the direction was wrong twice. The first version said *"a participant's employer is not the client — decide from what the work is FOR"*, reasoned from a handover meeting about a bank's SAP estate. The user corrected the target answer: that meeting **is** EPAM's own engagement, run by EPAM's own architects, so the correct verdict is `EPAM` with **no** project. The shipped prompt says the opposite of the old rule — an item about an organisation's own people, systems and engagement **has** that organisation as its client, and "being named on an item is not evidence against being its client". Do not reintroduce a rule that treats a participant's employer as a disqualifier.
- **A `[own client: X]` tag is who that person is, and it agrees with the item.** The prompt once called a neighbour's tag "the strongest signal available" and told the model to "strongly prefer that client". It now says a MENTIONS/RELATED tag describes the *person*, and that when the item is about that person's employer, the tag **agrees** with the item rather than competing with it. `_scope_tag()` also relabels a `People` neighbour's tag to `[own client: X]`, because a 2b model reads the token, not the prose around it. `ScopePromptTests` pins the sentences: nothing else in the suite notices when a prompt sentence changes, and `cls.prompt` there is `ast.literal_eval`'d because the assignment is a chain of adjacent string literals.
- **The context list order is not a ranking.** An answer chose `PPC` because it is first in EPAM's list. The prompt says so explicitly, because "do not assign a context just because it is the only one available" was already there and the model filled the field anyway. See the guard below — the prompt alone was never enough.
- **A second subject is a `RELEVANT_TO` edge, not a competing `FOR_CLIENT`.** `_classify_scope` now returns a 4th element, `related` — the clients the item is *also* about — taken from the same LLM call, because a host slow enough to need a 300s budget cannot afford a second pass per window. `classify_scope_full` unions it across windows (the same reasoning as the client union) and strips the winner, since an item linked to its own client twice appears twice in a filtered list. `_related_clients_for()` then unions the model's list with every `client_tags_in_text()` tag, resolves each through `resolve_scope_name`, and drops the primary.
- **That is what makes a wrong primary guess survivable.** A neighbour's scope tag is *wrong* as a reason to file an item under that person's employer and exactly *right* as a reason to also link it there — the item really does discuss them. So the tag stopped being an override and became a cross-reference: even when the primary is wrong, the item is still findable under the attendees' employer.
- **A project the item never names is dropped in code, not by prose.** The classifier is reliable about the **client** and unreliable about the **context**: asked for both it fills both. Measured on the 4160-char handover entry, whose text names no project at all, it answered `PPC` in **six** prompt variants — including one that listed an explicit `(undefined)` option first and told the model to prefer it. The system prompt demonstrably reaches the model (without it, or with an unrelated one, it stops returning JSON entirely), so this is not a comprehension failure: it is a bias to complete the field. `context_named_in_text()` in `matching_utils.py` therefore checks the pairing where it is a fact — a project the item never mentions is not the item's project. `_classify_scope` drops such a context and logs it at INFO. It also drops a context that is not on the chosen client's own list (a cross-client pair, from the model taking a project off another line). Verified end-to-end: 3/3 runs now store `(EPAM, None, [])`. **Six prompt variants could not achieve what one token check did**; do not spend another six attempts on prompt wording for this.
- **`RELEVANT_TO` is written on both node types, and on the null-primary path too.** `_link_diary_relevant_to` takes a `label` parameter (it was hardcoded to `DiaryEntry`, so facts silently lost the feature entirely — the worst kind of partial support, because it looked like it worked). Both `_classify_and_link_fact` and `_classify_and_link_diary` call `_write_related_links` **before** their `return False`, because a null primary is exactly when `RELEVANT_TO` is the only signal left. `_write_related_links` swallows its own failures: a secondary association must not turn a correct primary scope into a failed reclassification, and `MERGE` makes a partial write idempotent.
- **Failure is not the same as "generic".** `_classify_scope()` returns `(client, context, related, ok)`. `ok=False` means the LLM call or JSON parse failed; the item is left unstamped so the next boot retries it. Only `ok=True` writes `scopeCheckedSig`. An Ollama timeout used to be recorded as a genuine "this is generic" verdict, permanently marking the item unclassifiable.
- **A hallucinated name is a real null, not a retry.** If the model names a client that matches nothing, the item is stamped (there is no point retrying the same prompt) but the mismatch is logged at WARNING.
- **Name resolution, not exact compare.** LLM answers vary ("Deutsche Bank" for "Deutsche Bank (DB)"). `resolve_scope_name()` in `matching_utils.py` resolves through an evidence ladder — exact → token subset → high token coverage → containment → fuzzy ratio — and always returns the *stored* spelling. It returns nothing when the top two candidates are within `SCOPE_NAME_AMBIGUITY_MARGIN`: an ambiguous winner is worse than no answer because it writes a confidently wrong link.
- **Explicit `Client:` headers are read, not guessed.** `client_header_value()` in `matching_utils.py` handles bold, bullets, heading markers and `:`/`-`/`–` separators, and cuts trailing prose. Keep it in `matching_utils.py` (not `migrate_client_context.py`) so it stays testable without the DB drivers.
- **Clearing is batched and off the event loop.** `clear_scope_links_batch()` / `clear_scope_links_async()` replace one blocking query per item with chunked round trips via `asyncio.to_thread`. The old per-item sync clear stalled the whole server for the length of a run.
- **A list in a MATCH property map matches nothing, and it fails silently.** `clear_scope_links_batch()` reads `MATCH (n {userId: $userId}) WHERE n.id IN $ids` — the id test must be `IN`. It was `MATCH (n {id: $ids, userId: $userId})`, which reads like "n whose id is in `$ids`" and is not: on the right of a property test a list is compared for **equality**, so it matches a node whose `id` literally *is* that list — no node, ever. The query returned `cleared = 0`, which is indistinguishable from "nothing to clear", and because clearing is how a reclassify *overwrites* the previous verdict, every run only ever **added** links. A real entry accumulated two `FOR_CLIENT` edges and an `IN_CONTEXT` left over from answers the classifier had stopped giving, `REMOVE n.scopeCheckedSig` silently never ran, and re-running the reclassify appeared to do nothing at all. **`test_cypher_safety.ListParameterInPropertyMapTests` lints this across every module** and derives the list-valued kwargs from the AST rather than guessing from a plural parameter name, because `where_ids` is a list and `status` is not. Do not reintroduce a list on the right of a property test; the existing test's `assertIn("$ids", query)` passed on the broken query, which is why a behavioural rule needed a lint.
- **`scopeManual` means a human set this scope, and a single-item reclassify is that human changing their mind.** The marker is written by `client_manager._stamp_manual_scope` and read in four places, all as `coalesce(..., false)`. A **bulk** reclassify skips marked items, which is the marker's whole purpose: an unattended run must not silently overwrite a hand-set scope. But the **single-item** path (`_reclassify_single_fact` / `_reclassify_single_diary`, GUI-only) used to raise `ManualScopeError` → 409 as well, and that made the feature a dead end: the only remedy the error could suggest was to clear the scope by hand first, i.e. exactly the destructive step the marker existed to make deliberate. The refusal is now `_clear_manual_scope()`, a `REMOVE n.scopeManual`, and `ManualScopeError` is deleted outright — a per-item reclassify is an explicit request for one item, which is the override.
  - **The marker is cleared *before* `clear_scope_links_async`, and that order is load-bearing.** The reverse leaves a window in which a crash means the item has no scope **and** still carries the flag that makes every later reclassify skip it — unrecoverable without raw Cypher. Marker-first's worst case is merely "no longer protected", which is what the user just asked for.
  - **Every read must coalesce an unset property to false, and dropping it fails silently in three different directions.** `coalesce(n.scopeManual, false)` is not decoration: bare `AND NOT n.scopeManual` evaluates `NOT null` → `null` → **row excluded**, so the *whole vault* is silently skipped; a bare count query under-counts; a bare `RETURN` alias is falsy in Python and only safe by luck. `test_cypher_safety.ManualScopeGuardTests::test_every_scopeManual_read_treats_an_unset_property_as_false` lints every Cypher occurrence and identifies a *write* by shape — preceded by `REMOVE <var>.`, or followed by `=` — because a `SET n.scopeManual = true` and a read of the same property are the same token.
  - **A 409 must say why, and it says it at both ends.** Server-side, `_conflict(exc)` in `gui.py` logs `f"api 409: {type(exc).__name__}: {exc}"` at **INFO** and returns the `HTTPException` — a refusal is the guard working, so ERROR would bury it in real failures, and the reason is data-dependent, so the access log (status only) never had it. Client-side, `apiFail(r)` in `dashboard.html` clones and parses the JSON body into `{status, detail}` instead of rejecting with the bare `Response`, and `toastApiError(e, fallback)` shows `e.detail`. The clone matters: a proxy error page must not be able to replace the status. Both are needed and neither is sufficient — the server's reason was being formatted into a detail and then discarded by the client.
- **A bad item does not abort the run.** Each item is wrapped; a failure increments the `errors` counter and leaves that item unstamped for retry. Items are drained from a queue by a fixed worker pool, not one `gather` task per row, so live tasks stay bounded by `MEM_SCOPE_CONCURRENCY` instead of the vault size.
- **Single-item reclassify touches one point.** `_backfill_qdrant(only_ids={item_id})` restricts both the Cypher and the Qdrant read to that item. The unbounded pass is O(vault) — it scrolls every point in both collections — which made a one-row UI action cost a full-vault scan.
- **Reclassify is scope-only. It must not extract participants.** `_classify_and_link_diary` used to open by calling a *private* copy of people extraction — `_extract_people_names` / `_link_missing_people`, defined right there in `migrate_client_context.py`, with its own `_PEOPLE_SYSTEM` prompt. So "Reclassify scope" in the UI also rewrote `MENTIONS` edges. The twin resolved to `SCOPE_MODEL` while the real extractor, `diary_manager._auto_link_people`, resolved to `EXTRACT_MODEL` — the same task on two models, and the one a reclassify happened to trigger was the judgement model, so every reclassify paid for participant extraction at window-count price (`MEM_SCOPE_TEXT_WINDOW` per window) on top of the classification it was asked for. All five twin functions are deleted. **Do not reintroduce participant extraction into the reclassify path**; its entry points are the save and update paths and the UI's *Extract participants* action, which is also where the `EXTRACT_MODEL` routing lives. The twin's docstring is the evidence for why it was a duplicate: it says the `content[:2000]` prefix was "still here after the twin in diary_manager was fixed", so the divergence was already known and had been papered over rather than removed.
- **Deleting the write is safe because the reclassify only ever read those edges.** `_fast_diary_scope`'s strongest signal is a unanimous client across the entry's `MENTIONS` neighbours, and `clear_scope_links_batch` deletes only `FOR_CLIENT` and `IN_CONTEXT` — so the evidence survives the clear intact. That is the property to preserve: if the scope clear ever grows a `MENTIONS` clause, the fast path loses its input and a reclassify silently drops to the LLM for every entry.
- **An assertion that counts occurrences is asserting on the dead code too.** `test_the_windowing_helper_is_actually_used` read `assertEqual(source.count("text_windows("), 2)` — two, because the twin called it as well as the classifier. Deleting the twin broke a test that was correct about the classifier. The count was never the property; the classifier's own call site is, and it is now asserted by name. **This is the `assertIn`-over-a-whole-file lesson again:** a guard that pins a number pins every contributor to that number, including the one you just deleted, so it fails on correct code and would have kept passing had the twin stayed while the classifier's call was the thing removed. Both halves were re-injected separately to confirm each bites.

- **The client list is JSON, and the header rule was inverted. Both were measured, not preferred.**
  `_classify_scope` used to render clients as `- Deutsche Bank (DB): DB AI Adoption` / `- SAP SE: (none)` and the system prompt told the model an explicit `**Client:**` header was "authoritative — use it and do not override it with content keywords". Production logs then showed both halves failing, and each failure is permanent because the verdict is stamped:
  - `"client": "DB"` — the model's natural abbreviation of a stored `Deutsche Bank (DB)`. `resolve_scope_name` misses it at **every** rung: token containment needs ≥2 tokens on each side, the bare-first-word fallback needs a token of ≥5 characters, and the fuzzy ratio clears nothing. An unresolved name is a real null, so the item was stamped with **no client**.
  - `"client": "Daimler AG (MBAG)"` — taken verbatim from the `## Client:` header of an MBAG RFI. The header names the **end customer**; the vault's clients are the **consulting firms**. Two namespaces, and "authoritative" told the model to echo one into the other's field. Not a stored client → stamped null. The model's own `context: "MBAG"` was the correct signal and was thrown away.

  The client list is now `[{"client": "Deutsche Bank (DB)", "contexts": ["DB AI Adoption"]}, {"client": "SAP SE", "contexts": []}]` — the pairing is *stated* rather than described, and an empty array says "no project" without needing the `(none)` placeholder explained in prose twice. The header rule now says the header is evidence of who the work is **for**, that it usually names the customer, and that it may never be returned by itself.

  Retested against the live model (`nemotron-3-nano:4b`, temperature 0, `think: false` — see Gotchas for why all three matter), five items, scored through the real resolver rules: **client 3/5 → 4/5, context 5/5 held.** The client gain is attributable to the format, not the prompt: the same prompt with the old line format still scores 3/5, and the same format with the old prompt scores 3/5. Only the combination scores 4/5.
  - **The `sapse` item is 4/5, not 5/5, and that is a labelling disagreement, not a defect** — every variant answers `SAP`, because the item is about SAP's own RAM/GRC platform, which is the rule the prompt states ("an item about an organisation's own systems has that organisation as its client"). SAP SE is only named as a participant's employer.
  - **A shorter prompt measured *worse*, and was not shipped.** A 3807→2483-char rewrite of the same rules scored 3/5 client and 4/5 context: it lost a correct context (`MBAG` → `PPC`) and, more seriously, stopped returning nulls — the deliberately generic item came back confidently stamped `EPAM`, where the long prompt correctly returned nothing. Null discipline is the thing to protect here, for the reason above: a null is recoverable and a guess is permanent. `ScopePromptTests` pins the sentences that carry it; do not compress the prompt without re-running the harness above.
- **Relabel the evidence instead of arguing with it in prose.** A reclassify run with the rules above still answered `{"client": "EPAM", "context": "PPC"}` for the handover entry. The entry's own text named no client and no project at all; the only client name anywhere in the prompt was `[client: EPAM]` on the two Enterprise Architects who ran it. Telling the model in prose that the tag was "NOT who the item is about" did not help — a 2b model reads the tag, not the instruction. `_scope_tag()` now renders a `People` neighbour as `[own client: X]`, which states the meaning in the token itself, and `client_tags_in_text` reads both forms so the `RELEVANT_TO` union still works. A prose rule only binds behaviour when the evidence it argues with is not competing for the same token.
- **A null has to be offered as a real answer, and a client with no contexts is not a dead end.** The same entry was stamped `context: "PPC"` — EPAM's first context — when it named no project. The prompt now says plainly that a null is "a real, correct, expected answer" and that it must "never fill a field to avoid leaving it empty", because a null is recoverable and a guess is stamped. Separately, `SAP SE` — whose name the text *does* contain — was never considered as the primary while `EPAM` was, because SAP SE has no contexts and EPAM has three; the prompt now says `(no contexts)` is a normal, valid choice and never a reason to prefer another client. A field the model can always complete is a field it will always complete.
- **The classifier reads the whole item, and the read is recorded.** This is the
  one that is a *correctness* bug rather than a precision loss, which is why it
  deserves its own rule. `_classify_scope` used to receive
  `item_text if len(item_text) <= 1500 else item_text[:1500] + "…"`, and the
  module's own `_extract_people_names` sent `content[:2000]` — the same defect
  the diary save path had already been fixed for. A long transcription is not
  a long document for the *classifier*; it is a 40k-char document whose client
  is named on page three. Because the reclassify verdict is stamped
  (`scopeCheckedSig`), a fragment-fed verdict is not merely wrong for one run —
  it is *permanent*, and no later run re-reads the text. `text_windows()` in
  `matching_utils.py` is the single pure implementation both LLM passes here
  use, and `classify_scope_full()` runs it: a client named by **any** window
  counts, disagreement is settled by most-frequent and then by the earliest
  window, and `ok=False` is returned only when no window found anything *and* at
  least one window failed — so a sibling timeout cannot discard a verdict that
  already has evidence behind it.
- **Do not cap the window count.** `SCOPE_TEXT_WARN_WINDOWS` is a warning about
  cost, deliberately not a limit; a cap would reintroduce exactly the silent
  tail-drop this replaces, just at a larger offset. The cost is one LLM call per
  window and it is only paid on items long enough to need it.

Do not reintroduce byte-exact name matching, per-item synchronous clears, a stamp written on LLM failure, or a prefix slice of the item text anywhere in the reclassify path. `test_matching_regressions.py::ScopeClassificationInputTests` walks the AST for a prefix slice applied to a text carrier — see the "gotcha" below for why it is an AST walk and not a substring search.

## Backup & Restore

`mem-mcp/backup.py` maintains **savepoints** under `BACKUP_DIR` (default `<dirname LOG_DIR>/backup`, i.e. `/app/backup` in Docker with `./mem-mcp-data/backup` bind-mounted there).

- A savepoint is a directory: `manifest.json`, `neo4j.jsonl.gz`, and one `qdrant-<collection>.snapshot.gz` per collection.
- **Ordering is load-bearing.** Qdrant is snapshotted *first*, then Neo4j is exported. A fact written in between then exists in Neo4j but not in the vector snapshot, and `sync_orphans()` re-embeds it. The reverse order strands a fact with no vector and nothing to rebuild it from.
- **Qdrant uses its own snapshot API**; the server-side copy is deleted after download so repeated runs cannot fill the volume. Restore is `DELETE` the collection then `PUT .../snapshots/upload`.
- **Qdrant snapshots are gzipped, and the restore path has two traps.** A chunked long record repeats its whole payload across every chunk, so the raw snapshot is mostly near-duplicate JSON — measured 3% of original on a repeating chunk family. Download streams through `gzip.GzipFile(fileobj=..., mtime=0)` (handed a file object, not a path, so the target's basename is not recorded in the header, and `mtime=0` so two exports of identical data are byte-identical and a diff is meaningful). On restore, `_open_snapshot()` decides by **filename suffix, not manifest version** — a version check would strand every savepoint taken before compression, and the suffix is the only thing on disk that cannot lie. `_upload_name()` **rebuilds** the multipart filename as `<collection>.snapshot` because Qdrant validates the extension and rejects `*.snapshot.gz` outright, after the collection has already been dropped.
- **Neo4j Community has no online backup** (`neo4j-admin database backup` is Enterprise; `dump`/`load` need the DB stopped), so the graph is exported over Bolt and replayed. Relationships resolve endpoints by **business key, never `elementId`** — elementIds are reassigned by any dump/load, so keying on them produces edges that point at nothing after a restore.
- **Temporal properties are type-tagged.** `_encode_value()` writes `{"__t": "datetime", "v": "<iso>"}`; the replay re-applies them with the matching Cypher constructor. Without this, a `ZonedDateTime` returns as a plain string and the corruption does not surface until something queries a date.
- Dynamic relationship types are rebuilt with `apoc.create.relationship()` (APOC is already required by compose).
- After a restore, `_reconcile_after_restore()` re-runs `sync_qdrant_scope()`, `restore_scope_links()` and `sync_orphans()` so the two stores agree again.
- **Savepoints are vault-wide, not per-user** — the Qdrant snapshot API is per-collection and the graph export is a full dump. The GUI session still gates who may trigger one.
- **The scheduler is an in-process task** started in the lifespan (`scheduled_backup_loop()`); the container has no Docker socket, no `neo4j-admin` and no APScheduler. A restart after the scheduled hour waits for the next day.
- **A scheduled run over an unchanged vault takes no savepoint.** `vault_fingerprint()` reads the newest `updatedAt` per label plus that label's count, plus the relationship total, and the loop compares it with the fingerprint stored in the newest *complete* `manifest.json`; on a match it logs `backup: skipped — no data change since the last savepoint` at INFO and continues, which also leaves retention untouched because no directory was created. Four things about it are deliberate. It is built on **`updatedAt` stamped at both ends of every write and every link**, because that is what makes a reclassify visible — it rewrites `FOR_CLIENT` / `IN_CONTEXT` edges without touching a content property — and stamping both endpoints means a same-count edge move still moves a stamp. The **counts ride in the same entry** because a delete stamps nothing, so only the count catches it. The **relationship total is read separately** as a second net. And an **unreadable fingerprint is empty and never matches** (`fingerprint_matches` returns False for either side empty), so a store that cannot be read takes the savepoint instead of silently skipping it — a backup that stops happening is the one failure nobody sees. The skip lives in `scheduled_backup_loop` only: `POST /api/backup/run` is an explicit request and `run_backup` never compares. Failed and incomplete savepoints are never used as the baseline (their manifest was written before the snapshot), and no "last checked" marker is carried across a restore — the comparison is recomputed each run, so a restore that lands older data simply takes the next savepoint. **Consequence for every new write path:** a write that does not stamp `updatedAt` is invisible to this check, so the vault can go unsaved indefinitely with nothing in the log to say so. The fingerprint used to hash node and relationship content instead; that was measured as excessive — one full scan of the graph per scheduled run — and replaced.
- **Savepoints are never watched on a timer.** The panel fetches once on initial load (deduped via `savepointsLoaded`/`savepointsInFlight`), again on manual refresh, and otherwise only while a job is actually in flight. `startBackupPolling()` arms a 2.5s interval; the first terminal state read calls `stopBackupPolling()`, so an idle vault makes no requests.
- **`renderBackupStatus()` must stay a pure renderer.** Completion side effects live in `applyBackupCompletion()`, reached only from `backupTick()` and guarded by `backupSettled`. A `render*` function that re-fetches its own input is a loop: `renderBackupStatus('done')` → `loadSavepoints()` → `renderBackupStatus('done')` … was measured issuing 500+ requests for a single finished backup.
- `prune_savepoints()` keeps the newest `MEM_BACKUP_KEEP` **complete** savepoints only, so a failed attempt is never promoted into the retention window.

### Maintenance lock and the vault move

`migrate_vault_user.py` is the one rewrite that takes **no** maintenance lock.
Every other job that rewrites the graph in bulk does — see the section below —
and the reason does not apply here: a vault move is operator-initiated and is
expected to be the only thing happening, and it takes a per-user lock for a user
whose lock the running server is not holding. What that costs is precise and
documented rather than fixed: the migration's completeness check compares exact
counts taken before the first write, so a `rechunk_unindexed_records()` or
`sync_orphans()` running against either vault mid-migration makes a healthy move
report dirty. Do not run the migration and those background passes at the same
time.

### Maintenance lock

`claim_maintenance()` / `release_maintenance()` in `common.py` are a per-user in-process mutex. Reclassification and backup/restore both rewrite large parts of the graph; running them together interleaves the writes. Every maintenance job takes the lock when it starts and releases it in a `finally` block, and the API answers `409` with a human-readable reason when it cannot.

The scheduled backup is the one exception: it is vault-wide, so there is no single user whose lock it could take. `scheduled_backup_loop()` calls `active_maintenance()` first and defers by `_RETRY_SECONDS` if any user holds the lock. Keep it that way — calling `run_backup()` directly from the scheduler would snapshot a graph mid-reclassify.

## Moving a Vault Between Users

`mem-mcp/migrate_vault_user.py` hands everything belonging to one vault user to another. It is a **dry run unless `--apply`** is passed. **Take a savepoint first.** Hard rules: client/context ids are derived in **`scoped_ids.py`** — do not re-inline the `uuid5`; Qdrant is written first and its scope retarget goes before the re-own; the run ends with a verification pass and **exits non-zero if it is not clean**; no vault names belong in this repository. The full account (four stores, refusal conditions, pagination, id remaps, the seven dirty conditions) is in [`docs/vault-migration.md`](docs/vault-migration.md).

## Long Records & Chunking

One embedding vector over a long fact or diary entry is a lossy average of the whole document: a query about a detail in the middle scores poorly against everything else. `mem-mcp/chunking.py` splits a long record into several vector points instead. It is dependency-light (no DB drivers) so it is unit-testable on its own, like `matching_utils.py`.

- **Chunk 0 keeps the record id.** Every existing id-based path keeps working for chunk 0, and a record short enough not to chunk is written byte-identically to before, so existing data needs no migration. Chunks 1..N-1 get deterministic ids from `chunk_point_id()` (`uuid5` under a pinned `CHUNK_NS`), which makes a rewrite idempotent instead of accumulating orphan points.
- **Every chunk carries the full record payload**, plus `parentId`, `chunkIndex`, `chunkCount`. The scope/category/keyword filters are evaluated against the payload at query time, so a chunk with a partial payload would be invisible to those filters.
- **Only chunk 0 carries `text`/`content`.** Chunks 1..N-1 carry `chunkText` and omit the full text entirely, so a search that forgets to hydrate cannot return a fragment as if it were the whole record. Hydration is a single batched `retrieve` per search.
- **`parent_of(point_id, payload)` is the only correct way to get a record id from a Qdrant point.** Every reconciliation pass must use it. Raw `str(point.id)` is wrong in both directions: chunk ids would look like orphans, and a delete would leave the rest of the family searchable.
- **Search collapses a family to its best chunk.** Results are keyed by parent and a record appears once. Because a chunked record contributes N points to every vector query, `fetch_limit` is multiplied by `CHUNK_FETCH_MULTIPLIER` (default 3) — without it a single long entry can occupy the entire top-N window and no other record is ever returned.
- **An update deletes the old family before upserting.** Shortening a text produces fewer chunks, and the leftover high-index points would keep answering for text that no longer exists. `replace=True` does this, and it happens *after* all chunks are embedded so a rejected embed leaves the previous version searchable.
- **Scope is a property of the record, not the point.** `_backfill_qdrant` diffs per record and writes to every point of the family; `restore_scope_links` links once per record. Keying either by point id makes every chunk mismatch and silently strips the scope keys, which then surfaces as searches returning facts the user filtered out.
- **The same rule applies to a manual scope change, and to deleting a client or context.** `db_set_fact_scope` / `db_set_diary_scope` in `client_manager.py` patch and drop `clientId`/`contextId` in Qdrant, so they resolve the family through `_scope_targets()` first. Addressing one point by the record id is chunk 0 only, which is why it looks right until a record is long enough to chunk. `_drop_scope_payload` is the sharper version of the same trap: `db_delete_client` / `db_delete_context` pass it **record** ids read out of Neo4j, so passing them straight through would leave chunks 1..N-1 holding a `clientId` for a node that was just `DETACH DELETE`d — the record keeps answering a client-filtered search for a client that no longer exists. It expands them through `_scope_targets()` too.
- **Chunk ids are derived, never stored as an index.** The count of points for a record is discovered by scrolling on `parentId` (`find_chunk_family`). Deriving it from `chunkCount` would need the payload, which is gone by the time a delete runs, and a stale `chunkCount` would orphan points.
- `MEM_CHUNK_CHARS` (3000), `MEM_CHUNK_MAX` (16), `MEM_CHUNK_OVERLAP` (200) and `MEM_CHUNK_FETCH_MULTIPLIER` (3) tune it. `CHUNK_MAX` is a *call budget*, not a coverage limit: when honouring it would drop the tail, `chunk_limit()` raises it to whatever keeps every part inside the embed ceiling. Silently abandoning the end of a document is the failure mode chunking exists to prevent.

Existing long records are converted with `python mem-mcp/reindex_chunks.py --dry-run` first, then without. It is idempotent and skips anything already chunked.

**Startup re-chunking does the same work automatically.** `rechunk_unindexed_records()` in `fact_manager.py` runs as a background task in the lifespan, *after* `sync_orphans()` so the two stores are already consistent. Two filters keep it cheap, and both matter: a record is only a candidate if it is **large enough to split** and **not already chunked**. Re-chunking an already-chunked record costs one embedding call per chunk to rebuild identical vectors, so `_chunked_record_ids()` reads the whole collection's chunk state in a single scroll rather than one lookup per candidate, and it returns `None` on failure — an empty set there would make every large record look un-chunked and rewrite all of them on every boot. Candidates are sorted longest-first so a boot that hits `RECHUNK_LIMIT` spends it where recall is worst, and the remainder is left for the next restart rather than started and abandoned. A failed record is counted and the run continues. Tunables: `MEM_RECHUNK_ENABLED`, `MEM_RECHUNK_LIMIT` (200), `MEM_RECHUNK_CONCURRENCY` (2).

## Embedding Reliability

`get_embedding()` in `common.py` is the single choke point for every vector write, and Ollama fails it more often than the rest of the stack: a model still loading, a GPU under memory pressure, or a busy container behind a rolling restart. A bare `raise_for_status()` turns any of those into a `httpx.HTTPStatusError` whose only text is `500 Internal Server Error` — the operator learns nothing about whether the model is missing, the host is OOM, or the route moved.

- **Two routes, legacy first.** `("/api/embeddings", {"model","prompt"})` then `("/api/embed", {"model","input"})`. Both response shapes are accepted (`{"embedding": [...]}` and `{"embeddings": [[...]]}`). `ollama/ollama:latest` is unpinned in compose, so the surface can genuinely shift between deploys — a 404 on the legacy route drops straight through to the modern one instead of burning retries on a 404 that will never recover.
- **Retry only what can recover.** `_EMBED_RETRY_STATUS` is `408/409/429/500/502/503/504`; backoff is `EMBED_RETRY_BACKOFF * attempt`. A `400`/`404` (missing model, bad request) is not retried on that route — it moves to the other route and then fails.
- **Log the reason, not the status.** `_ollama_detail(resp)` prefers Ollama's own `{"error": ...}` body and falls back to the raw text. Without this, the traceback said `500` and nothing else. The reason is carried in `last_detail` and surfaced once in the terminal error, not per attempt — see the logging policy below.
- **An over-long input is a length error wearing a 500.** Ollama answers `the input length exceeds the context length` with HTTP 500, so it looks retryable and the loop re-sent the same oversized text five times before failing with a message that never mentioned length. `_is_input_too_long()` classifies it as deterministic: the remedy is a *smaller input*, not another attempt, so the text is halved and re-sent with no backoff. Do not reclassify these hints as transient — that is what made the second production incident take five requests and still fail.
- **Truncation keeps head and tail.** `_truncate_for_embed()` cuts to `EMBED_MAX_CHARS` and keeps 75% from the front and the rest from the end, with the `\n...\n` marker counted *inside* the budget. A transcription puts the subject at the top and the conclusions at the bottom, and a search query is far more likely to match the tail. The marker being inside the budget is not cosmetic — measuring it showed a 1000-char budget producing 1005 chars, which defeats the point of a ceiling.
- **`EMBED_MAX_CHARS` is a budget, not the model's actual ceiling.** Ollama enforces a real token limit below it, so a record that passes the budget check can still be rejected as too long. Production log: an 11189-char input was refused and only 6000 was accepted, which puts the real window at ~2048 tokens — about 2000 tokens of English. The default is **8000** for that reason, and the old 12000 was over budget for this model. The shrink ladder absorbed it, so nothing was lost, but every long record paid a rejected request first. The two log lines to compare are `input is N chars, over the 8000 budget — truncating` (budget hit) and `Ollama embed input too long on /api/embeddings (N chars) — retrying with` (the real ceiling is below N). `chunking.EMBED_CEILING` reads the same variable and **must keep the same default** — it sizes chunk parts, so a mismatch would size every chunk for a ceiling the embedder refuses.
- **The cache key stays the original text.** Truncation is a transport detail; keying the cache on the truncated form would let two different long facts that share a prefix collide, and a search query that truncated onto a stored fact's prefix would get that fact's vector back as its own answer.
- **Final failure is a `RuntimeError`** naming the model and quoting the reason plus the `docker exec ollama ollama pull <model>` fix. Nothing upstream catches `httpx.HTTPStatusError`, so the exception type change is safe.
- **A tag is part of the model's name, and `MEM_EMBEDDER_MODEL` usually omits it.** Ollama reports `nomic-embed-text:latest` in `/api/tags`, so `model in installed` never matched and `ensure_ollama_models` re-pulled a 274MB embedder on every boot (23 times in the week it was found). `_ollama_model_matches()` treats a tagless name as satisfied by `:latest` or `:any`, while a name that *does* carry a tag must still match that tag or `:latest` — `qwen3.5:0.8b` must never be satisfied by an installed `qwen3.5:2b`, or the vault is silently embedded with a different model than configured.
- **The log level is a contract, not cosmetics.** Embedding is the high-volume path — one call per query variant per search, plus one per write — and production runs at `LOG_LEVEL=WARNING`. Per-attempt failures and retries are `DEBUG`; **input-too-long is `WARNING`** (rare, and it means the stored vector is lossy); **a failed embed is `ERROR`, logged once**, carrying Ollama's own reason and the `ollama pull` fix. `WARNING` is reserved for chat/LLM traffic. Emitting a `WARNING` per embed call buries the chat traffic that the level exists to surface. `test_embedding_reliability.py` asserts all three of these.
- **A failed embedding never leaves a half-written record.** Every write path (`db_add_memory`, `db_update_memory`, `db_save_diary`, `db_update_diary`) embeds and upserts to Qdrant *before* it writes Neo4j, so a raise means the write never happened — the user gets an error, not a record with a missing vector. It also means the two stores never disagree about the text. `db_update_diary` had the two steps the other way round and left Neo4j holding text the vector store could no longer find; `WriteOrderingGuardTests` now asserts the order against the source, because nothing about that failure is loud. Do not call `get_embedding()` directly on these paths — route it through `_upsert_fact_points`/`_upsert_diary_points` so the guard covers it and the chunk family is handled.

Tests for all of the above live in `mem-mcp/test_embedding_reliability.py`. `common.py` cannot be imported without the DB drivers, so that file lifts the real functions out of the source with `ast.get_source_segment` and execs them against stubs — it tests the shipping code, not a copy of it.

## Query Rewrite Cache

`rewrite_search_query` is on the critical path of every search and costs one LLM call — measured at 12.5 s warm on `nemotron-3-nano:4b`, tens of seconds on a slower quant. It is the one expensive call in the request path whose answer does not depend on the contents of the vault: its inputs are `(query, category, client, context, expand)`. Repeating a search therefore re-asked a settled question and got a slightly different answer each time, which is a worse property than being slow.

- **Cache the rewrite, not the results.** Qdrant answers change as the vault changes; a cached result list would be a correctness bug. The rewrite is pure over its inputs.
- **Only a real answer is cached.** The `_expand_query` heuristic fallback and the exception path are deliberately not stored. A timeout is transient, and pinning the degraded result for the TTL would turn one slow call into a permanently worse search. `test_matching_regressions.RewriteSearchQueryCallSiteTests` pins this by counting LLM calls, not by reading the source.
- **Both paths out of the cache return a copy.** `list(cached)` on the read path, and `list(variants)` on the write path — the list handed to `put()` *is* the cached object, so returning it directly let the first caller's in-place append rewrite what every later search saw. That was a real bug, caught by the call-site test, and the two copies are the fix.
- **`TTLCache` uses an injectable clock.** Expiry is testable without sleeping, so the TTL boundary is pinned exactly instead of raced. It expires on *read*, not only on write: a cache that evicts only on write still holds the memory of every query ever asked, which is the thing the bound exists to prevent. Eviction is oldest-first for free, because `put` re-inserts at the end of the dict.
- **The key normalizes `None` and unhashable parts.** Filters are optional strings the caller does not control; a stray list raising `TypeError` on the lookup path is a 500 the caller can do nothing about.
- `TTLCache(ttl<=0)` or `max_entries<=0` is inert rather than unbounded — a cache that cannot expire must not retain entries.
- `TTLCache` is not thread-safe by design. It holds values derived from a model call, never authoritative state, so the worst a lost update costs is one extra LLM call.

## LLM Chat Reliability

`get_llm_response()` in `common.py` is the single choke point for every chat call. It is the *other* Ollama path and it failed differently from the embedding one: not a bad status code, but a call that simply never came back.

A reclassify returned `503 Service Unavailable` and was read as "out of memory loading the model". It was neither. The log held the request line, then a **60.07s gap**, then the next request — the signature of `httpx.AsyncClient(timeout=60.0)` firing. The reclassify had *not* failed: `classify_scope_full`'s per-window `except` caught the failed window, set `ok=False`, and the entry was left unstamped for retry, then the next window succeeded. The 503 the user actually saw came from their **second click** hitting the maintenance lock held by the still-running first. Nothing about that was visible.

- **The read budget is its own knob, and it is not 60s.** `LLM_TIMEOUT` (`MEM_LLM_TIMEOUT`, default **300**) for background passes; `SEARCH_LLM_TIMEOUT` (`MEM_SEARCH_LLM_TIMEOUT`, default 45) for the search-query rewrite, which sits between the user and their results and must not inherit the background budget; a per-call `timeout=` argument for anything else. The measured reason: a 4420-char prompt took **46s** on `qwen3.5:2b` on the production host. A 60s cap is not a safety margin on a machine doing CPU inference, it is a coin flip.
- **Connect stays short and independent.** `LLM_CONNECT_TIMEOUT` (10s) so a genuinely dead Ollama fails fast instead of burning the full read budget first. It is a separate argument to `httpx.Timeout`, not the same value.
- **A chat timeout used to write nothing at all.** The request line was logged at WARNING *before* the call and the response line only *after* it returned, with no `except` in between — so a timeout was indistinguishable from a request that never happened, which is why this took a log dive to explain. Every failure mode now logs at ERROR with the model, the prompt size, the elapsed time and the knob to turn, and raises `RuntimeError` naming the remedy. Nothing upstream caught `httpx.ReadTimeout`, so the type change is safe.
- **A call may pass its own sampling, and the live-note rewrite has to.** `get_llm_response(..., options={...})` merges over the default `{"temperature": 0.0}`, with the caller's keys winning — including temperature, or a retry would be the same greedy decode again. Greedy is right for short JSON answers and wrong for the one call that rewrites a long Markdown document, where `granite3.3:2b` looped until Ollama aborted with `{"error":"prediction aborted, token repeat limit reached"}` (HTTP 500, which reads like a service failure and is not). See Live Notes → "A rewrite that repeats itself is a decoder failure".
- **An empty answer is logged, not raised.** A model that loads and then produces nothing is the memory-pressure shape the user suspected — and it used to return `""` in total silence while callers fell back to the raw query or to no keywords, so the vault quietly got worse. Raising here would break those deliberate fallbacks and turn a degraded search into a failed request, so the fix is the ERROR line, not an exception. Keep it that way: *log* the empty answer, never throw on it.
- **The log carries the content, not just the size.** `prompt_chars=3572` tells you a call was big; it does not tell you what the model was shown or what it said, so a mis-scoped or hallucinating verdict could not be checked without reproducing the call. `_llm_excerpt()` adds `system=`, `prompt=` and `content=` (and the raw `body=`) capped at `LLM_LOG_CHARS` (`MEM_LLM_LOG_CHARS`, default 1000), with `…+N more chars` so the total is still known. It **escapes newlines, tabs and backslashes** — prompts are multi-line by nature, and a raw newline in a `RotatingFileHandler` record makes one event span several lines, at which point `grep` reports a fragment as if it were the whole message. `MEM_LLM_LOG_CHARS=0` restores sizes-only, and that is a privacy switch, not an "unlimited" one: this writes entry and meeting text into the log file. The 1K cap is per field, not per line, so a 40k-char entry cannot put 40k chars on a reclassify line.
- **A labelled call logs Ollama's own timings at INFO, and that is the prompt-cache receipt.** `get_llm_response(..., label="extract_diary_keywords window 1/2")` writes one INFO line:
  `[extract_diary_keywords window 1/2] prompt=1200 tok in 3.2s (375 tok/s), answer=40 tok (prompt_chars=7650, ~2550 tok)`. Only the extraction calls pass a label, and an unlabelled call writes nothing, so this cannot bury chat traffic. `prompt_eval_count` is what Ollama *actually evaluated*: a count well below `prompt_chars / 3` means the KV prefix was served from the cache, and a full count means it diverged — which is how the interleaved diary extraction ("Diary Keyword Extraction") is verified in production. The render is guarded by `try/except` and the line is only written when `_ollama_timing` produced something: it parses a body the model has already answered with successfully, and a diagnostic that can 500 a save is worse than no diagnostic.
- **A 503 must say why.** All 44 `except RuntimeError` handlers in `gui.py` route through `_service_unavailable(e)`, which logs the reason before building the response. The detail used to be formatted into an `HTTPException` and discarded: the access log recorded the status and nothing recorded the cause. "Another maintenance operation is running" and "Ollama timed out" are completely different problems, and the most informative message in the codebase was the one that never got logged. Do not reintroduce a bare `raise HTTPException(status_code=503, detail=str(e))` — `ServiceUnavailableLoggingTests` checks for it.
- **A 503 from a single-item reclassify is usually a lock collision, not a failure.** `reclassify_single_*` holds the per-user maintenance lock for the whole run and releases it in a `finally`. With the windowing above, a reclassify is several LLM calls at tens of seconds each, so a second click is very likely to arrive while the first is still running and get an instant 503 with `"Another maintenance operation (backup/restore/reclassify) is running"`. Read the lock message as "the first one is still going", and check whether it completed before assuming the reclassify failed.

**A degenerate answer is a decoder failure, and extraction did not retry it.** `get_llm_response` defaults to `temperature: 0.0`, which is right for a short answer out of a long prompt and is also the decode that can lock into a loop. On 2026-10-28 `granite3.3:2b` answered a named-entity window with `" A A A A A A …"` to `done_reason: "length"`, answered two scope-classifier prompts with `content: ""` and `done_reason: "stop"` after `eval_count: 1`, and aborted two more with `{"error":"prediction aborted, token repeat limit reached"}` (HTTP 500). The model answered every time, in 15–70 s — but every failure produced an **empty window**, and the extractor logged it at DEBUG, so what reached the user was "granite is unresponsive on name extraction" while the log held the 500 that caused it.

`get_extraction_response` in `common.py` is the fix, and it is deliberately *not* a change to `get_llm_response`:

- `EXTRACT_SAMPLING` adds `repeat_penalty: 1.15` / `repeat_last_n: 256` at temperature 0, so the normal path stays reproducible and the penalty only breaks the tie the loop needs broken. `EXTRACT_SAMPLING_RETRY` is stronger and narrower (`repeat_penalty: 1.4`, `repeat_last_n: 64`, temperature 0.35, `top_p: 0.9`), because a retry at the same settings is not a retry.
- `is_degenerate_answer(text)` catches **both** shapes: empty, and a run of one token repeated past `DEGENERATE_REPEAT_SHARE` (0.6) of at least `DEGENERATE_RUN_TOKENS` (8) tokens. The second matters more than it looks — `" A A A A"` is not empty and is valid text, so every layer above it read it as "the model found no names" rather than "the model degenerated".
- The caller passes `is_good`, and the people extractor passes "this parses to a JSON array". That is what lets a genuine `[]` mean *no people in this window* and pass without a retry, while `A A A` does not.
- `is_repeat_abort()` retries the HTTP 500 too, and **only** that 500: a timeout, a connection error or a missing model propagates on the first attempt, because being asked twice does not improve any of them. Exactly one retry, for the same reason as the live-note path.
- It returns the last answer instead of raising. Every caller already has a deliberate "nothing found here" path, and turning a degraded window into a failed diary save trades a recall loss for an outage. What changes is that the failure is now a **WARNING** naming the window, which is visible at production `LOG_LEVEL=WARNING` — the DEBUG line was the whole reason this looked like an unresponsive model.

**Both hops are guarded, and the second one is easy to miss.** `_extract_people_names` calls the guard per window; the *binding* pass (`resolve_people_candidates`) takes the LLM as a callable seam, and `diary_manager` now hands it `_bind_people_llm` rather than `get_llm_response`. Leaving the second hop bare would have kept the greedy decode on the judgement model for one call per window — the same failure, one layer down, and invisible because it produces "no names bound" rather than an error. `_bind_people_llm` also names `LLM_QUERY_MODEL` explicitly, which is the model that hop was silently inheriting anyway.

Tests live in `mem-mcp/test_llm_reliability.py`, using the same `ast.get_source_segment` lift as the embedding suite. They are behavioural rather than source-shape checks **on purpose**: the defect was the *absence* of a log line, and only a fake client that actually raises can assert that. Reinjecting the old body makes 17 of the 23 fail and drops the recorded ERROR lines from 1 to 0. `ExtractionDecodeGuardTests` extends the same harness to `get_extraction_response`, and its `_load(..., extra=...)` parameter exists because the guard's sampling dicts and threshold constants are module **assignments**, not functions — they have to be lifted alongside it or the exec'd copy raises `NameError`. Note that a helper this well covered is still not a guard on its call site: `PeopleExtractionCallSiteTests` in `test_people_extraction.py` pins that `_extract_people_names` calls the guard, because reverting that one line restores the looping decode and leaves every `ExtractionDecodeGuardTests` green.

## Server Status Widget

A status strip pinned to the bottom of the left rail of the **Memories**, **Diary**, **Graph** and **Live notes** tabs, and a full model panel on the admin-only **Service** tab, both fed by one snapshot pushed over SSE from one poller. It answers the question the "must say `100% GPU`" rule in Critical Config keeps needing answered, and it puts an unload button where the model it evicts is named.

- **One poller for the process, not one per browser tab.** `status_monitor.broadcast_loop(mem.fetch_ollama_status, mem.STATUS_POLL_SECONDS)` is started in the `server.py` lifespan and cancelled with the other tasks. `GET /api/status/stream` subscribes; `GET /api/status` returns the stored snapshot (and probes once on the cold path). N tabs must not mean N polls of a GPU that is already contended.
- **The change fingerprint excludes the wall clock, and that is the whole design.** `status_monitor.signature()` covers `ok`, `version`, `error`, `warnings`, `maintenance` and the per-model state — and deliberately *not* `checked` or `expiresAt`, both listed in `VOLATILE_SNAPSHOT_KEYS`. Fingerprint the snapshot wholesale and every poll looks like a change, so the widget is rewritten six times a minute to say nothing; fingerprint too narrowly and a model that loaded never appears. The keep-alive countdown is therefore a **client-side timer over an absolute timestamp** (`fmtEta` + `updateEtas`), not part of the pushed state. Do not move a timestamp into the signature.
- **`/api/ps` has no processor field, so the label is recomputed.** `processor_label(size, size_vram)` applies the rule `ollama ps` prints (no VRAM → `100% CPU`, VRAM covers the model → `100% GPU`, otherwise a split, **CPU share first**). This is the widget's real payload: AGENTS.md's only reliable GPU check, made visible without `docker exec`.
- **Only a resident model gets a label.** Deriving it from an installed model's byte count paints every cold model `100% CPU`, which reads as a model running on the processor — and hides the one thing the widget exists to show. `resident` and `installed` are separate fields and both matter: a configured model Ollama has never heard of is the state an operator most needs to see.
- **A CPU fallback is named, because the label alone does not say what happened.** `100% CPU` is a true statement about a model with `size_vram = 0`, and it is exactly what an operator asked to see — but it is also what a *correct* CPU-only host looks like, so the snapshot appends a warning per resident model with no VRAM (`cpu_fallback_warnings` in `status_monitor.py`) naming the model, `docker exec ollama ollama ps`, and the `ggml_cuda_init` / `device lost` lines to look for. It is gated by **`MEM_GPU_EXPECTED`** (`common.GPU_EXPECTED`, default 1): set it to 0 on a host with no GPU and the strip stays quiet, which is the difference between a warning and noise. Three exclusions are deliberate — a **split** (`49%/51%`) is a slow card and not a fallback; a **cold** model is not reported, which is the "only a resident model gets a label" rule again; and an unknown `size` is not reported, because a payload whose shape we do not recognise is not evidence. The note is part of the snapshot and therefore of `signature()`, so it pushes once rather than on every poll. `CpuFallbackWarningTests` **calls** `build_status` for all four shapes, and `test_the_configured_gpu_expectation_reaches_the_snapshot` drives `fetch_ollama_status` instead, because a helper that is tested and never handed its flag is exactly the defect a helper test cannot see.
- **A failed route degrades the widget; a failed service kills it.** `fetch_ollama_status` records a non-200 or an unparseable body as a `warnings` entry and keeps `ok=True`, and sets `error` only when a transport failure means nothing answered. The alternative is a moved route painting the whole service down, or a broken route hiding behind a green light.
- **Unloading is `keep_alive: 0` and nothing else.** There is no DELETE in Ollama's API. A model that is not resident answers 200 and does nothing, so `api_unload_model` **validates the name against the live snapshot first** and 400s with the real names — otherwise a typo is an operation that reports success and changes nothing. It then re-probes and broadcasts rather than patching the snapshot locally: what actually left VRAM is Ollama's answer, not our assumption about it.
- **`publish()` answers whether it changed, not what the snapshot is.** `_status_snapshot` in `gui.py` therefore calls it and *then* reads `last_snapshot()` back; assigning the return value hands the caller a `True`, which surfaces two lines later as an `AttributeError` in a different endpoint. `StatusEndpointTests` runs it, because the line reads correctly on its own.
- **Subscriber queues are bounded to one and evict the oldest.** A widget one tick stale is much cheaper than a poller wedged on a browser that stopped reading. The SSE generator also sends a `ping` every 15s, because an idle stream is the normal case and a proxy in front of the app closes it without one. The browser keeps a 30s `GET /api/status` poll running *only* while `readyState !== OPEN`, so a proxy that keeps dropping the stream cannot leave a frozen widget that still looks live.
- **The widget is pinned inside the rail, not below the layout.** Each rail is a flex column with `overflow: hidden` and the widget is `flex: 0 0 auto; margin-top: auto`. A strip *under* `.memories-layout` pushes the page past `height: calc(100vh - 140px)` and makes a three-pane reading screen scroll — which is the one thing that layout avoids. `.memories-sidebar` consequently became `overflow: hidden` and its scroller moved to `#categories-sidebar` (with `flex: 1 1 auto`, not a zero basis — same trap as the mobile panes, in miniature). `StatusWidgetLayoutTests` pins the placement, the rail structure and the absence of a sibling strip.
- **There are four copies, and no JS knows the count.** Every copy is an empty `<div class="srv-status" data-srv></div>`; `renderServerStatus` fills them with `document.querySelectorAll('.srv-status')` and `updateEtas` does the same for `.srv-eta[data-eta]`, so adding the Live notes rail was one line of markup and no code. **Query by class, never by id** — a duplicated id would be silently dropped from the second element and only some rails would ever show a status. `data-srv` is not read by anything and never was.
- **The Live rail is an `<aside>`, which the layout test could not see.** `_rail_markup()` matched `<div class="…">` only, so adding `.live-sidebar` to `_RAILS` while it still did would have reported "not found in the template" for a widget that was present. It is now `<(div|aside) …>` closed by a matching backreference, and `_RAILS` names four rails. The "no sibling strip" test covers `.live-layout` too. Re-injecting the old markup fails the widget assertion with the rail named, and the Live rail's existing `display: flex; flex-direction: column; overflow: hidden` already satisfies the rail rules — so the strip needed no new CSS at all.

## Gotchas

- Qdrant not accessible from host—interact via app only
- Long timeouts (600s) for LLM operations—don't timeout-hunt
- Collection named `ea_memories` (hardcoded in memory.py)
- **A knob in `.env.example` that is not in the compose `environment:` block does not exist.** Docker Compose passes only the variables listed on a service, so a documented variable that is missing from that block is unreachable: it sits at its code default forever and editing `.env` does nothing. **24 documented variables were in exactly that state**, including `MEM_LLM_TIMEOUT` — shipped in `514e184` as the fix for the hardcoded 60s chat timeout, documented in `.env.example` and Critical Config, and genuinely untunable. Nothing errored: the app started normally, the default applied, and the only symptom was "I changed the env and nothing happened", which is indistinguishable from a caching problem. `test_env_wiring.py` derives the variable set from `.env.example` rather than hardcoding it, so a newly documented knob is covered the moment it is documented. Add a new knob in **both** files, with an inline `${VAR:-default}` so the effective value is visible in one place.
  - **Two `os.getenv` forms, only one of them dangerous.** `os.getenv(NAME, "fallback")` returns the empty string when the variable is present-but-empty, so a bare `${NAME}` in compose defeats the code's own default; `os.getenv(NAME) or "fallback"` treats empty as absent and is safe. The first version of that test asserted every bare interpolation was a crash, which was **false** — `LLM_QUERY_MODEL`, `MEM_SCOPE_MODEL` and `BASE_URL` are all the safe `or` form, and `BASE_URL`'s fallback is literally `""`. The assertion had to be narrowed to the two-argument form with a non-empty fallback before it said anything true.
  - **The two files also fail in opposite directions when a test is copied out of tree.** `test_env_wiring.py` and `test_mobile_layout.py` both resolve their inputs relative to their own location and walk up a directory, so a scratch copy needs the real layout (`mem-mcp/test_*.py` plus `.env.example` one level up). Running the copy in a flat directory produced 6 `FileNotFoundError`s that read exactly like a suite failing on the defect.
- **A middleware that is registered last is the outermost, and the outermost is
  the one that answers first.** `web_app.add_middleware(CORSMiddleware,
  allow_origins=["*"], allow_credentials=True, allow_headers=["*"])` looked
  like a permissive default and was a cross-origin hole: Starlette inserts at
  position 0, so it wrapped `auth_guard` and `McpAuthGuard` both. Combined with
  the unverified-Basic gate below, any page could read and mutate a named
  user's vault from the victim's browser — and `SameSite=Lax` does not help,
  because the attack used a header, not the cookie. The MCP copy of the same
  middleware is *inside* `McpAuthGuard` and has always been fine, which is the
  part that makes this easy to misread: two identically-configured middlewares,
  one safe and one not, differing only in where they sit.
- **A decoded credential is not a verified one, and the difference is invisible
  in the code.** `if ":" in decoded: return decoded.split(":", 1)[0]` reads like
  an auth check. It is a *parse*. The same function had been reviewed, shipped,
  and exercised by a live GUI for a long time with the password discarded on
  the next line, because the interesting line was the one returning a string
  and the discarded one was the point. It is the same class of bug as the
  `MATCH (n {id: $ids})` list-comparison one below: the code looks like it
  asserts something and in fact only parses it. When a function *extracts* an
  identity, ask what verified it, and if the answer is "the caller", check that
  every caller has a guard above it — `/gui` had none.
- **An allow-list entry with no route behind it is a trap, not dead code.**
  `/api/ping` was allow-listed for unauthenticated access with no such handler
  in the codebase. It is a loaded gun aimed at whoever eventually writes a
  health endpoint, and the natural way to write one is to match the existing
  list. Delete the entry rather than leaving it documented.
- **A substring guard on source is not a guard, and it will pass on the bug.** `ScopeClassificationInputTests` forbids a text prefix slice like `item_text[:1500]`. Written as `assertNotIn("item_text[:", source)` it matched the *docstring I had just written*, which quotes the very slice it forbids — so the guard reported green on the file that contains the bug. It also failed to bite when the bug was genuinely re-injected, because I had checked `slice.lower` when `text[:N]` slices the **upper** bound. A blanket "no numeric prefix slice" rule then failed on the legitimate `kws[:10]`, a deliberate cap on a keyword list. What actually works is an `ast` walk for a `Slice` with `lower is None` and a numeric `upper`, applied only to names in a declared set of text carriers — docstrings are `ast.Constant` and cannot trip it. Related: `assertNotIn` over a whole 2500-line file makes unittest echo the entire file into the failure output; use `assertFalse(needle in src, msg)`. The same applies to `assertIn` over a single *function* — `ResolverInputTests` dumps kilobytes of source unless it uses `assertTrue(needle in segment, msg)`.
- **`assertIn(needle, query)` asserts the needle is somewhere, not that it is where it must be.** This is the same lesson as the substring guard above, in a different place, and it hid a production bug for days: `ClearScopeQueryTests` asserted the batch clear contains `"$ids"`, which the broken query `MATCH (n {id: $ids, userId: $userId})` satisfies exactly. The parameter was present; it was in the wrong clause, on the wrong side of a property test, where a list is compared for equality and therefore matches nothing. Any guard that checks a token appears is checking the token, not the property. Derive the property: the fix was a lint (`ListParameterInPropertyMapTests`) that resolves each `s.run(...)` to the names bound to lists in its enclosing function and fails if one is used as a property-map value.
- **A "guard verified to bite" claim is only true when the failure is the assertion.** My first reinjection of the keyword slice was written at 4-space indent into an 8-space block, so the file raised `IndentationError` and all 38 tests errored — which looks identical to "the guard caught it" in a summary, and proved nothing. Always `ast.parse` the injected file before running the suite, and check the failure names the assertion.
- **The dev box and the container are different Python versions, and that gap hides import errors.** `mem-mcp/Dockerfile` is `python:3.11-slim`; the host running these tests is Python **3.14**, and it is the only interpreter installed (no 3.11, no 3.12, no pyenv). So anything that is legal on 3.14 and illegal earlier passes the entire local suite and then fails in the container — and if it fails at *import* time it takes the whole app down, not just the feature. The instance that did it: `sessions.py` defines `VaultSessionMiddleware` (line 550) before `VaultSession` (line 711), and `_commit`'s annotation `vault: VaultSession` therefore referenced an unbound name. On 3.11 annotations are evaluated eagerly at `def` time and the class body raised `NameError`, so `import sessions` failed and the container would not start. On 3.14 **PEP 649 defers annotation evaluation by default**, so it imported fine and `python3 -c "import sessions"` printed OK. Note the consequence for testing: you cannot reproduce it here even by reverting the fix — the annotations stay lazy on 3.14 with or without `from __future__ import annotations`, because PEP 649 is the 3.14 *default*, not something the future import switches on. The defect is unobservable from this box by construction.
  - **The fix is `from __future__ import annotations`**, guaranteed by the language spec since 3.7 rather than by a 3.11 guess. The guard is `Python311AnnotationTests` in `test_sessions.py`, which is **structural**: it `ast.parse`s the file text (it never imports it — `gui.py` and `common.py` are not importable on a machine with no fastapi and no httpx, which is the same constraint as every other suite here) and fails on any annotation naming a module-level binding that is not available until a later line, *unless* the module defers annotations. That disjunction is the whole test: a forward reference is only fatal when the annotation is actually evaluated, so "no forward refs" **and** "defers annotations" are two ways to be safe and asserting only the first reports the fixed file as broken. It also pins that `VaultSessionMiddleware` still precedes `VaultSession`, because if someone reorders them the future import becomes unnecessary — and that test says so in its failure message, so it gets deleted along with the hazard rather than left describing nothing.
  - **The rest of the surface was audited statically, not empirically**: no PEP 695 type-parameter syntax, and none of `itertools.batched`, `pathlib.Path.walk`, `sqlite3.Connection.autocommit`, `typing.override`/`TypeAliasType`/`ReadOnly`, or `enum.member` in the new code. New code in `gui.py`, `common.py` and `server.py` was checked for the same three classes and is clean. If you add a module that needs to import on 3.11, that audit is the part to repeat — and prefer the stdlib-only rule already applied to `sessions.py` and `matching_utils.py`, since it is also what keeps a file testable here at all.
- **These files are not all one line-ending, and a round-trip rewrite will churn them.** `test_matching_regressions.py` is CRLF except for **36** bare-LF lines, in **three** contiguous blocks left by an earlier scripted splice, so a decode → edit → re-encode pass cannot be used on it. The safe forms are a **byte-level** replace (both anchor and replacement carrying `\r\n`), or an insertion at the tail. `mem-mcp/matching_utils.py` is the same shape — 1007 CRLF and 101 bare-LF lines — and AGENTS.md listed only the test file, which is how two mutation harnesses silently no-op'd on it by assuming an LF anchor. **Check the file you are editing rather than the file you read about.** Detect with `raw.count(b'\r\n') == raw.count(b'\n')`; if that is false, insert or splice byte-wise, do not rewrite. Verify afterwards by locating the bare-LF lines and comparing their *content* against `git show HEAD:<file>` — their line numbers shift, so a count matching is not enough. And `open(p, 'wb')` truncates *before* the write — one failed write wiped a whole test suite and it came back with `git checkout`.
- **Validate `templates/dashboard.html` JS with `node --check` after any template edit.** `py_compile` and the Python suites structurally cannot see a JS syntax error, and one stray `await` in a non-async function took down the entire panel — `<body onload="init()">` reported `init is not defined` only as a downstream symptom of the script block failing to parse.
- **Three request fields decide whether a live retest measures anything at all.** Scoring the classifier by hand-crafting an Ollama request gave four empty answers in a row, which reads as "the prompt broke the model". It had not: `get_llm_response` sends `"think": False`, and without it `nemotron-3-nano:4b` spends the entire `num_predict` budget on a `thinking` block and returns `content: ""` with `done_reason: "length"`. It also pins `temperature: 0.0`. A harness that omits any of the three is not testing the prompt, and its failure mode is indistinguishable from a model regression. Check `done_reason` before believing an empty answer.
- **A model can be *argued* into a client it was never offered, and the retry is not obvious.** The old prompt called an explicit `**Client:**` header "authoritative". On an MBAG RFI whose header reads `## Client: Daimler AG (MBAG)`, the model returned that name verbatim — which is the end customer, not one of the stored clients — so `resolve_scope_name` matched nothing and the item was stamped unscoped. The severity is what makes it worth fixing: the header rule looked protective and instead deleted the scope for every customer-named document, and the loss is silent because a null is a normal outcome the UI renders the same as any other.
- **Cypher cannot be parsed locally** — there is no Neo4j and no driver in this environment, so a syntax error ships to production and surfaces as `neo4j.exceptions.CypherSyntaxError` on first execution. `test_cypher_safety.py` exists because of this: it extracts every Cypher string constant and f-string fragment and lints `FOREACH (v IN <list> | ...)` for a variable referenced inside its own list. A `FOREACH (x IN ... ELSE [x] END | DELETE x)` is a parse error, not a runtime one, and it was the reason every full reclassify aborted on its first call. The suite also pins the scope-clear query's shape. Add to it when you add a query. It skips **docstrings**: a docstring is prose that happens to quote a query, and linting it is a false positive that only ever gets "fixed" by rewording a comment, when the check is about Cypher and not English.
- **Chained `OPTIONAL MATCH`es return a cross product, and `collect(DISTINCT ...)` does not undo it.** A pattern on a relationship multiplies the rows it produces, so two of them in the same clause chain return their *product* — and a `collect(DISTINCT x)` in the `RETURN` deduplicates values *within* a row, it never merges rows. `db_list_diary` chained four patterns (`FOR_CLIENT`, `IN_CONTEXT`, `MENTIONS`, `RELEVANT_TO`) with a `WITH d, cl, ctx` in between, so every entry with five auto-linked participants and one cross-reference came back **five times with the same `d.id`**. The client assigns that list straight into `diaryEntries`, so the UI rendered one card per combination — and only for entries written since auto-linking existed, which is why it was reported as "the new ones are duplicated" rather than as a data problem. `db_list_memories` had the same defect through `RELEVANT_TO` alone, which is many-valued by design. The fix is one aggregating `WITH` after each pattern, **including the last one**: an entry with two `RELEVANT_TO` links is two rows just as surely as one with two `MENTIONS`, so an earlier version of this fix that collapsed every pattern *except* the trailing one only turned a mentions×relevant product into a single relevant multiplier. `OneRowPerRecordTests` derives the property from the clause structure, and is deliberately **scoped to those two functions** — they are the only two whose rows are pushed one-per into a client array and rendered. Roughly thirty other chained-pattern queries exist; none is reachable as a rendered list, and no Cypher can be executed here to check a rewrite, so they are left alone on purpose. When one of those becomes a record list, the analyzer is already written — that is what it is for.
  - **Every desktop scroll pane here is a flex item with a zero flex basis**, and the mobile block has to release *all* of them, not the one you happen to be looking at. `flex: 1` (and `flex: 1 1 0` with an explicit `min-height: 0` on `#diary-dates-list`) is basis 0. Stacked, the parent column is `height: auto`, a scroll container is sized from that basis, the parent resolves against zero, and the content renders into a box with no height — no error, nothing to scroll, the tab just looks empty. The fix needs **both** halves, `flex: 0 0 auto` *and* `overflow-y: visible`; either alone reproduces it. This bit twice, one level apart: the memories pane was released and `.diary-main` was not, then `.diary-main` was released and `#diary-dates-list` — the date/search-results list, not a detail pane — was not, so searching returned nothing visible while the entries pane looked fine. The sidebars then become the bounded scroll region (`max-height` + `overflow-y: auto`), giving one scroll area per sidebar rather than a nested one. `test_mobile_layout.py::StackedPaneVisibilityTests` derives the whole class from the stylesheet — any full-width selector that declares vertical scrolling *and* a zero flex basis — so a new tab cannot silently repeat this. The same test class is the worked example of **assert presence before asserting a negative**: an earlier version only checked that `overflow-y: auto` was *absent*, and `_decls` returns `""` for a missing selector, so deleting the rule outright made it pass. Two diary columns are bounded now, not one — see "Diary Screen Layout".
  - **CSS is not validated by anything here, and an inline style beats a media query.** Three page layouts are fixed-width columns — memories `180px + 280px + flex`, diary `flex + 340px + 250px`, graph `200px + flex` — and each pane sits inside `height: calc(100vh - Npx)` with its own `overflow-y: auto`, so on touch the *page* cannot scroll: you drag inside a pane that may be one line tall. `test_mobile_layout.py` pins the `@media (max-width: 900px)` / `640px` rules that fix both. Four things it is protecting, each of which fails silently:
  - **An inline `style` on `.graph-layout` disables the entire mobile block.** Inline styles win at every specificity, so one re-added attribute reverts the graph to two 200px columns with no error anywhere. The `display: flex` lives in the stylesheet for exactly this reason.
  - **`input, textarea, select { font-size: 16px }` is a functional fix, not a style preference.** Below 16px iOS zooms the viewport on focus and the zoom cannot be undone without a reload, so the form never recovers its layout.
  - **`overflow-x: clip` on `body`, never `hidden`.** `hidden` makes `body` a scroll container, which unsticks the `position: sticky` nav.
  - **`network.on("hold")` is the only way to reach the graph context menu on touch.** `oncontext` is a right-click; vis fires `hold` on long-press. Without the handler, Build Graph mode is unusable on a phone — the menu is the only way to add a neighbour. The `ResizeObserver` alongside it matters for the same reason: vis sizes its canvas once at construction, so stacking the layout leaves the canvas at the old width and clipped, and it must be disconnected in `rebuildNetwork()` before `network.destroy()`.
  - **A control that lives inside a rail that becomes a scroller is not a styling problem.** The client filter is the last flex child of `.tabs`, and the mobile block made `.tabs` a horizontal scroller — so the filter sat after all seven tab buttons, off the right edge, with the scrollbar hidden. It was present in the DOM and fully functional; nothing about restyling the control would have found it. The fix is structural: `.tabs` wraps instead of scrolling, and `.cf-bar` (`order: 99; width: 100%`) takes a row of its own. The second half is the one that is easy to miss — `.cf-panel` is `position: absolute`, so in a scroller it is **clipped to the rail** and opens as a sliver; it needs `position: static` once the rail stops scrolling. `test_mobile_layout.py::ClientFilterOnMobileTests` pins all of it, including a test that the filter is still a child of `.tabs` — if it is ever moved out, the wrapping rules go inert silently. **The clear control belongs to the same row and was added with it**: `.cf-clear` is a sibling of `.cf-wrap` inside `.cf-bar`, and `_cfUpdateBtn` shows it only when `clientFilter !== 'all'` (toggling `is-active` on the bar and `hidden` on the button). It is `1.5rem` on desktop and `2rem` on mobile because it is a thumb target, and `_cfClear` closes the panel before applying `'all', null` so the row does not stay open over a cleared filter. The same test class pins the sibling placement, both sizes, the `[hidden]` rule and the active state.
  - **The graph's own boxes carried inline styles, so the mobile rules for them were inert.** `.graph-sidebar` had `width: 200px` inline (making the block's `width: auto` a no-op) and `#graph-container` had `height: 70vh; min-height: 500px` inline (making its `height: 55vh` rule a no-op) — the *same* trap as `.graph-layout`, which was fixed two years of commits earlier while these two were left behind. vis.js sizes its canvas once from that box, so the rule that never applied was the rule deciding how much room the user has to pan. The mobile fix is `flex: 0 0 auto` plus an explicit `62vh`/`420px`: `flex: 1` is a **zero** flex basis, and in the stacked auto-height column the mobile block creates, that resolves against no available space — the same zero-basis trap as the scroll panes. `LayoutInlineStyleTests` now lints all five layout containers rather than three, and `GraphSizeOnMobileTests` pins the basis and the size.
  - **A zero flex basis also made the canvas grow the page without bound.** The desktop `#graph-container` was `flex: 1` in an auto-height column, so its height came from its content — the vis canvas. vis-network's `autoResize` defaults to **true**, so vis installs its own `ResizeObserver` and calls `Canvas.setSize()` on every size change; `setSize()` writes the canvas backing store from `clientWidth`/`clientHeight` and sets the frame's height to `100%`, which resolves to `auto` against a content-derived parent. Each pass therefore read `clientHeight` and wrote it back as `Math.round(clientHeight * devicePixelRatio)` — a fixed point at 1x (invisible) and a ~1.25x growth per pass on a HiDPI display, which is the "the page is resized constantly" report. The fix is a **definite** height: `flex: 0 0 auto; height: 70vh; overflow: hidden`, matching the mobile rule. `GraphHeightIsDefiniteTests` pins all three declarations against the desktop rules only (`_base_css()` strips the media blocks — `_declarations(CSS)` includes them, so the mobile copy of `flex: 0 0 auto` otherwise satisfies the assertion and the guard reports green on the bug).

## Matching, Deduplication & Merge Safety

- `matching_utils.py` is the dependency-light home for shared matching, scope, merge-validation, candidate-resolution, and duplicate-scoring helpers.
- Duplicate candidates are filtered by compatible client/context scope. Exact identity evidence can be decisive; fuzzy evidence is blended with vector similarity and cannot override a weak vector by itself.
- Clusters must contain a threshold-qualified core member, which prevents weak bridge-shaped transitive clusters from being presented as duplicates.
- LLMs adjudicate bounded candidate sets and return validated IDs. They do not directly select arbitrary graph nodes or mutate storage.
- `merge_facts` resolves every target for the current user before calling update or delete operations. The merge master records `pendingQdrantDeletes` after Neo4j deletion; `sync_orphans()` retries those deletions and clears the marker only after Qdrant accepts the cleanup.
- Merge work remains cross-store rather than globally transactional. Keep the recovery marker and startup reconciliation path intact when changing merge behavior.

## Search Scoring & Confidence

`db_search_memories` returns three independent numbers per result. Do not confuse them:

- `score` — legacy blended value (vector similarity + additive name heuristics, range ~0.3–3.2). Used for **ranking only**. It is not a similarity and must never be thresholded.
- `confidence` — normalized 0–1 from `identity_confidence()` in `matching_utils.py`. `top_p` filters on **this**.
- `evidence` — the identity label behind the confidence: `exact` / `alias` / `first+last` / `first_name` (same record) vs `surname_strong` / `fuzzy_name` / `partial_token` / `name_conflict` / `none` (near miss).
- `scopeStrength` — the **third** number, and it is not about the query at all: how well the record matches the client/project the caller *asked for*. Sort key is `(scopeStrength, score, confidence)`. See "Scope-Priority Search" below; the one thing to carry from here is that `scopeStrength` must never be folded into `confidence`.

Rules that matter when changing this code:

- `top_p` is a real confidence gate. Results at or above it are returned first; results below are appended after, flagged `weak: True` and capped at `WEAK_RESULT_LIMIT`. The escape hatch preserves recall, so a tighter floor alone does not cause silent "no results".
- A name-shaped query with weak identity evidence has its **vector** component damped (`VECTOR_DAMP_MISS` / `VECTOR_DAMP_CONFLICT`). Without this, a misspelling of someone absent returns a confident stranger: `'Radoslav'` scored a success against `'Oleg Tolstashov'`.
- A clearly conflicting first name is a veto (`EVIDENCE_CONFLICT`), not a deduction. A shared surname cannot rescue it — `'Ben Deutsche'` vs `'Lukas Deutsch'` is two different people.
- `people_match_allowed` is the trust boundary for auto-created MENTIONS links (`diary_manager.py`, `migrate_client_context.py`). It gates on confidence and rejects anything `weak`. It previously gated on the blended `score` with 1.2/1.6 thresholds, which passed a wrong person at 1.627.
- `db_search_diary` applies `top_p` to its own blended `score`. This is inconsistent with fact search by design of that older path — do not assume the two are interchangeable.
- Per-query ranking data is written to `logs/search_stats.log` via `log_search_stats()` in `common.py`. That logger is pinned to INFO and independent of `LOG_LEVEL` (production runs WARNING), so search data is never silenced by the app log level.

**When a query scores wrong and the log does not explain it, trace the query instead of guessing.** `search_diagnostics.py` runs one query through every stage — raw characteristics, the Neo4j substring pass, Qdrant vector scores before boosting, the boosted scores, the merged result — and writes each stage to `search_log.jsonl`, so the question "did this record miss on retrieval or only on ranking?" has an answer rather than an inference. Two companions sit on top of it: `search_batch_test.py` runs a fixed suite of queries covering the common failure modes and prints a pass/fail table, which is how a scoring change is checked against more than the one query that prompted it; `search_report.py` renders the accumulated log as a markdown report. All three are `python -m` entry points and are **dev tools run by hand** — nothing imports them, no test covers them, and they are not part of the request path. That is also why they are absent from the suites: a diagnostic that breaks is noticed when it is run, unlike a scorer.

## Scope-Priority Search

`search_facts` and `diary_search_entries` take `client` / `context`, and both **prioritise and never exclude**. The motivating case is two people called John, both at Deutsche Bank: asked for DB/AI Adoption, `John Lochas` must beat `John Benjamin Porter`; asked for SAP, the SAP people must come first. A record filed under another client, or under none, still comes back — it ranks lower. That is a design rule, not a tuning knob, and it is the reason the feature works at all.

- **The search rewriter echoes the filter line back as a keyword, and the guard is a stem match on
  the filter *keys*.** Measured: **69 of 469 rewrites** returned it, `"People category"` for 102
  distinct queries, all on one day, because the prompt puts `SEARCH FILTERS: category=People` in
  front of the query and a small model reads that as content to preserve. Each leak became an extra
  vector query at weight 0.85 next to the real name, and it was **cached for the TTL** so it was
  served repeatedly. `_is_filter_echo` matches `categor|client|context|scope` as *substrings*
  (`"categories"` must be caught) on whole keyword phrases, **not** as a token-subset test — a
  subset test would also drop `"bank"` under `client=Deutsche Bank`, and a recall loss is worse than
  the dilution this fixes. This is the same rule the scope classifier already applies to its own
  placeholder echo. Re-measure after deploy with
  `grep -c '"People category"' memory-vault.log`, which should hold at 102 until it ships, then go
  to 0.

- **The old implementation filtered, and that was wrong three times over.** It was a Qdrant `FieldCondition` on the payload key `clientName` *and* a Cypher `EXISTS((f)-[:FOR_CLIENT]->(:Client {name: $clientName}))`; both compared a **raw user string against the stored node name**, so `"DB"` against `Deutsche Bank (DB)` matched nothing and the search returned an empty list with no error anywhere. The `+0.3` scope boosts that were supposed to reorder the survivors ran *after* the filter, so they could never fire on a record the filter had kept. `ScopeIsRankedNotFilteredTests` in `test_cypher_safety.py` pins the absence of both shapes, and re-injecting either one fails it.
- **Resolution is a pure function, and the abbreviation path is the load-bearing half.** `plan_search_scope(client, context, clients)` in `matching_utils.py` returns `(client, context, client_evidence, context_evidence)`, always in the **stored** spelling. It tries a name's self-declared parenthetical first — `Deutsche Bank (DB)` declares `(DB)`, so `DB` is an *exact* hit — and only then falls back to `resolve_scope_name`. Without it, `resolve_scope_name('DB')` returns nothing: `SCOPE_NAME_MIN_CHARS = 4` drops every short name, which is right for fuzzy matching and fatal for an abbreviation. A context is resolved **only against the resolved client's own `contexts`**, because the failure this replaces was SAP SE being handed Deutsche Bank's `DB AI Adoption`; an unresolvable or ambiguous answer is `(None, …, SCOPE_EVIDENCE_NONE)`, which means "no scope signal" and never "no results". `db_plan_search_scope` in `client_manager.py` is the thin `db_list_clients` wrapper.
- **Tiers are `assigned > relevant > inferred`, and `context` is worth double.** `scope_strength()` scores the client axis and the context axis separately and sums them (`SCOPE_CONTEXT_WEIGHT = 2.0`) — the project is the finer discriminator, so it decides between two records of the same client. Per axis: an `IN_CONTEXT`/`FOR_CLIENT` edge is `assigned` (1.0), a `RELEVANT_TO` edge is `relevant` (0.45), and the name appearing in the record's own text is `inferred` (0.30). Anything else is the floor, `SCOPE_UNSCOPED = 0.10`, which is deliberately not zero: a misclassified record must still be findable, and at 0.0 "assigned to somebody else" and "not classified at all" would tie.
- **The context signal comes from the record text, not the `IN_CONTEXT` edge.** Both Johns have *no* `IN_CONTEXT` edge, and Lohcas has none precisely because the classifier's own `context_named_in_text` guard dropped it from a terse People fact — while that same text is what separates them (`DB AI Adoption` is in his, not in Porter's). So `scope_context_tier` infers from text. `ScopeSeparatesTheJohnsTests` pins the exact pair of real texts.
- **`RELEVANT_TO` has to be read explicitly.** `_backfill_qdrant` never writes it into a Qdrant payload, so `_db_relevant_scope()` in `fact_manager.py` reads it per search. A null-primary record's *only* scope evidence is a `RELEVANT_TO` link — the classifier writes those before it gives up on a primary — so a partition that reads only `clientName` demotes exactly the records the feature exists to rescue. That query's two halves are pinned because neither is guessable: `(n:Fact OR n:DiaryEntry)`, and `CASE WHEN rc:Context THEN 'context' END` (the manual UI path can point `RELEVANT_TO` at a project).
- **An explicitly requested client is never demoted for being inactive.** `INACTIVE_PENALTY` still applies to a pinned-inactive client found by an unscoped search, but it is skipped when the caller's own `client` is that client: `SAP SE` is `statusPinned=True` and holds 414 edges including Joao Bonin, and a caller who named it has said what they want. `ScopePrioritySearchTests` pins both halves.
- **`confidence` must never carry scope.** `identity_confidence()` returns `max(identity_strength, vector_confidence)` and `IDENTITY_STRENGTH["none"]` is `0.0`, so a scope term in that `max` would *outrank identity evidence* — a record assigned to the requested client whose name does not match at all would clear `top_p` and be rendered `confidence: 1.00 (name_conflict)`, on a docstring that tells the model ✅ records are safe to merge. `ScopeStaysOutOfConfidenceTests` asserts `identity_confidence` has no scope parameter at all. Note `raw_vector=0.9` saturates `vector_confidence` to 1.0, so those assertions use a mid vector.
- **`db_search_diary` keeps its own inconsistency** — `top_p` on the blended `score`, not on `confidence`. Scope ranking is applied to it identically; do not "fix" the threshold while you are in there.

### Narrowing filters: dates and people are not scope

`search_facts` and `diary_search_entries` take `after` / `before` / `person`, and
they are the **opposite** of `client` / `context` in exactly one way that
matters: scope ranks, these **remove**. A caller who names a date window or a
person has said which records are in question, not which should merely be
preferred, so a record outside the window is a wrong answer rather than a
lower-ranked one. Keep the two vocabularies distinct in every docstring — an
agent that reads "filter" for both will conclude the vault is empty about a
client it has plenty on.

Three rules came out of the ways this goes silently wrong, and each is a
different mechanism:

- **A window has to widen the fetch, not post-filter one page.**
  `DATE_WINDOW_FETCH_MULTIPLIER` (8, fact_manager.py) multiplies `fetch_limit`
  before the narrowing runs, for the same reason `CHUNK_FETCH_MULTIPLIER` does:
  a page sized for an unfiltered query answers a filtered one with nothing, and
  "no such meeting" is indistinguishable from "the window was too narrow to
  reach it". `SearchWindowCallSiteTests` pins the multiplication, because a
  helper that filters correctly is not a test of the fetch that feeds it.
- **A fact's date lives on the Neo4j node, not in its Qdrant payload.** Fact
  payloads carry `text`/`name`/`category`/`userId`/`metadata` and the scope keys,
  and no timestamp — so the window is a second batched read
  (`MATCH (f:Fact) WHERE f.id IN $ids RETURN … toString(f.timestamp)`) over the
  surviving ids, plus a Cypher clause in the exact-match pass where the date is
  free. Diary payloads *do* carry `timestamp`, so the diary path is a payload
  read with no second query. Do not "unify" the two by dropping a timestamp into
  the fact payload: existing points have none, and a filter that silently
  excludes every record written before the change is worse than the query it
  replaces.
- **`timestamp_in_window` compares on the prefix the bound specifies.** A plain
  `<=` against `before="2026-05-31"` excludes `2026-05-31T14:20:00Z`, i.e. the
  whole day — the user asks for "before June" and loses the 31st of May. A
  record with **no** timestamp is outside every window rather than inside it: a
  window is a claim about when something happened, and a record that cannot
  answer that question does not satisfy it.

`person` resolves through `resolve_person_name`, which is `people_match_allowed`
— the same gate that decides whether an extracted name may become a `MENTIONS`
edge — rather than a fresh comparison. The defect it exists to prevent is
exactly the defect a person filter would reintroduce: a misspelling of somebody
absent coming back as a confident stranger. Nothing above the threshold resolves,
and the caller then filters on the **literal** string, which is honest about
having found no record to compare against. `mention_in_text` is a whole-phrase
match with lookarounds, not a substring test: a substring keeps every record
mentioning "timeout" when the caller asked about "Tim", which reads as a filter
working while it does nothing.

**An explicit range beats date phrasing in the query.** `rewrite_search_query`
grew a `no_dates` flag, which goes into the cache key (the same query under a
window is a different question), adds a "do not add or infer any date
expression" rule to the system prompt, and then runs `strip_date_variants` over
whatever comes back — because a prompt is not a guard. `is_date_expression`
matches only **whole** phrases, so `SAP 2026 roadmap` survives; dropping it would
delete the topic as well as the range. `strip_date_variants` never returns an
empty list for the same reason the window widens the fetch: a filter that returns
nothing is worse than one that returns something to filter.


## Features

Feature contracts live in [`docs/features.md`](docs/features.md): Access Keys & Sessions, Google sign-in, Registration, Build Graph Mode, Link Management, Client Panel Navigation, Diary Screen Layout, Diary Metadata Without the Body, Write-Scope Matching, Diary Search, Markdown Editor, Open Commitments, Meeting-Prep Brief, Stakeholder Roster, Dashboard Deduplication, Backup & Restore, Skills System, Diary Keyword Extraction, People Candidate Resolution, Diary People Extraction. Read the relevant subsection there before changing that feature; this file keeps only cross-cutting rules.

## Live Notes

Live notes turn microphone audio into one growing, enriched note per session (raw transcript Neo4j-only, never embedded; the note is an ordinary `Fact` in category `Notes`; `REFERENCES` edges are one-way). Hard rules: **audio always wins** — no LLM or embedding call may run while a recording socket is open (`LivePriorityGate`); the browser `AudioContext` must be created **before any await** or the recorder runs silent; a pause ends the stream with silence -> `MSG_FLUSH` -> await `stats` ack -> close, in that order; pulled test models and running jobs must not be torn down mid-run. Files: `live_notes.py` (stdlib-only), `live_manager.py`, `gui.py`, `templates/dashboard.html`, `templates/live-worklet.js`; tests in `test_live_notes.py`. The full account is in [`docs/live-notes.md`](docs/live-notes.md).

## ASR Mishear Corrections

A correction is `wrong phrase -> right phrase`, scoped to one client (`:TermCorrection` nodes). The engine is `asr_corrections.py` (stdlib-only: case-insensitive, word boundaries, longest trigger first, one non-overlapping pass that never chains, right side verbatim). It runs **inbound** inside `db_save_diary`/`db_update_diary` and scoped facts (`db_add_memory`/`db_update_memory`) before anything derives from the text; the retroactive sweep is preview (writes nothing) then apply (segments patched in place, records through their ordinary updates). The panel markup lives at body level, outside every `.page`. Routes: `GET`/`POST /api/live/corrections`, `PATCH`/`DELETE /api/live/corrections/{id}`, `POST .../preview`, `POST .../apply`. The full account is in [`docs/asr-corrections.md`](docs/asr-corrections.md).
