# Authentication, Sessions & Access Keys

> Moved from AGENTS.md (lean pass): the full account lives here; AGENTS.md keeps only the hard rules and a pointer. When a rule here changes, update this file and check the AGENTS.md stub still states it correctly.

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

**nginx carries no `auth_basic` on the MCP location; the app authenticates it.**
The location used to use `auth_basic`, which can only check a username and
password against a host htpasswd file and rejected an access-key
`Authorization: Bearer mvk_…` before the request reached the app. Removing it
lets the bearer reach `McpAuthGuard`. The MCP location also sets no
`Remote-User` header: with `auth_basic` gone nothing populates `$remote_user`,
and a stale header would be dangerous because `extract_user_from_headers`
trusts it. Do not re-add either.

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
