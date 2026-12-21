"""
test_auth_guard.py – the request path's trust chain.

The store in sessions.py decides *whether a credential is valid*. This suite
decides *which credential wins* when a request carries more than one, which is
where the security properties actually live and where a test that only checks
the store would be testing the easy half.

None of this can be imported: gui.py needs fastapi, and common.py needs httpx,
neither of which exists on this host. So the two functions that make the
decisions are lifted out with `ast.get_source_segment` and exec'd against stubs
— which tests the shipping code rather than a copy of it, and is the same trick
the other suites in this repo use. The stubs are *stricter* than the real thing
where it matters: `resolve_psk` is a plain dict lookup, so a test that passed a
key the real store would have rejected still fails here for the right reason.

Run:  python3 -m unittest -v test_auth_guard.py
"""

import ast
import asyncio
import base64
import logging
import os
import types
import unittest
from urllib.parse import urlsplit

import google_auth
import sessions
import source_lookup

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(HERE)


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as handle:
        return handle.read()


def _lift(relative_path, node_name, namespace):
    """Exec the real definition of `node_name` out of a module we cannot import.

    A hand-copied version of these functions would keep passing after the
    originals were broken, which is the failure mode this technique exists to
    avoid: the source that runs here *is* the source that ships.
    """
    source = source_lookup.read(relative_path)
    tree = ast.parse(source)
    for node in tree.body:
        # AsyncFunctionDef as well as FunctionDef: auth_guard is `async def`, and
        # matching only the sync kind makes it look undefined.
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == node_name:
            segment = ast.get_source_segment(source, node)
            exec(compile(segment, relative_path, "exec"), namespace)
            return namespace[node_name]
    raise AssertionError(f"{node_name} is not defined in {relative_path}")


# ---------------------------------------------------------------------------
# extract_user_from_headers — precedence
# ---------------------------------------------------------------------------

class HeaderPrecedenceTests(unittest.TestCase):
    """Whichever source names the user, the verified one must win.

    The failure this guards is not "the wrong username was returned". It is
    that a header nobody verified outranks a credential that was checked, and
    that is invisible until someone sets the header.
    """

    @classmethod
    def setUpClass(cls):
        cls.known = {"mvk_real_key": "alice", "mvk_bobs_key": "bob"}
        namespace = {
            "base64": base64,
            # A module-level import, so stubbing it here actually takes effect;
            # an `import sessions` inside the function would bind the real one.
            "sessions": _StubStore(cls.known),
        }
        # staticmethod, or `self.extract` binds it as a method and every call
        # arrives with an extra `self`.
        cls.extract = staticmethod(_lift("src/mem_mcp/core/common.py", "extract_user_from_headers", namespace))

    @staticmethod
    def basic(user, password="secret"):
        raw = base64.b64encode(f"{user}:{password}".encode()).decode()
        return {"Authorization": f"Basic {raw}"}

    def test_the_verified_identity_header_wins_over_everything(self):
        headers = self.basic("attacker")
        headers["x-vault-user"] = "alice"
        headers["Authorization"] = "Bearer mvk_bobs_key"
        headers["Remote-User"] = "attacker"
        self.assertEqual(self.extract(headers), "alice")

    def test_a_valid_bearer_key_resolves_to_its_owner(self):
        # One test covers the group: all three spellings assert the same fact —
        # a bearer scheme naming a known key resolves to its owner — and the
        # only thing that varies is the scheme's case. Clients are not careful
        # about it, and a 401 that only happens when a client writes `bearer`
        # is a bug report, not a policy.
        for value in ("Bearer mvk_real_key", "bearer mvk_real_key",
                      "BEARER mvk_real_key"):
            with self.subTest(value=value):
                self.assertEqual(self.extract({"Authorization": value}), "alice")

    def test_an_unknown_bearer_key_yields_no_user_at_all(self):
        # One test covers the group: both inputs assert the same fact — a key
        # that resolves to nobody is an answer in its own right. The second
        # case also carries a proxy header, because if Bearer missed and the
        # function fell through to those, a bad key would fall back to trusting
        # Remote-User. A key that is wrong must be an answer, not an absence
        # of one.
        for headers in ({"Authorization": "Bearer mvk_guessed"},
                        {"Authorization": "Bearer mvk_guessed",
                         "Remote-User": "victim"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.extract(headers), "anonymous")

    def test_basic_still_works_so_existing_clients_keep_connecting(self):
        self.assertEqual(self.extract(self.basic("alice")), "alice")

    def test_proxy_identity_headers_are_still_the_last_resort(self):
        self.assertEqual(self.extract({"Remote-User": "alice"}), "alice")
        self.assertEqual(self.extract({"X-Forwarded-User": "alice"}), "alice")

    def test_header_names_are_case_insensitive(self):
        self.assertEqual(self.extract({"AUTHORIZATION": "Bearer mvk_real_key"}), "alice")
        self.assertEqual(self.extract({"X-Vault-User": "alice"}), "alice")

    def test_no_usable_credential_is_anonymous_rather_than_a_guess_or_an_error(self):
        # One test covers the group: an absent Authorization header and each
        # malformed one all assert the same fact — nothing here names a user, so
        # the answer is "anonymous" and nothing raises.
        cases = [{}] + [{"Authorization": value} for value in
                        ("Bearer", "Bearer ", "Basic", "Basic not-base64!!",
                         "Basic " + base64.b64encode(b"no-colon").decode())]
        for headers in cases:
            with self.subTest(headers=headers):
                self.assertEqual(self.extract(headers), "anonymous")


class _StubStore:
    """Just enough of sessions.resolve_psk to drive the extractor."""

    def __init__(self, known):
        self.known = known

    def resolve_psk(self, key, **kwargs):
        user = self.known.get(key)
        return None if user is None else {"user_id": user, "id": "k"}


# ---------------------------------------------------------------------------
# resolve_bearer_token – the shared credential ladder
# ---------------------------------------------------------------------------

def _build_bearer_ladder(known_keys):
    """Namespace for exec'ing gui.py's resolve_bearer_token, with the store stubbed.

    Only the access-key store is injected, and the Google counters are kept so a
    test can assert that *nothing* was consulted: the ladder is one rung deep
    now, and "no rung" is a property of what is not called rather than of what
    the code visibly does.
    """
    state = {"known_keys": dict(known_keys), "oauth_lookups": 0,
             "identity_calls": 0}

    def resolve_psk(key, **kwargs):
        user = state["known_keys"].get(key)
        return None if user is None else {"user_id": user, "id": "k"}

    def get_oauth_client(provider):  # pragma: no cover - must not be called
        state["oauth_lookups"] += 1
        return None

    def google_identity(*a, **k):  # pragma: no cover - must not be called
        state["identity_calls"] += 1
        raise AssertionError("the bearer ladder must not resolve a Google token")

    return state, {"resolve_psk": resolve_psk, "get_oauth_client": get_oauth_client,
                   "google_identity": google_identity}


# ---------------------------------------------------------------------------
# McpAuthGuard – what actually answers a request to /mcp
# ---------------------------------------------------------------------------

class GuardCase(unittest.TestCase):
    """Drives the real guard class with real ASGI messages.

    One credential is accepted on /mcp — a Bearer access key — so the owner a
    test resolves also proves which credential was honoured. An assertion on
    the status code alone would pass if the guard picked the wrong credential
    and then 200'd anyway, and the two credentials that are *refused* — Basic and the session cookie —
    are the reason that matters: a test has to be able to say "a correct
    password is still refused", which is indistinguishable from "refused"
    without also checking that the refusal is for the right reason.
    """

    @classmethod
    def setUpClass(cls):
        cls.known_keys = {"mvk_alice_key": "alice", "mvk_bob_key": "bob"}
        cls.state, namespace = _build_bearer_ladder(cls.known_keys)
        namespace.update({
            "base64": base64,
            "logging": _NullLogger(),
            # The real module: it is stdlib-only and importable, and the guard
            # reads VAULT_USER_HEADER off it. resolve_psk is stubbed separately
            # below because the real one needs a database.
            "vault_sessions": sessions,
        })
        # The guard delegates the whole credential decision to
        # resolve_bearer_token, so that has to be the real lifted function in
        # the same namespace. It used to resolve the credential itself; a stub
        # here would mean these tests said nothing about which credentials the
        # guard accepts, which is the only thing they exist to pin.
        cls.ladder_fn = staticmethod(
            _lift("src/mem_mcp/api/auth.py", "resolve_bearer_token", namespace))
        cls.Guard = _lift("src/mem_mcp/api/auth.py", "McpAuthGuard", namespace)
        # Still needed, to build the header a refusal test has to send. Nothing
        # in the guard verifies it any more, and that is the point.
        cls.basic = staticmethod(lambda user, pw: base64.b64encode(
            f"{user}:{pw}".encode()).decode())

    def call(self, headers=(), session_user=None, path="/mcp"):
        guard = self.Guard(self._echo_app)
        scope = {"type": "http", "path": path, "method": "POST",
                 "headers": [(k.encode() if isinstance(k, str) else k,
                              v.encode() if isinstance(v, str) else v)
                             for k, v in headers],
                 "query_string": b""}
        if session_user is not None:
            scope["session"] = {"user": session_user}
        captured = {}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            captured.setdefault("messages", []).append(message)

        asyncio.run(guard(scope, receive, send))
        start = next(m for m in captured["messages"]
                     if m["type"] == "http.response.start")
        return start["status"], bool(scope.get("app_reached")), scope

    @staticmethod
    async def _echo_app(scope, receive, send):
        # The guard awaits its app, so the stand-in has to be a coroutine
        # function; a sync one fails as "NoneType can't be awaited", which reads
        # like a defect in the guard rather than in the harness. It also has to
        # answer, because the guard is a pass-through and a pass-through that is
        # tested against an app which says nothing proves nothing.
        scope["app_reached"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


class _NullLogger:
    """Stands in for the logging module, and for one of its loggers."""

    def getLogger(self, *a, **k):
        return self

    def warning(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


class McpAuthGuardTests(GuardCase):

    def test_every_credential_except_an_access_key_is_refused(self):
        # One test covers the group: every case asserts the same fact — the
        # request is answered 401 by the guard and the MCP app is never reached.
        # The labels are what keep the cases distinct, because each one is a
        # different reason a caller might reasonably expect to be let in.
        def basic(user, password):
            return [("Authorization", f"Basic {self.basic(user, password)}")]

        cases = [
            # No credential presented at all.
            ("no credential", [], None),
            ("an unknown access key", [("Authorization", "Bearer mvk_guessed_key")], None),
            # An empty or malformed bearer: no key for the store to resolve.
            ("an empty bearer", [("Authorization", "Bearer")], None),
            ("a whitespace-only bearer", [("Authorization", "Bearer ")], None),
            ("a lowercase bearer", [("Authorization", "bearer")], None),
            # The dashboard keeps its sessions; /mcp does not use them. A cookie
            # is a bearer credential the browser replays on its own, so
            # accepting one here hands every MCP client something that cannot be
            # scoped to a device — and cannot be revoked without ending the
            # user's own session.
            ("a session cookie", [], "alice"),
            # Not the mechanism that is refused — Basic is per-call and
            # stateless, which is the same property a key has. It is the
            # credential: the account password, so it also unlocks /api/*, it
            # rotates only when a human changes it, and it cannot be revoked for
            # one lost laptop without changing it for everyone. Keeping it here
            # would have made every access key revocable in name only.
            ("Basic with the correct account password", basic("bob", "hunter2"), None),
            ("Basic with the wrong password", basic("bob", "wrong"), None),
            ("Basic for a user that does not exist", basic("mallory", "x"), None),
            # The guard used to dispatch on the scheme, so "bearer " was the only
            # string it looked at. Anything else simply fell through to the
            # session, which is gone — so these must be refused rather than
            # reaching the app unidentified.
            ("Digest", [("Authorization", "Digest response=abc")], None),
            ("Token", [("Authorization", "Token mvk_alice_key")], None),
            ("Negotiate", [("Authorization", "Negotiate dG9rZW4=")], None),
            ("a bare key with no scheme", [("Authorization", "mvk_alice_key")], None),
            # The old ladder fell through, so a revoked or guessed key on a
            # request that also carried a cookie still authenticated as the
            # cookie's owner. There is nothing to fall through to now, and the
            # cookie has to name somebody else or "it still works because of the
            # cookie" is indistinguishable from "the key was accepted".
            ("an invalid key alongside a session cookie",
             [("Authorization", "Bearer mvk_guessed")], "alice"),
        ]
        for label, headers, session_user in cases:
            with self.subTest(credential=label):
                status, reached, _ = self.call(headers, session_user=session_user)
                self.assertEqual(status, 401)
                self.assertFalse(reached,
                                 f"{label} must never reach the MCP app")

    def test_a_valid_access_key_is_accepted(self):
        status, reached, scope = self.call([("Authorization", "Bearer mvk_alice_key")])
        self.assertEqual(status, 200)
        self.assertTrue(reached)
        self.assertEqual(self.vault_user(scope), "alice")

    def test_a_session_cookie_does_not_override_a_valid_access_key(self):
        # Both are present and they name different people. The cookie is never
        # read, so the key decides — pinning that makes "the cookie is ignored"
        # a statement rather than an accident of which check ran first.
        status, _, scope = self.call(
            [("Authorization", "Bearer mvk_bob_key")], session_user="alice")
        self.assertEqual(status, 200)
        self.assertEqual(self.vault_user(scope), "bob")

    def test_a_spoofed_identity_header_is_replaced_not_trusted(self):
        status, _, scope = self.call(
            [("X-Vault-User", "victim"), ("Authorization", "Bearer mvk_bob_key")])
        self.assertEqual(status, 200)
        self.assertEqual(self.vault_user(scope), "bob")
        self.assertEqual(
            [v for k, v in scope["headers"] if k.lower() == b"x-vault-user"],
            [b"bob"],
            "There must be exactly one identity header, and it must be the verified one",
        )

    def test_the_401_names_the_only_way_in_and_advertises_it(self):
        # A bare 401 on /mcp is indistinguishable from a wrong URL, a proxy
        # misconfiguration, or a revoked key. The body and the
        # WWW-Authenticate header are the only places the remedy can live — and
        # the header used to say Basic, which is a credential this endpoint no
        # longer accepts at all, so it actively pointed at the wrong answer.
        guard = self.Guard(self._echo_app)
        scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": [],
                 "query_string": b""}
        captured = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            captured.append(message)

        asyncio.run(guard(scope, receive, send))
        start = next(m for m in captured if m["type"] == "http.response.start")
        headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        body = b"".join(m.get("body", b"") for m in captured
                        if m["type"] == "http.response.body")
        text = body.decode()
        self.assertIn("Access Keys", text)
        self.assertIn("Bearer mvk_", text)
        # Say what is refused too, or the operator re-adds Basic and gets a 401
        # again with nothing in the logs to say why it worked yesterday.
        self.assertIn("session cookie", text)
        self.assertIn("Basic", text)
        self.assertTrue(headers["www-authenticate"].startswith("Bearer"),
                        f"WWW-Authenticate must offer Bearer, got {headers['www-authenticate']!r}")

    def test_a_websocket_upgrade_is_not_gated_on_http_logic(self):
        # Passing through unchecked is deliberate: the MCP app here is
        # transport="http", and a pass-through is visible to a test whereas a
        # silently-broken websocket is not.
        reached = []

        async def app(scope, receive, send):
            reached.append(True)

        guard = self.Guard(app)

        async def receive():
            return {}

        async def send(message):
            pass

        asyncio.run(guard({"type": "websocket", "headers": []}, receive, send))
        self.assertEqual(reached, [True])

    @staticmethod
    def vault_user(scope):
        for key, value in scope["headers"]:
            if key.lower() == b"x-vault-user":
                return value.decode()
        return None


# ---------------------------------------------------------------------------
# The pieces that make the guard reachable
# ---------------------------------------------------------------------------

class BearerLadderTests(unittest.TestCase):
    """resolve_bearer_token -- the one ladder both gates call.

    One credential type reaches it now. A Google sign-in ends in a session
    cookie, and a cookie is not something an MCP client presents, so the Google
    rung is gone rather than merely unused: a rung that still resolved a Google
    subject would be a way in that no other gate offers, which is the drift the
    shared ladder exists to prevent.

    What is left still has to be right about *reasons*. A 401 that says only
    "unauthorized" is indistinguishable between a revoked key, a typo and a
    client sending the wrong header, so the reason is part of the contract.
    """

    KEYS = {"mvk_alice_key": "alice", "mvk_bob_key": "bob"}

    @classmethod
    def setUpClass(cls):
        cls.state, ns = _build_bearer_ladder(cls.KEYS)
        # staticmethod, or `self.ladder(token)` binds it and the call arrives
        # with an extra self -- the same trap as HeaderPrecedenceTests.extract.
        cls.ladder = staticmethod(_lift("src/mem_mcp/api/auth.py", "resolve_bearer_token", dict(ns)))

    def _resolve(self, token):
        return self.ladder(token)

    def test_an_access_key_resolves_to_its_owner(self):
        self.assertEqual(self._resolve("mvk_alice_key"), ("alice", ""))

    def test_a_token_that_names_no_key_is_refused_with_a_reason(self):
        # One test covers the group: all three inputs assert the same two facts —
        # no owner is resolved, and the reason says the token is not a known
        # credential rather than a bare "invalid". The Google ID token is the
        # case that used to be accepted here; it has to be told the truth so the
        # client holding one signs in through the browser instead.
        cases = [
            # Never issued.
            ("a guessed key", "mvk_guess", None),
            # Issued once and since revoked or expired: the store no longer
            # knows it, which is exactly the state the other gate must agree on.
            ("a revoked or expired key", "mvk_bob_key", "mvk_bob_key"),
            ("a Google ID token", "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig", None),
        ]
        for label, token, revoke in cases:
            with self.subTest(token=label):
                if revoke:
                    self.state["known_keys"].pop(revoke)
                user, reason = self._resolve(token)
                self.assertIsNone(user)
                self.assertIn("not a known credential", reason)

    def test_an_empty_token_is_refused_with_a_reason(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                user, reason = self._resolve(value)
                self.assertIsNone(user)
                self.assertIn("no token", reason)

    def test_surrounding_whitespace_is_ignored(self):
        # A key pasted out of a config file arrives with a trailing newline, and
        # "a key with a newline in it" is not a reason to refuse a correct key.
        self.assertEqual(self._resolve("  mvk_alice_key\n"), ("alice", ""))

    def test_no_google_store_is_consulted(self):
        self.state["oauth_lookups"] = 0
        self.state["identity_calls"] = 0
        self._resolve("mvk_alice_key")
        self._resolve("not-a-key")
        self.assertEqual(self.state["oauth_lookups"], 0)
        self.assertEqual(self.state["identity_calls"], 0)

    def test_the_ladder_never_raises(self):
        # Both gates call this from a middleware, so an exception here is a 500 on
        # every request carrying a header rather than the 401 it should be.
        for value in (object(), 12345, b"mvk_alice_key", "\x00"):
            with self.subTest(value=value):
                user, _ = self._resolve(value)
                self.assertIsNone(user)

    def test_a_reason_never_quotes_the_token(self):
        _, reason = self._resolve("mvk_guess_secret_value")
        self.assertNotIn("mvk_guess_secret_value", reason,
                         msg="the reason reaches a response body the client reads")


class BearerCallSiteTests(unittest.TestCase):
    """Both gates must *call* the ladder -- a test of a helper is not a test of
    its call site.

    `resolve_bearer_token` can be perfect while both gates keep resolving
    credentials themselves, and every test above would still pass. These assert
    the call happens inside each function, which is the only seam where "one
    ladder, two gates" can quietly become "two ladders".
    """

    @classmethod
    def setUpClass(cls):
        cls.gui = source_lookup.api_source()

    def _function(self, name):
        tree = ast.parse(self.gui)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == name:
                return ast.get_source_segment(self.gui, node)
        raise AssertionError(f"{name} is not defined in gui.py")

    def test_each_gate_calls_the_shared_ladder_and_resolves_nothing_itself(self):
        # One test covers the group: both gates assert the same fact — the
        # credential decision is delegated to resolve_bearer_token, and the gate
        # does not reach into a store of its own. A second resolve_psk( inside
        # either is the drift this refactor removed, and it would return as an
        # accepted credential the other gate does not accept.
        for gate in ("__call__", "_check_session_auth"):
            with self.subTest(gate=gate):
                source = self._function(gate)
                self.assertIn("resolve_bearer_token(", source)
                self.assertNotIn("resolve_psk(", source)

    def test_the_401_body_advertises_the_credential_that_is_accepted(self):
        # Access key, and only access key: /mcp stopped accepting a Google token
        # when the pasted-token flow went, so a 401 still naming Google would send
        # an operator to a Setup section that no longer exists.
        source = self._function("__call__")
        self.assertTrue("access key" in source or "Access Key" in source,
                        msg="the MCP 401 must still name the access key")
        self.assertTrue("session cookie" in source,
                        msg="the 401 should say what it refuses as well as what it accepts")

    def test_the_guard_resolves_no_identity_of_its_own(self):
        # Scoped to the guard, not the file: `_google_signup` legitimately reads a
        # Google subject -- it is how a vault is created for a first sign-in. What
        # must not exist is a second place that turns a *presented credential*
        # into a vault, which is what a resolution call inside the guard would be.
        source = self._function("__call__")
        for gone in ("google_identity(", "resolve_google_identity",
                     "looks_like_a_google_token", "_google_signup"):
            self.assertNotIn(gone, source,
                             msg="a browser sign-in ends in a cookie; the MCP gate "
                                 "must not resolve a vault from anything else")

    def test_the_guard_exposes_no_second_verification_hook(self):
        # verify_basic was removed when Basic left /mcp. A reintroduced hook is
        # not a no-op, it is an unverified way in.
        self.assertNotIn("verify_basic", self.gui)

    def test_the_shared_ladder_is_defined_once(self):
        tree = ast.parse(self.gui)
        names = [node.name for node in tree.body
                 if isinstance(node, ast.FunctionDef)]
        self.assertEqual(names.count("resolve_bearer_token"), 1)


class AuthGuardLoggingTests(unittest.TestCase):
    """A refused GUI/API request must leave a record, like the MCP guard's does.

    `/api/*` answered 401 with nothing in the log: the access log had the status
    and no reason, and the `/gui` redirect was equally invisible. The MCP guard
    next door already logs its denials at WARNING, so the gap was one path, not
    a policy.
    """

    class _Response:
        def __init__(self, body=None, status_code=200, url=None):
            self.body = body
            self.status_code = status_code
            self.url = url

    class _Request:
        def __init__(self, path, user=None, method="GET"):
            self.path = path
            self.user = user
            self.method = method
            self.state = types.SimpleNamespace()

    def _guard(self):
        namespace = {
            "_request_path": lambda request: request.path,
            "_check_session_auth": lambda request: request.user,
            "JSONResponse": lambda body, status_code=200: self._Response(body, status_code),
            "RedirectResponse": lambda url, status_code=307: self._Response(
                url=url, status_code=status_code),
            "mem": types.SimpleNamespace(
                BASE_URL="", logger=logging.getLogger("memory-vault")),
            "Request": object,
        }
        return _lift("src/mem_mcp/api/middleware.py", "auth_guard", namespace)

    @staticmethod
    async def _call(guard, request):
        async def call_next(_request):
            return "next"

        return await guard(request, call_next)

    def test_an_unauthenticated_api_request_is_logged(self):
        response = None
        with self.assertLogs("memory-vault", level="WARNING") as caught:
            response = asyncio.run(self._call(self._guard(), self._Request("/api/facts")))
        self.assertEqual(response.status_code, 401)
        self.assertIn("/api/facts", "\n".join(caught.output))

    def test_the_gui_redirect_is_not_silent_either(self):
        with self.assertLogs("memory-vault", level="INFO") as caught:
            response = asyncio.run(
                self._call(self._guard(), self._Request("/gui/dashboard")))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/gui/dashboard", "\n".join(caught.output))


class WiringTests(unittest.TestCase):
    """The parts that are not in the guard itself but decide whether it runs."""

    @classmethod
    def setUpClass(cls):
        cls.server = _read("server.py")
        cls.gui = source_lookup.api_source()
        cls.nginx = _read("..", "nginx_snippet.conf")
        cls.dashboard = source_lookup.dashboard_source()

    def test_the_mcp_app_is_mounted_behind_the_guard(self):
        self.assertIn("McpAuthGuard(mcp_app)", self.server)

    def test_nginx_no_longer_authenticates_the_mcp_route(self):
        # Not cosmetic: nginx can only check a user and password against a file
        # on the host, so with auth_basic still present a Bearer PSK is rejected
        # before it is ever forwarded and the guard below never runs.
        block = self.nginx.split("location /mem-mcp/mcp")[1].split("location")[0]
        # Comments are stripped first: this file explains at length why
        # $remote_user is gone, and a token search would read its own
        # explanation as the thing it forbids.
        directives = "\n".join(
            line.split("#")[0] for line in block.splitlines()
        ).lower()
        self.assertNotIn("auth_basic", directives,
                         "auth_basic on the MCP location blocks access keys entirely")
        self.assertNotIn("remote-user", directives,
                         "$remote_user is empty now that nothing authenticates it")

    def test_the_live_audio_route_forwards_the_websocket_upgrade(self):
        """nginx strips `Upgrade` and `Connection` unless they are set.

        Without this location the handshake reaches uvicorn as a plain GET,
        matches no WebSocketRoute, falls through to the catch-all MCP mount and
        is refused with a 401 naming an access key -- which is the report this
        block exists to stop. The app's own 426 is a diagnosis, not a substitute
        for forwarding the headers.
        """
        marker = "location /mem-mcp/api/live/stream/"
        self.assertIn(marker, self.nginx,
                      "the audio route needs its own location block")
        block = self.nginx.split(marker, 1)[1].split("location ", 1)[0]
        directives = "\n".join(
            line.split("#")[0] for line in block.splitlines()
        )
        self.assertIn("proxy_pass http://localhost:8086/api/live/stream/",
                      directives)
        self.assertIn("proxy_http_version 1.1", directives)
        self.assertIn("proxy_set_header Upgrade $http_upgrade", directives)
        self.assertIn('proxy_set_header Connection "upgrade"', directives)

    def test_the_session_middleware_is_the_persistent_one(self):
        self.assertIn("VaultSessionMiddleware", self.gui)
        self.assertNotIn("starlette.middleware.sessions", self.gui,
                         "A cookie-resident session cannot survive a rebuild")

    def test_login_clears_the_session_before_writing_the_user(self):
        # clear() first is what makes the middleware mint a *new* id rather
        # than upgrading the one the browser already had.
        body = _function_source("src/mem_mcp/api/auth.py", "api_login")
        self.assertLess(body.index("session.clear()"), body.index('session["user"]'))

    def test_no_page_can_still_print_a_password(self):
        for name in ("dashboard", "landing"):
            # The dashboard is an entry template: its pages live in
            # partials/, so the expanded source is what must be scanned.
            source = (source_lookup.dashboard_source() if name == "dashboard"
                      else _read("templates", f"{name}.html"))
            self.assertNotIn("AUTH_PASS", source,
                             f"{name}.html still renders a password")
            self.assertNotIn("AUTH_BASE64", source,
                             f"{name}.html still renders a base64 Basic credential")

    def test_access_keys_are_managed_inside_the_setup_page(self):
        setup = self.dashboard.split('<div id="page-setup"')[1]
        graph = self.dashboard.split('<div id="page-graph"')[0]
        # The section belongs after page-graph in the file; what matters is
        # that it is before page-setup closes, i.e. inside it.
        self.assertIn('id="psk-list"', setup)
        self.assertIn("createPSK()", setup)
        self.assertIn("revokePSK(", setup)
        self.assertNotIn('id="psk-list"', graph)

    def test_the_access_keys_list_is_loaded_once_per_visit(self):
        # Same shape as loadSavepoints: init() and switchTab('setup') both fire
        # on first paint, so without the gate that is two requests.
        self.assertIn("psksLoaded = false", self.dashboard)
        self.assertIn("if (psksInFlight) return psksInFlight", self.dashboard)
        self.assertIn("if (psksLoaded && !force) return Promise.resolve()", self.dashboard)

    def test_the_psk_renderer_does_not_refetch_its_own_input(self):
        # A renderer that refetches loops: render -> fetch -> render. The
        # backup panel measured 500+ requests for one finished backup this way.
        body = _js_function_source("templates/dashboard.html", "renderPSKs")
        self.assertNotIn("api.get", body)
        self.assertNotIn("loadPSKs", body)


class SetupPageAuthGuidanceTests(unittest.TestCase):
    """The Setup page must tell a user how to authenticate, not just where.

    The one thing a user cannot infer from a 401 is which of three mechanisms
    failed. Observed while writing this: a client reported "Incompatible auth
    server: does not support dynamic client registration", which is what an
    MCP client says when it gets a 401, assumes the server speaks OAuth, and
    finds that it does not. The actual cause was a proxy answering with its own
    Basic challenge before the key ever arrived. Nothing in the UI said either
    of those things, so the only way to find it was to read the source.

    These are guards on guidance text, which is unusual, and the reason is that
    the text is the fix. Each assertion below names a failure a user cannot
    self-diagnose from the error they are shown.
    """

    @classmethod
    def setUpClass(cls):
        cls.dashboard = source_lookup.dashboard_source()
        cls.landing = _read("templates/landing.html")

    def _between(self, start, end):
        """The slice between two markers.

        Asserting a word appears somewhere in a 5700-line template is the
        `assertIn`-over-the-whole-file trap: it passes on any page that happens
        to contain the word, which is not the same as the guidance existing.
        Each assertion below is scoped to the block that owns the text.
        """
        i = self.dashboard.find(start)
        self.assertTrue(i > 0, msg=f"missing marker: {start!r}")
        j = self.dashboard.find(end, i)
        self.assertTrue(j > i, msg=f"missing closing marker after {start!r}: {end!r}")
        return self.dashboard[i:j]

    def test_the_intro_says_the_key_is_sent_on_every_request(self):
        # "every request" is the property that explains why a client that
        # worked once can still fail later, and why this is not a login.
        intro = self._between("<h2 style=\"margin-top:0;\">🔌 MCP Setup",
                              "setup-grid")
        self.assertIn("every", intro.lower())
        self.assertIn("no OAuth login", intro,
                      msg="the intro must say there is nothing to log into")

    def test_the_oauth_misdiagnosis_is_named_on_the_page(self):
        # The exact string the client prints. A user searching their error
        # message must land on the paragraph that explains it, and it must say
        # the cause is a missing header rather than blaming OAuth.
        block = self._between("When a client refuses to connect",
                              "{% if IS_ADMIN %}")
        lower = block.lower()
        self.assertIn("dynamic client registration", lower)
        self.assertIn("missing header", lower)

    def test_the_surface_table_names_all_three_paths(self):
        # One credential per surface is the rule the guard enforces, and the
        # table is the only place a user learns it before trying.
        table = self._between("Which credential goes where",
                              "any other path")
        for path in ("/mcp", "/gui", "/api/*"):
            self.assertIn(path, table,
                          msg=f"the credential table does not cover {path}")

    def test_the_mcp_row_says_a_cookie_and_basic_are_refused(self):
        # Scoped to the /mcp row alone: "refused" appearing anywhere on the page
        # says nothing about whether the row that matters says it.
        table = self._between("Which credential goes where", "any other path")
        mcp_row = table.split("/gui, /api/*")[0]
        self.assertIn("refused", mcp_row.lower(),
                      msg="the /mcp row must say the other credentials are refused")
        self.assertIn("Bearer", mcp_row)

    def test_the_page_warns_about_a_proxy_challenge(self):
        # The failure this section was written for: nginx answers auth_basic
        # itself and never forwards the key, so the app is never even asked.
        block = self._between("When a client refuses to connect", "{% if IS_ADMIN %}")
        self.assertIn("auth_basic", block)
        # And the tell the user can actually observe, not just the mechanism.
        self.assertIn("Basic", block)

    def test_a_key_can_be_tested_without_a_client(self):
        # The curl snippet is the diagnostic, not decoration: it distinguishes a
        # bad key (JSON 401 from this app) from a blocked request (HTML 401
        # from the proxy) in one step, which no client-side message does.
        # The paragraph explaining what to read in the response sits after the
        # snippet, so the block runs to the end of the section rather than to
        # the first </pre>.
        block = self._between("Check it by hand", "{% if IS_ADMIN %}")
        self.assertIn("curl", block)
        self.assertIn("-X POST", block)
        # -i is not decoration. The block tells the user to read the
        # WWW-Authenticate line, and without -i curl prints no response
        # headers, so the diagnostic silently stops working while this test
        # stays green. Removing -i re-injection did not fail until this
        # assertion existed.
        self.assertIn("curl -i ", block,
                      msg="-i must be there or the WWW-Authenticate line is invisible")
        self.assertIn("WWW-Authenticate", block)

    def test_both_snippets_are_filled_when_a_key_is_created(self):
        # A placeholder the user has to hand-edit is where a wrong header comes
        # from. Both snippets are filled from the same key at creation time.
        body = _js_function_source("templates/dashboard.html", "showNewPSK")
        self.assertIn("mcp-connect-cmd", body)
        self.assertIn("mcp-connect-json", body)
        # Both must carry the same Bearer header, or the two paths disagree.
        self.assertIn("Authorization: Bearer ' + key", body)
        self.assertIn("headers: { Authorization: 'Bearer ' + key }", body)

    def test_the_json_snippet_is_written_as_text_not_markup(self):
        # showNewPSK is the one place a secret is written into the page. The
        # key is browser-generated so it cannot contain markup today; this is
        # not a reason to hand it a parser.
        #
        # This assertion pins the assignment, not the word "textContent".
        # The first version searched from the getElementById call, whose window
        # covers three unrelated textContent writes plus a comment mentioning
        # both words -- so rewriting the secret-bearing write as innerHTML
        # passed green. Re-injection is what caught it.
        body = _js_function_source("templates/dashboard.html", "showNewPSK")
        self.assertIn("json.textContent = JSON.stringify({", body,
                      msg="the key must reach the snippet through textContent")
        self.assertNotIn("json.innerHTML", body,
                         msg="the key must never be written through a markup parser")

    def test_the_config_snippet_is_valid_json_once_rendered(self):
        # The snippet is emitted as literal markup for the placeholder state and
        # rewritten by JS. Hand-editing the placeholder JSON is the failure the
        # rewrite exists to prevent, so it has to parse as-is: a missing comma
        # or a stray backslash in the template is invisible until a client
        # silently refuses the config.
        try:
            import json
        except ImportError:
            self.skipTest("json is stdlib but unavailable here")
        raw = self.dashboard.split('<code id="mcp-connect-json">')[1]
        raw = raw.split("</code>")[0]
        placeholder = "mvk_REPLACE_ME"
        text = (raw.replace("&lt;", "<").replace("&gt;", ">")
                   .replace("&amp;", "&").replace("&quot;", '"')
                   .replace("{{MCP_URL}}", "/mem-mcp/mcp")
                   .replace("{{PSK_PREFIX}}", placeholder)
                   # The template shows a prefix plus a written-out placeholder,
                   # which is not a key; substitute the whole thing so what is
                   # parsed is the shape showNewPSK actually emits.
                   .replace(placeholder + "<your-access-key>", placeholder))
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            self.fail(f"the config-file snippet is not valid JSON: {exc}\n{text}")
        server = parsed["mcpServers"]["memory-vault"]
        self.assertEqual(server["url"], "/mem-mcp/mcp")
        self.assertEqual(server["headers"]["Authorization"],
                         f"Bearer {placeholder}")

    def test_the_landing_page_creates_the_key_before_asking_for_the_command(self):
        # Step order is the whole content of that page. Telling someone to run
        # a command containing a key that step 2 then tells them to create is
        # backwards, and the placeholder is what they would run.
        create = self.landing.find("Create an access key")
        run = self.landing.find("claude mcp add")
        self.assertTrue(create > 0, msg="the landing page lost the create-a-key step")
        self.assertTrue(run > 0, msg="the landing page lost the connect command")
        self.assertLess(create, run,
                        msg="the key must be created before the command that needs it")

    def test_the_asr_key_field_is_inside_a_real_form(self):
        # Chrome prints "Password field is not contained in a form" for a
        # type="password" input outside one, and a password manager that cannot
        # find the form offers to save the asr-mcp key under this site instead.
        # The field is a secret, so the wrapping is functional, not decoration.
        # The marker is the opening tag, so a regression to a <div> fails as a
        # missing marker rather than passing on a field that is merely close to
        # a form.
        block = self._between('<form id="asr-token-form"', 'id="asr-token-hint"')
        self.assertIn("</form>", block)
        self.assertIn('id="asr-token-input"', block)
        # Enter in the field must reach the same handler as the button, or the
        # form swallows the keystroke and nothing happens.
        self.assertIn("onsubmit=\"saveAsrToken(); return false;\"", block)

    def test_only_the_save_button_submits_the_asr_key_form(self):
        # Every <button> inside a form defaults to type="submit". Test and Clear
        # are not saves, and without an explicit type the submit handler runs
        # saveAsrToken() first -- so Clear would toast "Paste an asr-mcp API key
        # first" before it cleared anything.
        block = self._between('<form id="asr-token-form"', 'id="asr-token-hint"')
        self.assertIn('<button id="asr-token-save" type="submit"', block)
        for button in ("asr-token-test", "asr-token-clear"):
            with self.subTest(button=button):
                start = block.find(f'<button id="{button}"')
                self.assertTrue(start > 0, msg=f"{button} is missing from the card")
                tag = block[start:block.index(">", start)]
                self.assertIn('type="button"', tag,
                              msg=f"{button} would submit the form and run "
                                  f"saveAsrToken() on the way")


def _function_source(relative_path, name):
    """The source of one top-level Python function, by name."""
    source = source_lookup.read(relative_path)
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{name} is not defined in {relative_path}")


def _js_function_source(relative_path, name):
    """The source of one top-level JS function, by brace matching.

    The dashboard is a template, so `ast` cannot read it, and a substring search
    for the function name would match the call sites in the onclick handlers --
    which is how a guard on a renderer ends up asserting about its caller.
    Matching the body is what makes this about the body.
    """
    source = source_lookup.template_text(relative_path)
    marker = f"function {name}("
    start = source.find(marker)
    if start == -1:
        raise AssertionError(f"{name} is not defined in {relative_path}")
    depth, index = 0, source.index("{", start)
    begin = index
    while index < len(source):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
        index += 1
    raise AssertionError(f"unbalanced braces in {name}")


def _module_node(relative_path, node_name):
    """The AST node for a top-level def/class, for tests that must not match prose."""
    tree = ast.parse(source_lookup.read(relative_path))
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == node_name:
            return node
    raise AssertionError(f"{node_name} is not defined in {relative_path}")


def _lift_undecorated(relative_path, node_name, namespace):
    """As `_lift`, but drops decorators.

    A decorator is part of `ast.get_source_segment`'s output, so exec'ing the
    segment as written would run it first and could register or wrap the
    function instead of handing back the function itself. Dropping decorators
    explicitly means the test reads as "the function itself", and a future
    decorator on the function under test does not silently change what is
    being exercised.
    """
    source = source_lookup.read(relative_path)
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == node_name:
            # Rebuild the node without its decorators, keeping its kind -- an
            # AsyncFunctionDef reconstructed as a FunctionDef silently stops
            # being awaitable and fails as "NoneType can't be awaited", which
            # reads like a defect in the middleware rather than in the harness.
            bare = type(node)(
                name=node.name, args=node.args, body=node.body,
                decorator_list=[], returns=node.returns, type_comment=None,
                lineno=node.lineno, col_offset=node.col_offset,
                # end_lineno/end_col_offset are not optional here: without them
                # get_source_segment returns None and compile() rejects it. The
                # span runs from `async def` (which is what node.lineno points
                # at, not the decorator) to the end of the body, so the
                # decorator is excluded by construction rather than by slicing.
                end_lineno=node.end_lineno, end_col_offset=node.end_col_offset)
            segment = ast.get_source_segment(source, bare)
            exec(compile(segment, relative_path, "exec"), namespace)
            return namespace[node_name]
    raise AssertionError(f"{node_name} is not defined in {relative_path}")


# ---------------------------------------------------------------------------
# /gui and /api/* — the OTHER half of the trust chain
# ---------------------------------------------------------------------------

def _leaky_extract(headers):
    """What extract_user_from_headers does: trust whatever names a user.

    Prefixed to make its role obvious at the injection site, because a stub that
    looks like a helper is a stub somebody will "clean up" later.
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    if lowered.get("x-vault-user"):
        return lowered["x-vault-user"].strip()
    auth = lowered.get("authorization", "")
    if auth.lower().startswith("basic "):
        parts = auth.split()
        if len(parts) == 2:
            decoded = base64.b64decode(parts[1]).decode("utf-8", "replace")
            if ":" in decoded:
                return decoded.split(":", 1)[0]
    for name in ("remote-user", "x-remote-user", "x-user", "x-forwarded-user"):
        if lowered.get(name):
            return lowered[name]
    return "anonymous"


class _Request:
    """The attributes auth_guard and _user actually touch."""

    def __init__(self, path, headers=None, session=None, root_path="", method="GET"):
        # auth_guard records the refused method alongside the path; a real
        # Request always carries it, so the stub must too.
        self.method = method
        # `Request.url.path` is root_path + path, and uvicorn sets
        # `scope["path"]` to the full request path too -- Starlette's *router*
        # is what strips root_path. Modelling both is what makes a prefixed
        # deployment testable: a stub carrying only the unprefixed path cannot
        # reproduce the defect that silently disabled the gate.
        self.scope = {
            "type": "http",
            "path": root_path + path,
            "root_path": root_path,
        }
        self.url = types.SimpleNamespace(path=root_path + path)
        self.headers = headers or {}
        self.session = {} if session is None else session
        self.state = types.SimpleNamespace()


class _Response:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.status_code = kwargs.get("status_code")



class AdminGuardTests(unittest.TestCase):
    """The Service tab's operations require the configured admin, not just a login.

    Model unload, backup/restore, reclassify and dedup are vault-wide or
    server-wide: a restore overwrites the whole vault, a reclassify rewrites
    every client assignment, an unload evicts a model from a GPU other users
    are paying a cold load for. Gating them on "whoever is logged in" would
    make them reachable by any account, so they require the one name in
    `MEM_ADMIN_USER` -- and when that is unset, by nobody.
    """

    class _HTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    def _guard(self, admin_user):
        """Lift _require_admin with is_admin_user bound to `admin_user`."""
        namespace = {
            "HTTPException": self._HTTPException,
            "mem": types.SimpleNamespace(is_admin_user=lambda u: bool(admin_user) and u == admin_user),
            "_require_user": lambda request: request.session.get("user"),
        }
        return source_lookup.lift("src/mem_mcp/api/deps.py", "_require_admin", namespace)

    def test_a_non_admin_is_refused_with_a_reason(self):
        guard = self._guard("root")
        with self.assertRaises(self._HTTPException) as ctx:
            guard(types.SimpleNamespace(session={"user": "alice"}, state=types.SimpleNamespace()))
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("administrator", ctx.exception.detail)

    def test_the_configured_admin_gets_through(self):
        guard = self._guard("root")
        request = types.SimpleNamespace(session={"user": "root"}, state=types.SimpleNamespace())
        self.assertEqual(guard(request), "root")

    def test_no_admin_configured_means_nobody_gets_through(self):
        """Empty MEM_ADMIN_USER disables the Service tab entirely."""
        guard = self._guard("")
        with self.assertRaises(self._HTTPException) as ctx:
            guard(types.SimpleNamespace(session={"user": "root"}, state=types.SimpleNamespace()))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_the_service_endpoints_require_admin_not_just_a_login(self):
        """Every moved endpoint must call _require_admin, not _require_user.

        A source assertion rather than a behavioural one: the guard is the
        whole feature, and a handler that quietly reverts to _require_user
        would leave the tab visible to every account with no error anywhere.
        """
        source = source_lookup.api_source()
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if node.name not in (
                "api_start_reclassify", "api_reclassify_status",
                "api_list_savepoints", "api_run_backup", "api_run_restore",
                "api_backup_status", "api_find_duplicates", "api_merge_duplicates",
                "api_generate_duplicate_draft", "api_unload_model",
                # The admin surface added with the Service tab's account
                # management: the same gate, and the same two failure modes.
                # `api_admin_delete_user` is the one that destroys credentials,
                # so it is the one most worth pinning here — its own refusals
                # are covered behaviourally by AdminUserEndpointTests below.
                "api_admin_list_users", "api_admin_disable_user",
                "api_admin_enable_user", "api_admin_delete_user",
                "api_admin_consistency", "api_admin_repair",
            ):
                continue
            segment = ast.get_source_segment(source, node)
            self.assertIn("_require_admin", segment,
                          msg=f"{node.name} must require the admin, not just a login")
            self.assertNotIn("_require_user(request)", segment,
                             msg=f"{node.name} still calls _require_user directly")


class UserTableTests(unittest.TestCase):
    """`_user_table` — which rows the admin can actually act on, and why.

    The table merges three stores into one row per vault, and the interesting
    part is not the merge: it is that the three sources produce **three
    different half-worked operations**, and a row that offers a button which
    404s is worse than a row that offers nothing.

      * a registered signup has a `credentials` row, so Disable writes
        `disabled_at` and Enable clears it;
      * a Google-only vault has *no* credentials row, so there is no
        `disabled_at` to set and Disable answers 404 — but Delete still works,
        because it removes the identity link as well;
      * an htpasswd account cannot be suspended *or* deleted from here: the
        file is mounted `:ro`, so the password path is not the only way in.

    So `can_manage` and `can_delete` are two separate booleans, not one. The
    version that shipped `can_manage` alone got the Google case wrong — it
    offered a Disable button that the endpoint refused — and a single boolean
    is what allowed that.
    """

    @staticmethod
    def _runner(credentials=(), google=(), htpasswd=(), admins=()):
        """Lift `_user_table` over three stub stores and return the rows."""
        seen = []
        namespace = {
            "logging": _NullLogger(),
            "mem": types.SimpleNamespace(
                is_admin_user=lambda u: u in set(admins)),
            "list_credentials": lambda: [dict(c) for c in credentials],
            "list_all_google_identities": lambda: [dict(g) for g in google],
            "list_htpasswd_users": lambda: list(htpasswd),
            "seen": seen,
        }
        source_lookup.lift("src/mem_mcp/api/deps.py", "_user_table", namespace)
        seen.append(namespace["_user_table"]())
        return seen[-1]

    @staticmethod
    def _row(rows, name):
        return next(r for r in rows if r["user_id"] == name)

    def test_a_registered_account_can_be_suspended_and_deleted(self):
        rows = self._runner(
            credentials=[{"user_id": "alice", "email": "a@x", "email_verified_at": 1.0,
                          "created_at": 10, "updated_at": 10, "disabled_at": None}])
        row = self._row(rows, "alice")
        self.assertEqual(row["sources"], ["password"])
        self.assertTrue(row["can_manage"])
        self.assertTrue(row["can_delete"])
        self.assertEqual(row["manage_note"], "")

    def test_a_google_only_vault_can_be_deleted_but_not_suspended(self):
        """The case a single `can_manage` boolean gets wrong.

        There is no credentials row to write `disabled_at` into, so Disable
        answers 404. Delete still works — it removes the identity link — so
        collapsing the two into one flag either offers a button that 404s or
        hides the operation that does work.
        """
        rows = self._runner(
            google=[{"provider": "google", "user_id": "bob@x", "email": "bob@x",
                     "display_name": "Bob", "created_at": 20, "last_used_at": 20}])
        row = self._row(rows, "bob@x")
        self.assertEqual(row["sources"], ["google"])
        self.assertFalse(row["can_manage"], "a vault with no password row cannot be suspended")
        self.assertTrue(row["can_delete"], "delete removes the identity link, so it must stay available")
        self.assertIn("delete only", row["manage_note"])

    def test_an_htpasswd_account_is_read_only_and_says_which_reason(self):
        rows = self._runner(htpasswd=["operator"])
        row = self._row(rows, "operator")
        self.assertEqual(row["sources"], ["htpasswd"])
        self.assertFalse(row["can_manage"])
        self.assertFalse(row["can_delete"])
        self.assertIn("htpasswd", row["manage_note"])

    def test_htpasswd_beats_a_registration_row_and_the_reason_says_so(self):
        """One account in two stores: the read-only reason must win.

        The htpasswd password path stays open whatever `disabled_at` says, so a
        row offered as manageable here would be a half-working Disable — and
        the operator needs the htpasswd reason, not the registration one.
        """
        rows = self._runner(
            credentials=[{"user_id": "dupe", "email": "", "email_verified_at": None,
                          "created_at": 1, "updated_at": 1, "disabled_at": None}],
            htpasswd=["dupe"])
        row = self._row(rows, "dupe")
        self.assertEqual(sorted(row["sources"]), ["htpasswd", "password"])
        self.assertFalse(row["can_manage"])
        self.assertFalse(row["can_delete"])
        self.assertIn("htpasswd", row["manage_note"])

    def test_the_admin_row_is_flagged_and_never_editable_here(self):
        rows = self._runner(
            credentials=[{"user_id": "root", "email": "", "email_verified_at": None,
                          "created_at": 1, "updated_at": 1, "disabled_at": None}],
            admins=["root"])
        row = self._row(rows, "root")
        self.assertTrue(row["is_admin"])
        # `can_manage` is about the store, not about the admin flag: the
        # endpoint refuses self-delete and admin-delete separately, and the UI
        # shows the buttons and reports the refusal. Collapsing it here would
        # mean a row whose affordance and whose behaviour disagree.

    def test_no_hash_or_verification_token_ever_reaches_a_row(self):
        rows = self._runner(
            credentials=[{"user_id": "alice", "email": "", "email_verified_at": None,
                          "password_hash": "scrypt$secret", "verification_token": "tok",
                          "created_at": 1, "updated_at": 1, "disabled_at": None}])
        row = self._row(rows, "alice")
        self.assertNotIn("password_hash", row)
        self.assertNotIn("verification_token", row)
class AdminUserEndpointTests(unittest.TestCase):
    """api_admin_delete_user — the refusals, driven rather than read.

    `AdminGuardTests` above answers "is this behind the admin guard". That is a
    source assertion, and it is the right one for a gate: the property is that a
    call is *present*. It says nothing about what the handler does once it is
    past the guard, and this handler's whole value is what it does and refuses
    to do — it is the only endpoint in the app that destroys credentials.

    So this drives the real function with stubs. Four stores are involved
    (`credentials`, google identities, sessions, access keys) and each is an
    independent way in; a version that removed the password row and left the
    access key behind would produce an account that no longer exists and an MCP
    client that can still read the vault. Asserting the *return shape* alone
    would not catch it, because `removed` is a dict the handler fills in from
    whatever the stubs return — so every stub here records that it was called,
    and the assertions are on the calls.
    """

    class _HTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    # Which of the four stores each case says the account exists in. All four
    # truthy is the real account; all four falsy is an account in no store.
    def _runner(self, admin="root", admins=None, exists=None, htpasswd=(),
                handler="api_admin_delete_user"):
        """Lift `handler` with every store stubbed, and return (call, calls).

        `exists` defaults to "present everywhere", which is the case that has to
        work; the refusals then come from what is *not* in it. `admins` defaults
        to just the caller, so the `mem.is_admin_user(key)` refusal is
        unreachable unless a test opens it deliberately.
        """
        exists = set(("credentials", "google", "sessions", "psks")) if exists is None else set(exists)
        admins = (admin,) if admins is None else tuple(admins)
        calls = []

        def _store(kind, result=True):
            def stub(key, *args, **kwargs):
                calls.append((kind, key))
                return result if kind in exists else 0
            return stub

        namespace = {
            "HTTPException": self._HTTPException,
            "Request": object,          # only ever an annotation
            "logging": _NullLogger(),
            "_require_admin": lambda request: admin,
            # `_require_user` is here so that downgrading this handler to a
            # plain login check reaches an *assertion* rather than a NameError.
            # A stub that only names what the correct code calls reports green
            # on the very defect the behavioural tests exist to catch, and does
            # it by failing in the harness — which is indistinguishable, in a
            # summary, from the guard working.
            "_require_user": lambda request: admin,
            "mem": types.SimpleNamespace(is_admin_user=lambda u: u in admins),
            "normalise_username": lambda u: (u or "").strip().lower(),
            "list_htpasswd_users": lambda: list(htpasswd),
            "get_credentials": lambda key: {"user_id": key} if "credentials" in exists else None,
            "delete_credentials": _store("credentials"),
            "delete_google_identities": _store("google"),
            "delete_sessions_for_user": _store("sessions"),
            "revoke_all_psks": _store("psks"),
        }
        fn = _lift_undecorated("src/mem_mcp/api/routes_admin.py", handler, namespace)

        def run(**kwargs):
            # The handlers are `async def`, so an un-awaited coroutine would
            # enter no function at all and every assertion below would report
            # green against a handler that was never called.
            return asyncio.run(fn(**kwargs))

        return run, calls

    def _assert_no_store_was_touched(self, calls):
        self.assertEqual(
            calls, [],
            msg=("a refusal must not touch any store — this is the irreversible "
                 f"half of the endpoint: {calls}"),
        )

    def test_deleting_an_account_removes_every_credential_in_every_store(self):
        """The four stores are independent ways in; all four must be closed.

        Each one is a separate assertion rather than one "all were called"
        check, because the shape of the defect is a *missing* store: a handler
        that dropped `revoke_all_psks` returns a perfectly well-formed `removed`
        dict with three true values and one absent key, and only a per-store
        assertion can tell that from a refusal.
        """
        run, calls = self._runner()
        body = run(user_id="alice", request=object())
        for kind in ("credentials", "google", "sessions", "psks"):
            with self.subTest(store=kind):
                self.assertIn((kind, "alice"), calls,
                              msg=f"the {kind} store was never cleared")
        # `normalise_username` lowercases; the handler must pass the derived key,
        # not the raw path segment, or a mixed-case id would silently miss.
        self.assertEqual(body["user_id"], "alice")
        self.assertEqual(
            sorted(body["removed"]),
            ["access_keys", "credentials", "google_identities", "sessions"],
            msg="every store must be reported, or the UI shows a partial delete",
        )
        for kind in ("credentials", "google_identities", "sessions", "access_keys"):
            with self.subTest(reported=kind):
                self.assertTrue(body["removed"][kind])

    def test_it_refuses_to_delete_the_account_the_caller_is_signed_in_as(self):
        """The lockout by a route one click away.

        `_require_admin` already narrowed the caller to the configured admin, so
        this refusal is only reachable when a *second* admin exists — which is
        the deployment where the delete would otherwise strand the app with
        `MEM_ADMIN_USER` naming an account that no longer exists.
        """
        run, calls = self._runner(admin="root")
        with self.assertRaises(self._HTTPException) as ctx:
            run(user_id="root", request=object())
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("signed in as", ctx.exception.detail)
        self._assert_no_store_was_touched(calls)

    def test_it_refuses_to_delete_the_configured_admin_account(self):
        """A different admin deleting the one named in MEM_ADMIN_USER.

        Reachable whenever the app has more than one admin, and it is the same
        lockout by a different route than the refusal above, so it is a separate
        branch in the handler and gets its own assertion. The admin set is
        widened deliberately — with only the caller as admin the branch is
        unreachable and the test would pass for the wrong reason.
        """
        run, calls = self._runner(admin="root", admins=("root", "second-admin"))
        with self.assertRaises(self._HTTPException) as ctx:
            run(user_id="second-admin", request=object())
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("MEM_ADMIN_USER", ctx.exception.detail)
        self._assert_no_store_was_touched(calls)

    def test_an_account_in_no_store_is_a_404_and_not_a_crash(self):
        """Nothing to delete is a 404, and it must be raised, not returned.

        Every store stub answers falsy, which is also the shape a store failure
        produces; a handler that let the `if not any(removed.values())` branch
        fall through would return `ok: True` for an account it never touched,
        and the UI would then say "deleted" about nothing.
        """
        for label, exists, htpasswd in (
            ("no store at all", (), ()),
            ("htpasswd row only, which this endpoint cannot delete", (), ("alice",)),
        ):
            with self.subTest(account=label):
                run, calls = self._runner(exists=exists, htpasswd=htpasswd)
                with self.assertRaises(self._HTTPException) as ctx:
                    run(user_id="alice", request=object())
                self.assertEqual(ctx.exception.status_code, 404, msg=ctx.exception.detail)
                self.assertIn("alice", ctx.exception.detail)

    def test_the_response_says_the_vault_records_were_kept(self):
        """A "delete" that kept a vault has to be able to say so out loud.

        Nothing here deletes by `userId`: the facts, diary entries, clients and
        projects stay in Neo4j and Qdrant. If that flag ever silently goes
        false, the UI says "account deleted" over a vault that is still there and
        still findable through the old userId.
        """
        run, _ = self._runner()
        body = run(user_id="alice", request=object())
        self.assertIs(body["vault_records_kept"], True,
                      msg="the endpoint must report that the vault survived")
class ApiAuthTests(unittest.TestCase):
    """The GUI/API gate, which is a *different* gate from McpAuthGuard.

    Everything asserted here was reachable with
    `Authorization: Basic base64(alice:anything)`. `_check_session_auth`
    decoded the header, took the username and discarded the password, so
    `_require_user` in all ~60 handlers was a "did somebody hand us a username"
    check rather than an authentication check. McpAuthGuard verifies the same
    header — but it wraps only the MCP mount, and nginx has no auth_basic on
    the GUI location, so nothing verified it on this path.

    These are lifted from gui.py rather than reimplemented, because a
    hand-written copy of an auth check is worth exactly nothing.
    """

    PASSWORDS = {("alice", "correct-horse"), ("bob", "hunter2")}
    KEYS = {"mvk_alice_key": "alice", "mvk_bob_key": "bob"}

    @classmethod
    def setUpClass(cls):
        namespace = {
            "base64": base64,
            "logging": _NullLogger(),
            "HTTPException": type("HTTPException", (Exception,), {}),
            "Request": object,          # only ever an annotation
            # `mem` carries a faithful extract_user_from_headers, not just
            # BASE_URL. Without it, re-introducing the header fallback in `_user`
            # fails as an AttributeError on the stub -- the suite goes red, but
            # on a gap in the harness rather than on the property under test,
            # and a defect that read the headers inline would slip past
            # entirely. A stub must be complete enough that the *defect* is what
            # the assertion sees.
            "mem": types.SimpleNamespace(
                BASE_URL="/mem-mcp",
                extract_user_from_headers=_leaky_extract,
                # auth_guard records refusals through mem.logger; a stub without
                # it fails as an AttributeError instead of on the property.
                logger=logging.getLogger("memory-vault")),
            "JSONResponse": _Response,
            "RedirectResponse": _Response,
            # Records every verification so a test can assert *that* it happened
            # and not merely that the outcome was right.
            "_verify_htpasswd": cls._verify,
        }
        # Same shared ladder McpAuthGuard drives, so both gates are held to one
        # definition of "which credential wins" -- which is the whole reason it
        # is a function rather than two inlined branches.
        state, ladder_ns = _build_bearer_ladder(cls.KEYS)
        cls.state = state
        namespace.update(ladder_ns)
        # Same reason as GuardCase, and the same trap: _check_session_auth
        # delegates to the shared ladder, so the real function has to be lifted
        # into *this* namespace -- exec'ing it into a copy would leave the
        # function's globals looking somewhere _check_session_auth cannot see,
        # and the failure reads as "resolve_bearer_token is not defined" rather
        # than as the harness mistake it is.
        cls.ladder_fn = staticmethod(
            _lift("src/mem_mcp/api/auth.py", "resolve_bearer_token", namespace))
        cls.verifications = []
        cls.registered_checks = []
        ns = dict(namespace)
        ns["_verify_htpasswd"] = lambda u, p: ApiAuthTests._verify(u, p)
        # The prefix helper the gate compares prefixes with. Lifted into the
        # same namespace rather than stubbed: a stub here would decide the
        # answer, and the root_path deployment is the case it exists for.
        _lift("src/mem_mcp/api/auth.py", "_request_path", ns)
        # _check_session_auth now calls _verify_account (gui.py), the two-store
        # check that consults the registered-account table before falling back to
        # htpasswd. The stub has to mirror that order rather than just call
        # htpasswd, or the suite keeps passing while the store this feature added
        # is never reached. It also must NOT lowercase the name it hands to
        # htpasswd: htpasswd usernames are case-sensitive, and a stub that folded
        # case on both stores would hide the property the wrong-password and
        # unknown-user tests exist to pin.
        # The real _verify_account returns a *pair*: the key that verified, and a
        # reason when there is one. _check_session_auth unpacks two values, and a
        # stub returning a bare key would make every "unverified account" reason
        # unpinnable here.
        ns["_verify_account"] = lambda u, p: (
            (u, "") if ApiAuthTests._registered(u, p) else
            ((u, "") if ApiAuthTests._verify(u, p) else (None, "")))
        cls.check = staticmethod(_lift("src/mem_mcp/api/auth.py", "_check_session_auth", ns))
        # staticmethod, or `self.user` binds it and every call arrives with
        # an extra self -- the same trap as HeaderPrecedenceTests.extract.
        cls.user = staticmethod(source_lookup.lift("src/mem_mcp/api/deps.py", "_user", ns))
        ns2 = dict(ns)
        ns2["_check_session_auth"] = cls.check
        cls.auth_guard = staticmethod(
            _lift_undecorated("src/mem_mcp/api/middleware.py", "auth_guard", ns2))

    @classmethod
    def _registered(cls, username, password):
        """The `credentials` half of _verify_account. Empty here: these tests are
        about the htpasswd path, and a populated one would let a registered
        account short-circuit the verifier the tests are asserting was called."""
        cls.registered_checks.append((username, password))
        return False

    @classmethod
    def _verify(cls, username, password):
        cls.verifications.append((username, password))
        return (username, password) in cls.PASSWORDS

    def setUp(self):
        self.verifications.clear()

    @staticmethod
    def basic(user, password):
        raw = base64.b64encode(f"{user}:{password}".encode()).decode()
        return {"Authorization": f"Basic {raw}"}

    def run_guard(self, path="/api/memories", headers=None, session=None,
                  root_path=""):
        """Run auth_guard over one request. Returns (verdict, request, reached).

        `verdict` is whatever the middleware returned instead of calling on —
        a _Response stub for a 401 or a redirect, None when it passed through.
        """
        request = _Request(path, headers, session, root_path=root_path)
        reached = []

        async def call_next(_request):
            reached.append(_request)
            return "passed through"

        verdict = asyncio.run(self.auth_guard(request, call_next))
        return verdict, request, bool(reached)

    def test_the_gate_still_runs_behind_a_base_url_path_prefix(self):
        """`root_path` is `/mem-mcp` in the documented deployment, and it used
        to turn this gate off without saying so.

        `Request.url.path` is root_path + path, so `/api/memories` arrived as
        `/mem-mcp/api/memories` and matched neither `/gui` nor `/api`: no
        credential was checked and every route was reached through its handler's
        own `_require_user`, which is not the gate this middleware is. Asserted
        by outcome -- a credential-less request must be refused and must not
        reach the route -- because that is what the prefix comparison is for.
        """
        verdict, _, reached = self.run_guard(
            "/api/memories", root_path="/mem-mcp")
        self.assertFalse(reached, "the gate must answer, not call the route")
        self.assertEqual(verdict.status_code, 401)

        _, request, reached = self.run_guard(
            "/api/memories", session={"user": "alice"}, root_path="/mem-mcp")
        self.assertTrue(reached)
        self.assertEqual(request.state.user, "alice")

        _, _, reached = self.run_guard("/api/auth/login", root_path="/mem-mcp")
        self.assertTrue(reached, "the credential exchange stays open")

        verdict, _, reached = self.run_guard("/gui/", root_path="/mem-mcp")
        self.assertFalse(reached)
        self.assertEqual(verdict.status_code, 302,
                         "a browser path redirects rather than challenging")

    # -- the password is actually verified ---------------------------------

    def test_each_credential_is_accepted_and_names_its_owner(self):
        # One test covers the group: every case asserts the same fact — the
        # request reaches the route, and the owner the credential resolved to is
        # the one stamped on the request state. The labels are what keep the
        # cases distinct, because each is a different credential arriving at the
        # same gate, and a status-only assertion cannot tell them apart.
        def basic(user, password, scheme="Basic"):
            raw = base64.b64encode(f"{user}:{password}".encode()).decode()
            return {"Authorization": f"{scheme} {raw}"}

        cases = [
            ("a correct Basic password", basic("alice", "correct-horse"),
             {}, "alice", False),
            # Clients are not careful about scheme case, and a 401 that only
            # happens when a client writes `basic` is a bug report, not a policy.
            ("a lowercase Basic scheme", basic("bob", "hunter2", "basic"),
             {}, "bob", False),
            ("an access key", {"Authorization": "Bearer mvk_bob_key"},
             {}, "bob", False),
            ("a session cookie", None, {"user": "alice"}, "alice", True),
        ]
        for label, headers, session, owner, cookie_path in cases:
            with self.subTest(credential=label):
                # Per case, not per test: the cookie assertion below is about
                # what *this* request caused, so the record cannot carry over.
                self.verifications.clear()
                _, request, reached = self.run_guard(headers=headers, session=session)
                self.assertTrue(reached)
                self.assertEqual(request.state.user, owner)
                if cookie_path:
                    self.assertEqual(
                        self.verifications, [],
                        "the cookie path must not shell out to htpasswd")

    def test_every_refusal_is_answered_by_the_gate_and_never_reaches_the_route(self):
        # One test covers the group: every case asserts the same fact — the
        # middleware answers instead of calling on, with the status that case
        # owes the caller. The status is per-case rather than shared because a
        # browser path is redirected rather than challenged, and a table is what
        # keeps the difference from being averaged away.
        no_colon = base64.b64encode(b"alice").decode()
        cases = [
            # The whole point of the suite. Before, this reached every route as
            # alice, because the decoded username was taken and the password
            # discarded.
            ("a wrong Basic password", "/api/memories",
             self.basic("alice", "wrong"), {}, 401),
            ("an unknown user with any password", "/api/memories",
             self.basic("mallory", "x"), {}, 401),
            ("a Basic header with no colon to split on", "/api/memories",
             {"Authorization": f"Basic {no_colon}"}, {}, 401),
            # A 500 would be an unhandled decode error rather than a refusal,
            # which is a different failure with a different remedy.
            ("a malformed Basic header", "/api/memories",
             {"Authorization": "Basic not-base64!!"}, {}, 401),
            ("an unknown access key", "/api/memories",
             {"Authorization": "Bearer mvk_guessed"}, {}, 401),
            ("a bare bearer with no token", "/api/memories",
             {"Authorization": "Bearer"}, {}, 401),
            # It was on the unauthenticated allow-list. The handler filtered
            # events per user correctly, but the user it filtered by came from
            # the unverified header sources — so the filter selected an
            # attacker-chosen vault's feed. Filtering by a value the caller
            # chose is not access control.
            ("the event stream, with no credential at all", "/api/events",
             None, {}, 401),
            ("a GUI page, which a browser is redirected to the login for",
             "/gui", None, {}, 302),
        ]
        for label, path, headers, session, status in cases:
            with self.subTest(path=path, credential=label):
                verdict, _, reached = self.run_guard(
                    path=path, headers=headers, session=session)
                self.assertFalse(reached)
                self.assertEqual(verdict.status_code, status)

    def test_the_password_is_handed_to_the_verifier_whole(self):
        # partition, not split(":", 1): a password containing a colon used to
        # be truncated, so a correct password could not verify.
        self.check(_Request("/api/x", self.basic("alice", "a:b:c")))
        self.assertIn(("alice", "a:b:c"), self.verifications)

    # -- the allow-list ----------------------------------------------------

    def test_paths_outside_this_guard_reach_the_route(self):
        # One test covers the group: all three cases assert the same fact — this
        # middleware does not match the path, so the request is passed through
        # rather than answered here. /mcp is in the table because it documents
        # *why* McpAuthGuard exists: this guard only matches /gui* and /api*,
        # so /mcp falls straight through to the mount.
        for path in ("/api/auth/login", "/api/auth/logout", "/mcp"):
            with self.subTest(path=path):
                _, _, reached = self.run_guard(path=path, session={})
                self.assertTrue(reached, msg=f"{path} must be reachable to log in")

    def test_no_dead_ping_entry_is_left_on_the_allow_list(self):
        # `/api/ping` was allow-listed with no route behind it — an allow-list
        # slot waiting for someone to implement a public health endpoint.
        #
        # Scoped to auth_guard's own source, not to gui.py: the string also
        # appears twice more in the log-suppression lists (EndpointFilter and
        # log_gui_requests), which are harmless, so a whole-file assertion would
        # pin contributors to the number rather than the property.
        # An AST walk, not a substring search. A `#` comment is not in the tree
        # at all, so the explanatory comment sitting directly above this
        # allow-list -- which names both of these paths on purpose -- cannot
        # satisfy or break the assertion. A substring search over the function
        # source would match that comment and report green on the bug it was
        # written to catch.
        node = _module_node("src/mem_mcp/api/middleware.py", "auth_guard")
        literals = {
            child.value for child in ast.walk(node)
            if isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and child.value.startswith("/api/")
        }
        # `literals` holds plain strings, not nodes.
        self.assertNotIn("/api/events", literals,
                         "/api/events is on the unauthenticated allow-list again")
        self.assertNotIn("/api/ping", literals,
                         "the dead /api/ping allow-list entry is back")
        # Only /api/auth may be open, and it is a prefix test rather than a
        # list entry -- so assert that is what is actually there.
        self.assertIn("/api/auth", literals,
                      "the /api/auth prefix exemption is missing")

    def test_the_admin_users_and_consistency_endpoints_are_not_in_the_auth_allow_list(self):
        """`/api/admin` must fall through to the 401 branch of auth_guard.

        The allow-list is a *prefix* exemption: `path.startswith("/api/auth")`
        passes without a credential, and everything else under `/api/` gets the
        401. The admin surface sits under `/api/`, so a second entry naming
        `/api/admin` would open every one of these endpoints — including the one
        that deletes an account and every credential attached to it — to any
        caller who happened to reach the app at all. `_require_admin` is the gate
        that is supposed to stop them, and this is the guard that runs *before*
        it, so an entry here would answer first and never reach it.

        An AST walk over auth_guard's own body, for the reason given above: the
        comment directly above that allow-list names `/api/events` on purpose,
        and a substring search would read it as an allow-list entry.
        """
        node = _module_node("src/mem_mcp/api/middleware.py", "auth_guard")
        literals = {
            child.value for child in ast.walk(node)
            if isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and child.value.startswith("/api")
        }
        self.assertIn("/api/auth", literals,
                      "the /api/auth prefix exemption is missing")
        for offender in sorted(lit for lit in literals
                               if lit not in ("/api/auth", "/api", "/api/")):
            self.fail(f"{offender} is on the unauthenticated allow-list of "
                      "auth_guard — it must fall through to the 401 branch")

    # -- _user does not re-derive an identity from headers ------------------

    def test_headers_alone_cannot_name_the_user(self):
        # The proxy identity headers are the weakest link in
        # extract_user_from_headers. The MCP path needs that function to read
        # the guard's verified x-vault-user stamp, but a handler here must not
        # consult it: there is no guard on this path that verified anything.
        for headers in (
            {"Remote-User": "alice"},
            {"X-Remote-User": "alice"},
            {"X-User": "alice"},
            {"X-Forwarded-User": "alice"},
            self.basic("alice", "whatever"),
            {"x-vault-user": "alice"},
        ):
            request = _Request("/api/memories", headers)
            self.assertEqual(self.user(request), "anonymous", msg=f"{headers}")

    def test_the_session_and_the_guard_stamp_are_both_accepted(self):
        self.assertEqual(self.user(_Request("/x", session={"user": "alice"})), "alice")
        request = _Request("/x")
        request.state.user = "bob"
        self.assertEqual(self.user(request), "bob")


# ---------------------------------------------------------------------------
# CORS and the auto-registered documentation routes
# ---------------------------------------------------------------------------

class CorsAndDocsTests(unittest.TestCase):
    """Two endpoints that needed no credential because nothing matched them."""

    def _origins_for(self, base_url):
        ns = {"mem": types.SimpleNamespace(BASE_URL=base_url), "urlsplit": urlsplit}
        fn = _lift("src/mem_mcp/api/middleware.py", "_cors_origins", ns)
        return fn()

    def test_cors_origins_are_the_base_urls_scheme_and_host_and_nothing_else(self):
        # One test covers the group: every case asserts the same fact — the
        # derived origin is the scheme plus host of BASE_URL. BASE_URL carries
        # the nginx prefix, which an Access-Control-Allow-Origin must not, or
        # it matches nothing; and a BASE_URL with no host yields no origin at
        # all, rather than a fallback to "*": no BASE_URL means no CORS headers,
        # and same-origin browser use never needed any.
        for base, expected in (
            ("https://host/mem-mcp", ["https://host"]),
            ("https://host:8443/mem-mcp", ["https://host:8443"]),
            ("http://host:8086/mem-mcp", ["http://host:8086"]),
            ("", []),
            ("   ", []),
            (None, []),
            ("/mem-mcp", []),
            ("mem-mcp", []),
        ):
            with self.subTest(base=base):
                self.assertEqual(self._origins_for(base), expected)

    def test_the_web_app_cors_is_not_a_wildcard_with_credentials(self):
        # allow_origins=["*"] + allow_credentials=True + allow_headers=["*"]
        # and registered last, so it is the OUTERMOST middleware: it answered
        # before auth_guard or McpAuthGuard ran, and let any site read and
        # mutate a named user's vault from the victim's browser.
        tree = ast.parse(source_lookup.read("src/mem_mcp/api/middleware.py"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_middleware"
            and node.args
            and getattr(node.args[0], "id", None) == "CORSMiddleware"
        ]
        self.assertTrue(calls, "no web_app.add_middleware(CORSMiddleware, ...) found")
        for call in calls:
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            origins = kwargs.get("allow_origins")
            self.assertIsNotNone(origins, "allow_origins was dropped entirely")
            # Assert on the *shape*: a call to _cors_origins(), not a literal.
            self.assertIsInstance(origins, ast.Call, msg=(
                "allow_origins must be derived from BASE_URL, not a literal: "
                f"got {ast.dump(origins)}"))

    def test_the_interactive_docs_and_schema_are_switched_off(self):
        # FastAPI registers /docs, /redoc and /openapi.json inside __init__,
        # before every route here and before the / mount, so auth_guard — which
        # only matches /gui* and /api* — never saw them. They enumerate every
        # route, parameter and schema.
        tree = ast.parse(source_lookup.read("src/mem_mcp/api/gui.py"))
        ctors = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "FastAPI"
        ]
        self.assertTrue(ctors, "web_app = FastAPI(...) not found")
        for ctor in ctors:
            kwargs = {kw.arg: kw.value for kw in ctor.keywords}
            for name in ("docs_url", "redoc_url", "openapi_url"):
                self.assertIn(name, kwargs, msg=f"{name} is not pinned")
                self.assertIsInstance(
                    kwargs[name], ast.Constant, msg=f"{name} must be a literal")
                self.assertIsNone(kwargs[name].value, msg=f"{name} must be None")


# ---------------------------------------------------------------------------
# middleware order — the session must wrap the gates
# ---------------------------------------------------------------------------

class MiddlewareOrderTests(unittest.TestCase):
    """`install_middleware` must build CORS -> session -> log -> auth_guard.

    Starlette's `add_middleware()` inserts at position 0, so registration order
    is the reverse of execution order and the LAST registration is the OUTERMOST
    middleware. The session middleware must wrap both http gates: registered
    above `auth_guard` it runs *inside* it, and `auth_guard` then calls
    `request.session` with nothing in `scope["session"]` -- every `/gui` and
    `/api` request raises

        AssertionError: SessionMiddleware must be installed ...

    This shipped and was invisible for as long as `auth_guard`'s path test never
    matched (`_request_path`), because the broken gate never reached that line.
    The guard below is on the *source order*, which is the only place the
    property exists: the two functions are identical once FastAPI has built the
    stack, and the app 500s either way.

    It reads the one `install_middleware` sequence instead of decorator line
    numbers, and reverses it to get the stack a request actually meets.
    """

    @classmethod
    def setUpClass(cls):
        cls.source = source_lookup.read("src/mem_mcp/api/middleware.py")
        cls.tree = ast.parse(cls.source)

    def _install_sequence(self):
        """The layers `install_middleware` registers, in call order.

        A registration is `app.add_middleware(Cls, ...)` (the layer is `Cls`)
        or `app.middleware("http")(fn)` (the layer is `fn`).
        """
        installer = None
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == "install_middleware":
                installer = node
                break
        self.assertIsNotNone(installer, "middleware.py defines no install_middleware")
        found = []
        for node in ast.walk(installer):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "add_middleware":
                target = node.args[0] if node.args else None
                if isinstance(target, ast.Name):
                    found.append((node.lineno, target.id))
            elif (isinstance(func, ast.Call)
                    and isinstance(func.func, ast.Attribute)
                    and func.func.attr == "middleware"
                    and node.args and isinstance(node.args[0], ast.Name)):
                found.append((node.lineno, node.args[0].id))
        return [name for _, name in sorted(found)]

    def test_the_session_middleware_is_registered_after_every_http_gate(self):
        registered = self._install_sequence()
        # add_middleware() prepends, so a request meets them in reverse order.
        stack = list(reversed(registered))
        self.assertEqual(
            stack,
            ["CORSMiddleware", "VaultSessionMiddleware",
             "log_gui_requests", "auth_guard"],
            msg=(f"the middleware stack is {stack}, not CORS -> session -> "
                 f"log_gui_requests -> auth_guard: the session middleware "
                 f"must wrap both http gates or request.session raises"))


class MiddlewareOrderGuardTests(unittest.TestCase):
    """`assert_middleware_order` must refuse the old order and accept the new one.

    Lifted and *called*, because the function's whole value is which list it
    decides is wrong — and a source assertion would be satisfied by a check that
    compares the wrong indices, which is exactly the bug it exists to catch.
    """

    @classmethod
    def setUpClass(cls):
        cls.session_cls = type("VaultSessionMiddleware", (), {})
        cls.gate_cls = type("BaseHTTPMiddleware", (), {})
        cls.cors_cls = type("CORSMiddleware", (), {})
        namespace = {
            "VaultSessionMiddleware": cls.session_cls,
            "BaseHTTPMiddleware": cls.gate_cls,
        }
        # `staticmethod`, or the lifted function binds as a method and every
        # call gains an unexpected `self`.
        cls.check = staticmethod(_lift("src/mem_mcp/api/middleware.py", "assert_middleware_order", namespace))

    def _app(self, *classes):
        return types.SimpleNamespace(
            user_middleware=[types.SimpleNamespace(cls=cls) for cls in classes])

    def test_the_shipped_order_is_accepted(self):
        # Outermost first, as Starlette builds it: CORS is added last by
        # install_middleware, the session next, then the gates.
        self.check(self._app(self.cors_cls, self.session_cls,
                             self.gate_cls, self.gate_cls))

    def test_a_session_middleware_inside_the_gates_is_refused(self):
        app = self._app(self.cors_cls, self.gate_cls, self.gate_cls,
                        self.session_cls)
        with self.assertRaises(RuntimeError) as raised:
            self.check(app)
        self.assertIn("request.session", str(raised.exception))

    def test_an_app_with_no_gates_is_left_alone(self):
        self.check(self._app(self.session_cls))

    def test_an_app_without_a_session_middleware_is_left_alone(self):
        self.check(self._app(self.gate_cls))
