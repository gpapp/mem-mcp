"""
test_sessions.py – the persistent session store and the MCP pre-shared keys.

Every test here *calls* sessions.py. That is possible only because it imports
nothing but the standard library, which is the constraint that makes it worth
testing behaviourally: every security decision in the store — how a key is
hashed, who may revoke it, when a session dies, what is allowed to be written
to disk — is invisible to the shape of the code and only shows up when it is
run.

The suite points MEM_SESSION_DIR at a fresh temporary directory per test, so
nothing here touches a real vault, and the schema cache in sessions.py is keyed
by path precisely so that switching directories mid-run is not a stale-schema
bug waiting to happen.

Run:  python3 -m unittest -v test_sessions.py
"""

import asyncio
import ast
import builtins
import os
import shutil
import sqlite3
import tempfile
import unittest

import sessions

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Python311AnnotationTests(unittest.TestCase):
    """Annotations must not reference a name that is not bound yet.

    The container runs `python:3.11-slim` (mem-mcp/Dockerfile). This suite runs
    on whatever interpreter the developer has, and on 3.14 that is 3.14 — where
    PEP 649 makes annotations *lazy*, so a forward reference to a class defined
    further down the file imports perfectly. On 3.11 annotations are evaluated
    when the `def` runs, the class body raises `NameError`, and the app does not
    start at all.

    That failure is invisible from here by construction, so it cannot be caught
    by importing the module — the interpreter that would expose it is not the
    one running the tests. Stripping `from __future__ import annotations` does not
    help either: PEP 649 is the 3.14 *default*, not something the future import
    turns on. So this walks the AST and checks the property directly: every name
    used in an annotation is already bound at that point in module order.

    `from __future__ import annotations` makes this pass by making annotations
    strings. That is guaranteed by the language spec on every version ≥ 3.7, so
    it is not a 3.11 guess — but it is also why the check is worth keeping: it
    catches the day someone removes that line, which would look fine here.
    """

    # Scanned as text, never imported: gui.py and common.py cannot be imported
    # on a box without fastapi/httpx, which is precisely why the defect needs a
    # static check rather than a test that imports its subject.
    #
    # Derived from the directory rather than hand-listed, because the hand-list
    # was wrong: `matching_utils.py` annotated `-> Optional[str]` without
    # importing `Optional`, was never in this tuple, and took the container down
    # on startup with `NameError: name 'Optional' is not defined` — invisible
    # here because 3.14 defers annotations by default. A guard that enumerates
    # its subjects by hand only protects the modules somebody remembered.
    MODULES = tuple(sorted(
        f for f in os.listdir(HERE) if f.endswith(".py") and not f.startswith("test_")
    ))

    @staticmethod
    def _module_bindings(tree):
        """Names bound at module level, with the line each becomes available.

        Only whole-module bindings are recorded, which is what PEP 649-era
        ordering actually turns on: a name used inside a class body must be
        bound at module scope by the time that class body runs. Functions and
        classes are recorded by name because a `def` binds its name the moment
        its body finishes, which is close enough — a self-referential type is
        the one case this admits, and quoting it is correct anyway.
        """
        bindings = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                bindings.append((node.lineno, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings.append((node.lineno, node.name))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name):
                            bindings.append((sub.lineno, sub.id))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                bindings.append((node.lineno, node.target.id))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bindings.append((node.lineno, (alias.asname or alias.name).split(".")[0]))
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                for sub in ast.walk(node.target):
                    if isinstance(sub, ast.Name):
                        bindings.append((sub.lineno, sub.id))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        for sub in ast.walk(item.optional_vars):
                            if isinstance(sub, ast.Name):
                                bindings.append((sub.lineno, sub.id))
        return sorted(bindings)

    @staticmethod
    def _annotation_names(node):
        """Every bare Name appearing anywhere inside an annotation."""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                yield sub

    @staticmethod
    def _annotations(tree):
        """(lineno, annotation) for every annotation in the module, nested included."""
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                collected = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
                for extra in (args.vararg, args.kwarg):
                    if extra is not None and extra.annotation is not None:
                        yield extra.annotation
                for arg in collected:
                    if arg.annotation is not None:
                        yield arg.annotation
                if node.returns is not None:
                    yield node.returns
            elif isinstance(node, ast.AnnAssign):
                yield node.annotation

    def test_no_annotation_uses_a_name_bound_later_in_the_file(self):
        """Safe if annotations are deferred, or if there is nothing to defer.

        The two are alternatives, not requirements together: a forward
        reference is only fatal when the annotation is actually evaluated, which
        is what `from __future__ import annotations` prevents. Asserting on the
        forward reference alone would fail on the fixed file forever; asserting
        on the future import alone would miss a *second* module that introduces
        one without the guard. What must never happen is the combination.
        """
        problems = []
        for name in self.MODULES:
            path = os.path.join(HERE, name)
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            tree = ast.parse(source, name)
            if "from __future__ import annotations" in source:
                continue          # annotations are strings; nothing is evaluated
            bindings = self._module_bindings(tree)
            for annotation in self._annotations(tree):
                for name_node in self._annotation_names(annotation):
                    if name_node.id in dir(builtins):
                        continue
                    available = [b for b in bindings if b[0] <= name_node.lineno]
                    if not any(b[1] == name_node.id for b in available):
                        problems.append(
                            f"{name}:{name_node.lineno} annotates with '{name_node.id}', "
                            f"which is not bound until after this line, and the "
                            f"module does not defer annotations")
        self.assertFalse(
            problems,
            "forward reference in an eagerly-evaluated annotation; the 3.11 "
            "container evaluates annotations at def time and will refuse to "
            "start:\n  " + "\n  ".join(problems))

    def test_sessions_defers_annotations_so_the_container_can_import_it(self):
        """The half of the disjunction above that sessions.py relies on.

        It is a real forward reference — `VaultSessionMiddleware` is defined
        above `VaultSession` and annotates a parameter as `vault: VaultSession`
        — so the future import is what makes this file importable at all on the
        3.11 container. Pinning it directly means removing that one line is
        caught here by name, not merely implied by the check above.
        """
        source = open(os.path.join(HERE, "src/mem_mcp/core/sessions.py"), encoding="utf-8").read()
        self.assertIn("from __future__ import annotations", source,
                      "sessions.py must defer annotations: the container is 3.11 "
                      "and the class order below requires it")

    def test_the_forward_reference_this_file_relies_on_still_exists(self):
        """Guards the fix from the other side.

        If someone reorders the two classes so `VaultSession` comes first, the
        future import becomes unnecessary — and then a test that only asserted
        the import is present would keep passing while describing nothing. This
        pins the reason the import is there, so removing either the class order
        or the import is a deliberate, visible choice.
        """
        with open(os.path.join(HERE, "src/mem_mcp/core/sessions.py"), encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), "src/mem_mcp/core/sessions.py")
        order = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        self.assertLess(
            order.index("VaultSessionMiddleware"), order.index("VaultSession"),
            "the forward reference is gone -- if VaultSession now precedes the "
            "middleware, the future import can go too, and this test should be "
            "deleted rather than left explaining a hazard that no longer exists")




class StoreCase(unittest.TestCase):
    """A private database per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vault-sessions-")
        self._saved_dir = os.environ.get("MEM_SESSION_DIR")
        os.environ["MEM_SESSION_DIR"] = self.tmp

    def tearDown(self):
        if self._saved_dir is None:
            os.environ.pop("MEM_SESSION_DIR", None)
        else:
            os.environ["MEM_SESSION_DIR"] = self._saved_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def db_bytes(self) -> bytes:
        """Every byte this store has written, including the WAL."""
        blob = b""
        for name in os.listdir(self.tmp):
            if name.startswith("sessions.db"):
                with open(os.path.join(self.tmp, name), "rb") as handle:
                    blob += handle.read()
        return blob


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------

class SessionLifecycleTests(StoreCase):

    def test_a_new_session_round_trips_its_payload(self):
        record = sessions.create_session("alice", data={"user": "alice"})
        loaded = sessions.load_session(record["session_id"])
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["username"], "alice")
        self.assertEqual(loaded["data"]["user"], "alice")

    def test_an_unknown_or_empty_id_is_not_a_session(self):
        self.assertIsNone(sessions.load_session("never-issued"))
        self.assertIsNone(sessions.load_session(""))
        self.assertIsNone(sessions.load_session(None))

    def test_expiry_is_absolute_and_does_not_slide(self):
        created = sessions.create_session("alice", now=1000.0)
        # Use it repeatedly across what would be a sliding window's whole life.
        for moment in (2000.0, 3000.0, 4000.0):
            self.assertIsNotNone(sessions.load_session(created["session_id"], now=moment))
        past_deadline = 1000.0 + sessions.SESSION_MAX_AGE + 1
        self.assertIsNone(sessions.load_session(created["session_id"], now=past_deadline),
                         "A replayed cookie must not be able to keep its own session alive")

    def test_expiry_is_at_the_boundary_and_not_one_second_earlier(self):
        created = sessions.create_session("alice", now=1000.0, max_age=60)
        deadline = created["expires_at"]
        self.assertIsNotNone(sessions.load_session(created["session_id"], now=deadline - 1))
        self.assertIsNone(sessions.load_session(created["session_id"], now=deadline))

    def test_an_expired_row_is_deleted_rather_than_left_for_the_clock(self):
        created = sessions.create_session("alice", now=1000.0, max_age=60)
        sessions.load_session(created["session_id"], now=2000.0)
        rows = sqlite3.connect(sessions.db_path()).execute(
            "SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.assertEqual(rows, 0)

    def test_use_updates_last_seen_without_moving_the_deadline(self):
        created = sessions.create_session("alice", now=1000.0, max_age=600)
        used = sessions.load_session(created["session_id"], now=1100.0)
        self.assertEqual(used["last_seen_at"], 1100.0)
        self.assertEqual(used["expires_at"], created["expires_at"])
        untouched = sessions.load_session(created["session_id"], now=1200.0, touch=False)
        self.assertEqual(untouched["last_seen_at"], 1100.0)

    def test_logout_deletes_only_the_named_session(self):
        keep = sessions.create_session("alice")
        drop = sessions.create_session("alice")
        self.assertTrue(sessions.delete_session(drop["session_id"]))
        self.assertFalse(sessions.delete_session(drop["session_id"]))
        self.assertIsNotNone(sessions.load_session(keep["session_id"]))

    def test_logout_everywhere_ends_only_that_users_sessions(self):
        alice = [sessions.create_session("alice") for _ in range(2)]
        bob = sessions.create_session("bob")
        self.assertEqual(sessions.delete_sessions_for_user("alice"), 2)
        for record in alice:
            self.assertIsNone(sessions.load_session(record["session_id"]))
        self.assertIsNotNone(sessions.load_session(bob["session_id"]))

    def test_purge_removes_expired_sessions_and_keeps_live_ones(self):
        stale = sessions.create_session("alice", now=1000.0, max_age=10)
        live = sessions.create_session("alice", now=5000.0)
        removed = sessions.purge_expired_sessions(now=6000.0)
        self.assertEqual(removed, 1)
        self.assertIsNone(sessions.load_session(stale["session_id"], now=6000.0))
        self.assertIsNotNone(sessions.load_session(live["session_id"], now=6000.0))

    def test_a_malformed_payload_is_treated_as_no_session(self):
        created = sessions.create_session("alice")
        conn = sqlite3.connect(sessions.db_path())
        conn.execute("UPDATE sessions SET data = ? WHERE session_id = ?",
                     ("not json at all", created["session_id"]))
        conn.commit()
        conn.close()
        self.assertIsNone(sessions.load_session(created["session_id"]),
                          "A row that cannot be parsed must not look like a live session")

    def test_a_non_positive_max_age_is_refused_rather_than_silently_infinite(self):
        with self.assertRaises(ValueError):
            sessions.create_session("alice", max_age=0)
        with self.assertRaises(ValueError):
            sessions.create_session("alice", max_age=-1)

    def test_session_ids_are_not_derived_from_the_username(self):
        first = sessions.create_session("alice")["session_id"]
        second = sessions.create_session("alice")["session_id"]
        self.assertNotEqual(first, second)
        self.assertNotIn("alice", first)
        self.assertGreaterEqual(len(first), 32)


# ---------------------------------------------------------------------------
# What is allowed to be persisted
# ---------------------------------------------------------------------------

class SessionPayloadGuardTests(StoreCase):
    """The cookie used to carry the plaintext password. It must not come back."""

    def test_storing_a_password_raises_at_the_point_of_writing(self):
        session = sessions.VaultSession("some-id")
        for key in ("pass", "password", "passwd"):
            with self.assertRaises(ValueError, msg=f"{key!r} was accepted"):
                session[key] = "hunter2"
        self.assertEqual(len(session), 0)

    def test_the_guard_reaches_the_store_not_just_the_dict(self):
        # The dict guard alone would leave a direct create_session(data=...)
        # writing a password to disk, which is the same leak one layer down.
        with self.assertRaises(ValueError):
            sessions.create_session("alice", data={"user": "alice", "pass": "hunter2"})
        with self.assertRaises(ValueError):
            sessions.update_session_data("any-id", {"user": "alice", "password": "hunter2"})

    def test_a_legitimate_extra_key_is_still_allowed(self):
        # Otherwise the fix is "delete the password line" and the next person
        # concludes sessions cannot hold anything but a username.
        session = sessions.VaultSession("some-id")
        session["csrf"] = "opaque-token"
        session.update({"locale": "en"})
        self.assertEqual(session["csrf"], "opaque-token")
        self.assertEqual(session["locale"], "en")

    def test_the_repr_carries_no_payload(self):
        session = sessions.VaultSession("some-id")
        session["user"] = "alice"
        self.assertNotIn("alice", repr(session))


# ---------------------------------------------------------------------------
# Pre-shared keys
# ---------------------------------------------------------------------------

class PskTests(StoreCase):

    def test_a_key_resolves_to_the_user_it_was_minted_for(self):
        created = sessions.create_psk("alice", label="laptop")
        resolved = sessions.resolve_psk(created["key"])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["user_id"], "alice")

    def test_the_plaintext_key_is_not_recoverable_and_leaves_nothing_on_disk(self):
        created = sessions.create_psk("alice", label="laptop")
        key = created["key"]
        self.assertNotIn(key, self.db_bytes().decode("utf-8", "replace"),
                         "The full key must never be written to the database file")
        # The high-entropy remainder, which is everything that matters.
        tail = key[len(sessions.PSK_PREFIX) + 6:]
        self.assertGreaterEqual(len(tail), 30)
        self.assertNotIn(tail, self.db_bytes().decode("utf-8", "replace"))
        # Only the display prefix is stored, and it is short by design.
        self.assertEqual(created["prefix"], key[:len(sessions.PSK_PREFIX) + 6])
        self.assertIn(created["prefix"], self.db_bytes().decode("utf-8", "replace"))

    def test_the_display_prefix_is_too_short_to_be_a_second_credential(self):
        created = sessions.create_psk("alice")
        self.assertLessEqual(len(created["prefix"]), 12)
        self.assertIsNone(sessions.resolve_psk(created["prefix"]),
                          "A stored prefix must not itself authenticate")

    def test_a_key_carries_a_recognisable_scheme(self):
        created = sessions.create_psk("alice")
        self.assertTrue(created["key"].startswith(sessions.PSK_PREFIX))

    def test_an_unknown_or_malformed_key_resolves_to_nothing(self):
        sessions.create_psk("alice")
        self.assertIsNone(sessions.resolve_psk(sessions.PSK_PREFIX + "not-a-real-key"))
        self.assertIsNone(sessions.resolve_psk("hunter2"))
        self.assertIsNone(sessions.resolve_psk(""))
        self.assertIsNone(sessions.resolve_psk(None))

    def test_a_credential_meant_for_another_mechanism_is_refused_before_the_database(self):
        # A session id is a bearer credential too. Without the prefix check it
        # would be hashed and looked up, which is a cross-mechanism path from
        # "stolen cookie" to "full MCP access" waiting to be closed by accident.
        created = sessions.create_session("alice")
        self.assertIsNone(sessions.resolve_psk(created["session_id"]))
        # The claim in this test's name is "before the database", and a None
        # result is not evidence of that: the row is not in the table, so the
        # lookup would have answered None anyway. Counting connections is what
        # makes the absence observable.
        self._assert_no_lookup(["plain-password", created["session_id"],
                                "", "  ", "mvk", None, 12345])

    def _assert_no_lookup(self, values):
        """Every one of these is refused without reaching ``_connect``."""
        original = sessions._connect

        def counting():
            counting.calls += 1
            return original()

        counting.calls = 0
        sessions._connect = counting
        self.addCleanup(setattr, sessions, "_connect", original)
        for candidate in values:
            with self.subTest(value=repr(candidate)[:30]):
                self.assertIsNone(sessions.resolve_psk(candidate))
        self.assertEqual(counting.calls, 0,
                         "a credential without the prefix must never be "
                         "hashed and looked up")

    # One test covers the group: a revoked key not resolving is one property,
    # and the two cases are the two moments at which it has to hold.
    def test_a_revoked_key_never_resolves_again(self):
        created = sessions.create_psk("alice", label="old laptop")
        self.assertTrue(sessions.revoke_psk(created["id"], "alice"))
        with self.subTest(case="immediately after the revoke"):
            self.assertIsNone(sessions.resolve_psk(created["key"]))

        # Minted with an expiry, so the later read is one that expiry alone could
        # also produce -- which is what makes the second case worth having.
        expiring = sessions.create_psk("alice", expires_in_days=1)
        sessions.revoke_psk(expiring["id"], "alice")
        long_after = expiring["created_at"] + 10 * 24 * 3600
        with self.subTest(case="past its own expiry, so revocation has to be why"):
            self.assertIsNone(sessions.resolve_psk(expiring["key"], now=long_after))

    def test_revoking_twice_reports_that_nothing_happened(self):
        created = sessions.create_psk("alice")
        self.assertTrue(sessions.revoke_psk(created["id"], "alice"))
        self.assertFalse(sessions.revoke_psk(created["id"], "alice"))

    def test_replaying_a_dead_key_does_not_warm_its_row(self):
        created = sessions.create_psk("alice")
        sessions.revoke_psk(created["id"], "alice")
        sessions.resolve_psk(created["key"])
        listed = sessions.list_psks("alice")
        self.assertIsNone(listed[0]["last_used_at"])

    def test_use_records_a_timestamp(self):
        created = sessions.create_psk("alice")
        self.assertIsNone(sessions.list_psks("alice")[0]["last_used_at"])
        resolved = sessions.resolve_psk(created["key"], now=1234.0)
        self.assertEqual(resolved["last_used_at"], 1234.0)
        self.assertEqual(sessions.list_psks("alice")[0]["last_used_at"], 1234.0)

    def test_an_expired_key_stops_working(self):
        created = sessions.create_psk("alice", expires_in_days=7)
        just_before = created["expires_at"] - 1
        self.assertIsNotNone(sessions.resolve_psk(created["key"], now=just_before))
        self.assertIsNone(sessions.resolve_psk(created["key"], now=created["expires_at"]))

    def test_a_key_with_no_expiry_never_expires(self):
        created = sessions.create_psk("alice")
        self.assertIsNone(created["expires_at"])
        self.assertIsNotNone(sessions.resolve_psk(created["key"], now=created["created_at"] + 10**9))

    def test_an_out_of_range_expiry_is_refused(self):
        for days in (0, -5, 366):
            with self.assertRaises(ValueError, msg=f"{days} days was accepted"):
                sessions.create_psk("alice", expires_in_days=days)


class AsrTokenTests(StoreCase):
    """The per-user asr-mcp token the Live notes proxy replays.

    This credential is stored in plaintext on purpose — the proxy has to put it
    in an `X-API-Key` header — so the properties worth pinning are that it never
    comes back out of `set_asr_token`, that a hint cannot authenticate, and that
    one user's token is invisible to another.
    """

    def test_the_token_round_trips_for_the_proxy(self):
        sessions.set_asr_token("alice", "asr-secret-1234")
        self.assertEqual(sessions.get_asr_token("alice"), "asr-secret-1234")

    def test_set_returns_a_hint_and_never_the_value(self):
        result = sessions.set_asr_token("alice", "asr-secret-1234")
        self.assertEqual(result["hint"], "1234")
        self.assertNotIn("token", result)
        self.assertNotIn("asr-secret", repr(result))
        self.assertEqual(sessions.asr_token_hint("alice"), "1234")

    def test_the_hint_is_too_short_to_be_a_second_credential(self):
        sessions.set_asr_token("alice", "asr-secret-1234")
        hint = sessions.asr_token_hint("alice")
        self.assertEqual(len(hint), 4)
        self.assertIsNone(sessions.resolve_psk(hint),
                          "The hint must not be accepted as an access key")
        self.assertNotEqual(sessions.get_asr_token("alice"), hint)

    def test_a_token_is_scoped_to_its_user(self):
        sessions.set_asr_token("alice", "alice-token")
        sessions.set_asr_token("bob", "bob-token")
        self.assertEqual(sessions.get_asr_token("alice"), "alice-token")
        self.assertEqual(sessions.get_asr_token("bob"), "bob-token")
        self.assertIsNone(sessions.get_asr_token("carol"))
        self.assertTrue(sessions.clear_asr_token("alice"))
        self.assertIsNone(sessions.get_asr_token("alice"))
        self.assertEqual(sessions.get_asr_token("bob"), "bob-token",
                         "Clearing one user's token must not touch another's")

    def test_an_empty_or_missing_token_is_refused_not_stored(self):
        for value in ("", "   ", None):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError):
                    sessions.set_asr_token("alice", value)
        self.assertIsNone(sessions.get_asr_token("alice"))
        with self.assertRaises(ValueError):
            sessions.set_asr_token("", "asr-token")

    def test_an_over_long_token_is_refused_rather_than_truncated(self):
        with self.assertRaises(ValueError):
            sessions.set_asr_token("alice", "x" * (sessions.MAX_ASR_TOKEN_CHARS + 1))

    def test_clearing_twice_reports_no_row_but_is_not_an_error(self):
        sessions.set_asr_token("alice", "asr-token")
        self.assertTrue(sessions.clear_asr_token("alice"))
        self.assertFalse(sessions.clear_asr_token("alice"))
        self.assertFalse(sessions.clear_asr_token("nobody"))

    def test_the_token_survives_a_fresh_process(self):
        """The row lives under MEM_SESSION_DIR, which is the bind mount.

        `_initialised_path` is the only in-process cache, so dropping it is what
        a rebuilt container looks like to this module: a new interpreter runs
        init_db and reads the same file.
        """
        sessions.set_asr_token("alice", "asr-token-persisted")
        sessions._initialised_path = None
        self.addCleanup(setattr, sessions, "_initialised_path", None)
        self.assertEqual(sessions.get_asr_token("alice"), "asr-token-persisted")


class PskOwnershipTests(StoreCase):
    """One user's key must never be visible to, or revocable by, another."""

    def setUp(self):
        super().setUp()
        self.alices = sessions.create_psk("alice", label="work")
        self.bobs = sessions.create_psk("bob", label="personal")

    def test_a_list_shows_only_your_own_keys(self):
        listed = sessions.list_psks("alice")
        self.assertEqual([row["id"] for row in listed], [self.alices["id"]])
        self.assertTrue(all(row["user_id"] == "alice" for row in listed))

    def test_another_user_cannot_revoke_your_key(self):
        self.assertFalse(sessions.revoke_psk(self.alices["id"], "bob"))
        self.assertIsNotNone(sessions.resolve_psk(self.alices["key"]),
                             "A refused revoke must leave the key working")
        self.assertEqual(sessions.list_psks("alice")[0]["status"], "active")

    def test_revoking_another_users_key_reveals_nothing_about_its_existence(self):
        # Same answer for "no such id" and "not yours", so the endpoint cannot
        # be used to enumerate which key ids are real.
        self.assertFalse(sessions.revoke_psk("does-not-exist", "bob"))
        self.assertFalse(sessions.revoke_psk(self.alices["id"], "bob"))

    def test_a_key_resolves_to_its_own_minted_user_not_to_the_caller(self):
        self.assertEqual(sessions.resolve_psk(self.bobs["key"])["user_id"], "bob")


class PskTransferTests(StoreCase):
    """Handing a vault to a different username has to hand the keys with it.

    A key is already scoped to a vault by its `user_id`, so a client presenting
    an existing key against the moved vault starts seeing the new owner's data
    the moment the graph moves. That is the point; the transfer is what stops it
    being a surprise.
    """

    def setUp(self):
        super().setUp()
        self.moving = sessions.create_psk("alice", label="work")
        self.staying = sessions.create_psk("bob", label="personal")
        self.second = sessions.create_psk("alice", label="spare")

    def _alice_ids(self):
        return {row["id"] for row in sessions.list_psks("alice")}

    def test_a_moved_key_still_resolves(self):
        # The digest is untouched, so the plaintext an MCP client already holds
        # keeps working — which is the whole reason this is a row update and not
        # a re-mint.
        sessions.transfer_psks("alice", "carol")
        resolved = sessions.resolve_psk(self.moving["key"])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["user_id"], "carol")

    # One test covers the group: the transfer's write is scoped to alice's rows,
    # and the three cases are the three listings that show it.
    def test_the_transfer_moves_alice_rows_and_nothing_else(self):
        before = self._alice_ids()
        sessions.transfer_psks("alice", "carol")

        with self.subTest(case="the old vault's list is emptied"):
            self.assertEqual(sessions.list_psks("alice"), [])
        with self.subTest(case="the new vault holds exactly alice's rows"):
            self.assertEqual({row["id"] for row in sessions.list_psks("carol")}, before)
        with self.subTest(case="another user's list is untouched"):
            self.assertEqual([row["id"] for row in sessions.list_psks("bob")],
                             [self.staying["id"]])

    def test_the_returned_count_is_the_number_moved(self):
        self.assertEqual(len(self._alice_ids()), 2)
        self.assertEqual(sessions.transfer_psks("alice", "carol"), 2)
        self.assertEqual(sessions.transfer_psks("nobody", "carol"), 0)

    def test_a_revoked_key_moves_in_its_revoked_state(self):
        revoked = sessions.list_psks("alice")[0]
        sessions.revoke_psk(revoked["id"], "alice")
        sessions.transfer_psks("alice", "carol")
        moved = {row["id"]: row["status"] for row in sessions.list_psks("carol")}
        self.assertEqual(moved[revoked["id"]], "revoked")

    # One test covers the group: a transfer whose arguments name no move is refused
    # and writes nothing, and the cases are the degenerate arguments.
    def test_a_degenerate_transfer_is_refused_and_moves_nothing(self):
        # "Moved 0 keys" and "there were no keys" are the same number, and a
        # migration that prints one of them has told the operator nothing.
        cases = {
            "source and destination are the same user": ("alice", "alice"),
            "source name is empty": ("", "carol"),
            "destination name is empty": ("alice", ""),
            "source name is only whitespace": ("  ", "carol"),
        }
        for label, (old, new) in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    sessions.transfer_psks(old, new)
                self.assertEqual(len(sessions.list_psks("alice")), 2)

    def test_a_transfer_never_writes_the_plaintext(self):
        sessions.transfer_psks("alice", "carol")
        blob = self.db_bytes().lower()
        self.assertNotIn(self.moving["key"].lower().encode(), blob)


class PskListingTests(StoreCase):

    def test_status_reflects_revocation_and_expiry(self):
        active = sessions.create_psk("alice", label="a")
        revoked = sessions.create_psk("alice", label="b")
        expiring = sessions.create_psk("alice", label="c", expires_in_days=1)
        sessions.revoke_psk(revoked["id"], "alice")
        by_id = {row["id"]: row for row in sessions.list_psks("alice")}
        self.assertEqual(by_id[active["id"]]["status"], "active")
        self.assertEqual(by_id[revoked["id"]]["status"], "revoked")
        self.assertEqual(by_id[expiring["id"]]["status"], "active")
        future = expiring["expires_at"] + 1
        by_id = {row["id"]: row for row in sessions.list_psks("alice", now=future)}
        self.assertEqual(by_id[expiring["id"]]["status"], "expired")

    def test_a_revoked_key_stays_visible_in_the_list(self):
        # A key that vanishes from the list is indistinguishable from one that
        # was never revoked, and the owner has to be able to see it is gone.
        created = sessions.create_psk("alice")
        sessions.revoke_psk(created["id"], "alice")
        self.assertEqual(len(sessions.list_psks("alice")), 1)

    def test_a_label_is_collapsed_and_bounded(self):
        created = sessions.create_psk("alice", label="  laptop\n\tand   phone  ")
        self.assertEqual(created["label"], "laptop and phone")
        long_label = sessions.create_psk("alice", label="x" * 500)
        self.assertEqual(len(long_label["label"]), sessions.MAX_LABEL_CHARS)
        self.assertEqual(sessions.create_psk("alice", label=None)["label"], "")

    def test_two_keys_never_collide(self):
        keys = {sessions.create_psk("alice")["key"] for _ in range(50)}
        self.assertEqual(len(keys), 50)

    def test_a_user_with_no_keys_gets_an_empty_list(self):
        self.assertEqual(sessions.list_psks("nobody"), [])
        self.assertEqual(sessions.list_psks(""), [])


# ---------------------------------------------------------------------------
# The middleware
# ---------------------------------------------------------------------------

class AsgiCase(StoreCase):
    """Drives the middleware with real ASGI messages, so these are not shape checks.

    Nothing here needs starlette: the middleware reads and writes `scope`
    directly, which is the whole reason it is written as raw ASGI rather than
    BaseHTTPMiddleware (see its docstring) — and also why it can be tested on a
    box that has no web framework installed at all.
    """

    def setUp(self):
        super().setUp()
        self.app = None
        self.middleware = sessions.VaultSessionMiddleware(self._wrap, max_age=600)

    async def _wrap(self, scope, receive, send):
        if self.app is not None:
            await self.app(scope, receive, send)

    async def _drive(self, handler, headers=(), cookie=None):
        self.app = handler
        if cookie:
            headers = list(headers) + [(b"cookie", cookie.encode())]
        scope = {"type": "http", "method": "GET", "path": "/api/x",
                 "headers": list(headers), "query_string": b""}
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await self.middleware(scope, receive, send)
        return messages

    @staticmethod
    def set_cookie(messages):
        for message in messages:
            if message["type"] != "http.response.start":
                continue
            for key, value in message.get("headers", []):
                if key == b"set-cookie":
                    return value.decode("latin-1")
        # "" rather than None. Returning None makes every `assertIn(x, cookie)`
        # raise TypeError on the *harness*, so a real regression — the middleware
        # emitting no cookie at all — reports as "argument of type 'NoneType' is
        # not a container" instead of naming the property that broke.
        return ""

    @staticmethod
    def session_id_of(set_cookie):
        if not set_cookie:
            return None
        return set_cookie.split(";")[0].split("=", 1)[1]

    @staticmethod
    def login(body):
        """A handler that logs in, the way gui.py's api_login does."""
        async def handler(scope, receive, send):
            scope["session"].clear()
            scope["session"]["user"] = body
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        return handler

    def login_then(self, username="alice"):
        set_cookie = self.set_cookie(asyncio.run(self._drive(self.login(username))))
        return set_cookie, self.session_id_of(set_cookie)


class SessionMiddlewareTests(AsgiCase):

    # One test covers the group: both cases assert the same property -- no
    # Set-Cookie is emitted unless the request persisted something -- over the
    # two inputs that can leave nothing to persist.
    def test_no_cookie_is_issued_when_there_is_nothing_to_persist(self):
        async def inert(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})

        set_cookie, session_id = self.login_then("alice")
        cases = {
            "anonymous request, no inbound cookie": {},
            "live inbound cookie the handler leaves untouched": {
                "cookie": f"{sessions.SESSION_COOKIE}=" + session_id},
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                messages = asyncio.run(self._drive(inert, **kwargs))
                # assertFalse on the *absence* of a cookie, not assertIsNone on
                # the helper's sentinel: the property is "no Set-Cookie header
                # was sent", and pinning the sentinel would make the helper's
                # return value the thing under test.
                self.assertFalse(self.set_cookie(messages),
                                 "A request that persists nothing must not be "
                                  "issued a session")

    def test_logging_in_issues_a_cookie_and_stores_the_user(self):
        set_cookie, session_id = self.login_then("alice")
        self.assertIsNotNone(set_cookie)
        self.assertEqual(sessions.load_session(session_id)["username"], "alice")

    def test_the_cookie_carries_only_the_id(self):
        set_cookie, session_id = self.login_then("alice")
        self.assertEqual(self.session_id_of(set_cookie), session_id)
        self.assertNotIn("alice", set_cookie)

    def test_the_cookie_is_httponly_and_samesite(self):
        set_cookie, _ = self.login_then()
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/", set_cookie)
        self.assertNotIn("Secure", set_cookie)  # opt-in via MEM_SESSION_SECURE

    # One test covers the group: `secure` is one property reached from two input
    # sources, and every case asserts the same thing about it.
    def test_secure_is_opt_in_by_argument_or_by_env_var(self):
        os.environ["MEM_SESSION_SECURE"] = "1"
        try:
            from_env = sessions.VaultSessionMiddleware(self._wrap)
        finally:
            del os.environ["MEM_SESSION_SECURE"]
        explicit = sessions.VaultSessionMiddleware(self._wrap, secure=True)
        default = sessions.VaultSessionMiddleware(self._wrap)

        with self.subTest(case="MEM_SESSION_SECURE=1, argument left at its default"):
            self.assertTrue(from_env.secure)
        with self.subTest(case="secure=True passed to the constructor"):
            self.assertTrue(explicit.secure)
            self.assertIn("Secure", explicit._cookie("abc"))
        with self.subTest(case="neither source set, so the flag stays off"):
            self.assertFalse(default.secure)

    def test_the_session_is_restored_on_the_next_request(self):
        set_cookie, _ = self.login_then("alice")
        seen = {}

        async def handler(scope, receive, send):
            seen["user"] = scope["session"].get("user")
            await send({"type": "http.response.start", "status": 200, "headers": []})

        asyncio.run(self._drive(handler, cookie=f"{sessions.SESSION_COOKIE}="
                                     + self.session_id_of(set_cookie)))
        self.assertEqual(seen["user"], "alice")

    # One test covers the group: both cases assert the same property -- clearing
    # the session makes the cookie an expiring one and leaves no row -- over the
    # two inputs a clear can arrive on, a request with no session and a logout.
    def test_clearing_the_session_expires_the_cookie_and_leaves_no_row(self):
        async def clearing(scope, receive, send):
            scope["session"].clear()
            await send({"type": "http.response.start", "status": 200, "headers": []})

        with self.subTest(case="clear on a request that held no session"):
            messages = asyncio.run(self._drive(clearing))
            self.assertIn("Max-Age=0", self.set_cookie(messages))

        set_cookie, session_id = self.login_then("alice")
        with self.subTest(case="logout of a live session also drops its row"):
            messages = asyncio.run(self._drive(
                clearing, cookie=f"{sessions.SESSION_COOKIE}=" + session_id))
            self.assertIn("Max-Age=0", self.set_cookie(messages))
            self.assertIsNone(sessions.load_session(session_id))

    def test_logging_in_over_an_existing_session_issues_a_different_id(self):
        # Session fixation: an id planted before login must not still be the
        # logged-in id afterwards.
        planted = sessions.create_session("victim")
        messages = asyncio.run(self._drive(
            self.login("alice"),
            cookie=f"{sessions.SESSION_COOKIE}={planted['session_id']}"))
        new_id = self.session_id_of(self.set_cookie(messages))
        self.assertNotEqual(new_id, planted["session_id"])
        self.assertIsNone(sessions.load_session(planted["session_id"]))
        self.assertEqual(sessions.load_session(new_id)["username"], "alice")

    def test_a_forged_cookie_is_simply_no_session(self):
        seen = {}

        async def handler(scope, receive, send):
            seen["user"] = scope["session"].get("user")
            await send({"type": "http.response.start", "status": 200, "headers": []})

        asyncio.run(self._drive(
            handler, cookie=f"{sessions.SESSION_COOKIE}={'x' * 64}"))
        self.assertIsNone(seen["user"])

    def test_deleting_every_key_counts_as_logging_out(self):
        set_cookie, session_id = self.login_then("alice")

        async def handler(scope, receive, send):
            del scope["session"]["user"]
            await send({"type": "http.response.start", "status": 200, "headers": []})

        asyncio.run(self._drive(
            handler, cookie=f"{sessions.SESSION_COOKIE}=" + session_id))
        self.assertIsNone(sessions.load_session(session_id),
                          "An empty session row must not outlive the request")

    def test_a_failed_session_write_is_logged_not_swallowed(self):
        # A session that could not be persisted used to be a stdout print and
        # nothing else: the request continued as if logged in, while the row
        # (and therefore the next request) did not exist. At production the
        # print is not even in memory-vault.log.
        original = sessions.create_session

        def boom(*args, **kwargs):
            raise OSError("disk full")

        sessions.create_session = boom
        try:
            with self.assertLogs("memory-vault.sessions", level="WARNING") as caught:
                asyncio.run(self._drive(self.login("alice")))
        finally:
            sessions.create_session = original
        self.assertIn("disk full", "\n".join(caught.output))

    # "Empty" is the shape that must not become a row: clearing the session
    # and writing nothing back is a logout (asserted in
    # test_clearing_the_session_expires_the_cookie_and_leaves_no_row). The test
    # is that the session has no *data*, not that it has no user -- see the next
    # three tests for why that distinction is the whole bug.
    def test_a_session_holding_only_a_pre_auth_key_is_persisted(self):
        # The OAuth flow stores `state` here between the consent redirect and the
        # callback. Refusing to persist a session without a `user` made every
        # sign-in fail: start handed the browser an expired cookie, so the
        # callback arrived with no state and reported that the sign-in "did not
        # come back from the browser that started it".
        async def handler(scope, receive, send):
            scope["session"]["oauth_state"] = "opaque-state"
            await send({"type": "http.response.start", "status": 200, "headers": []})

        messages = asyncio.run(self._drive(handler))
        set_cookie = self.set_cookie(messages)
        self.assertNotIn("Max-Age=0", set_cookie or "")
        record = sessions.load_session(self.session_id_of(set_cookie))
        self.assertIsNotNone(record, "the pre-auth session must exist as a row")
        self.assertEqual(record["data"].get("oauth_state"), "opaque-state")

    def test_a_pre_auth_session_authenticates_nobody(self):
        # The row is persisted without a `user`, and that absence is load-bearing:
        # `_check_session_auth` trusts `session["user"]` without asking where it
        # came from, so writing a placeholder name here would be a way in.
        async def handler(scope, receive, send):
            scope["session"]["oauth_state"] = "opaque-state"
            await send({"type": "http.response.start", "status": 200, "headers": []})

        messages = asyncio.run(self._drive(handler))
        record = sessions.load_session(self.session_id_of(self.set_cookie(messages)))
        self.assertNotIn("user", record["data"],
                         "a pre-auth session must carry no identity to read")
        self.assertEqual(record["username"], "")

    def test_a_pre_auth_key_survives_to_the_next_request(self):
        # The property the OAuth flow actually depends on, and the one nothing
        # tested: the routes were driven with a plain dict, so the code that
        # carries `state` between the two requests never ran in a test at all.
        async def start(scope, receive, send):
            scope["session"]["oauth_state"] = "opaque-state"
            await send({"type": "http.response.start", "status": 302, "headers": []})

        seen = {}

        async def callback(scope, receive, send):
            seen["state"] = scope["session"].get("oauth_state")
            await send({"type": "http.response.start", "status": 200, "headers": []})

        first = self.set_cookie(asyncio.run(self._drive(start)))
        self.assertIn("Max-Age=600", first)
        asyncio.run(self._drive(callback, cookie=first.split(";")[0]))
        self.assertEqual(seen["state"], "opaque-state",
                         "the callback must see the state the start wrote")

    def test_a_signed_in_session_still_names_its_user(self):
        # The other half of the relaxation: a real login is unchanged, and the
        # username column is what the session list on the Setup page reads.
        messages = asyncio.run(self._drive(self.login("alice")))
        record = sessions.load_session(self.session_id_of(self.set_cookie(messages)))
        self.assertEqual(record["username"], "alice")
        self.assertEqual(record["data"]["user"], "alice")
        self.assertEqual([r["username"] for r in sessions.active_sessions_for_user("alice")],
                         ["alice"])

    def test_a_pre_auth_session_is_never_listed_as_anybody_sessions(self):
        # Both helpers refuse an empty name, so a pending row cannot surface in
        # the Setup page's live-session list and cannot be revoked by name.
        async def handler(scope, receive, send):
            scope["session"]["oauth_state"] = "opaque-state"
            await send({"type": "http.response.start", "status": 200, "headers": []})

        messages = asyncio.run(self._drive(handler))
        self.session_id_of(self.set_cookie(messages))
        self.assertEqual(sessions.active_sessions_for_user(""), [])
        self.assertEqual(sessions.active_sessions_for_user("alice"), [])
        self.assertEqual(sessions.delete_sessions_for_user(""), 0)

    def test_a_pre_auth_session_expires_in_minutes_and_a_login_in_days(self):
        # Both go through `_write_session`, so "a short session" has to be a
        # decision about the *row*, not a consequence of one. Driven through a
        # middleware configured with a long max_age, otherwise the two lifetimes
        # are equal in the harness and the assertion below would be vacuous.
        middleware = sessions.VaultSessionMiddleware(self._wrap, max_age=30 * 86400)
        self.middleware, original = middleware, self.middleware

        async def pending(scope, receive, send):
            scope["session"]["oauth_state"] = "opaque-state"
            await send({"type": "http.response.start", "status": 302, "headers": []})

        record = sessions.load_session(
            self.session_id_of(self.set_cookie(asyncio.run(self._drive(pending)))))
        self.assertEqual(record["expires_at"] - record["created_at"],
                         sessions.PRE_AUTH_MAX_AGE)

        login = sessions.load_session(
            self.session_id_of(self.set_cookie(asyncio.run(self._drive(self.login("alice"))))))
        self.assertEqual(login["expires_at"] - login["created_at"], 30 * 86400)
        self.middleware = original

    def test_a_nameless_row_cannot_be_minted_with_a_user_in_the_payload(self):
        # `create_session` only tolerates an empty username when the payload
        # carries no `user`, so the relaxation cannot be used to write a row that
        # claims an identity while naming nobody.
        with self.assertRaises(ValueError):
            sessions.create_session("", data={"user": "alice"})
        with self.assertRaises(ValueError):
            sessions.create_session("", data={})
        with self.assertRaises(ValueError):
            sessions.create_session("", data=None)

    def test_writing_a_password_through_the_middleware_is_refused(self):
        async def handler(scope, receive, send):
            scope["session"]["user"] = "alice"
            scope["session"]["pass"] = "hunter2"
            await send({"type": "http.response.start", "status": 200, "headers": []})

        with self.assertRaises(ValueError):
            asyncio.run(self._drive(handler))

    def test_a_failed_write_does_not_take_the_request_down(self):
        # A disk that is full or read-only must not turn every authenticated
        # request into a 500; the response still goes out, just without a
        # session to carry.
        async def handler(scope, receive, send):
            scope["session"]["user"] = "alice"
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        original = sessions.create_session
        sessions.create_session = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
        try:
            messages = asyncio.run(self._drive(handler))
        finally:
            sessions.create_session = original
        statuses = [m.get("status") for m in messages if m["type"] == "http.response.start"]
        self.assertEqual(statuses, [200])

    def test_the_body_is_passed_through_untouched(self):
        # SSE lives behind this middleware. Anything that buffered or replaced
        # the body would take /api/events and /api/status/stream with it.
        async def handler(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for chunk in (b"data: 1\n\n", b"data: 2\n\n"):
                await send({"type": "http.response.body", "body": chunk, "more_body": True})

        messages = asyncio.run(self._drive(handler))
        bodies = b"".join(m.get("body", b"") for m in messages
                          if m["type"] == "http.response.body")
        self.assertEqual(bodies, b"data: 1\n\ndata: 2\n\n")


class IdentityHeaderTests(AsgiCase):
    """X-Vault-User is how mcp_auth_guard says who you are. It must not be askable for."""

    def test_an_inbound_identity_header_is_stripped_from_every_request(self):
        seen = {}

        async def handler(scope, receive, send):
            seen["headers"] = scope["headers"]
            await send({"type": "http.response.start", "status": 200, "headers": []})

        asyncio.run(self._drive(handler, headers=[
            (b"x-vault-user", b"victim"),
            (b"authorization", b"Bearer mvk_something"),
        ]))
        keys = [key for key, _ in seen["headers"]]
        self.assertNotIn(sessions.VAULT_USER_HEADER, keys)
        self.assertIn(b"authorization", keys, "Only the identity header may be removed")

    def test_stripping_is_case_insensitive(self):
        # HTTP header names are case-insensitive, so a comparison against the
        # lowercase constant is not a filter.
        #
        # This assertion used to read
        #     assertNotIn(VAULT_USER_HEADER, [k for k, _ in seen["headers"]])
        # which is `b"x-vault-user" not in [b"X-Vault-User"]` -- the capitalised
        # header is still present, but the lowercase constant is not the thing
        # being looked for, so it passed against the case-sensitive filter it
        # was written to catch. It now lowercases the surviving keys, which is
        # what "was it stripped" actually means.
        seen = {}

        async def handler(scope, receive, send):
            seen["headers"] = scope["headers"]
            await send({"type": "http.response.start", "status": 200, "headers": []})

        asyncio.run(self._drive(handler, headers=[(b"X-Vault-User", b"victim")]))
        surviving = [key.lower() for key, _ in seen["headers"]]
        self.assertTrue(
            sessions.VAULT_USER_HEADER not in surviving,
            msg=f"X-Vault-User survived the strip: {seen['headers']}")
        # Belt and braces: the capitalised spelling must be gone too, so this
        # cannot pass by a filter that merely lowercases its own output.
        self.assertTrue(
            all(key != b"X-Vault-User" for key, _ in seen["headers"]),
            msg=f"X-Vault-User survived the strip: {seen['headers']}")


class GoogleIdentityStoreTests(StoreCase):
    """The google_identities table: what a signed-in Google account may open.

    google_auth.py has already established that the person completed Google's
    consent screen; these tests cover the other half, which is which vault that
    subject belongs to. The design rule underneath all of it: one Google subject
    maps to exactly one vault, and the primary key is (provider, subject) rather
    than (provider, subject, user_id) precisely so a second link is impossible to
    create even by accident.

    There is no oauth_clients row here any more. The client id and secret moved
    to the environment when the flow became a real redirect -- a secret that can
    mint authorization codes should not live in a table the app writes and an
    operator's database dump carries.
    """

    PROVIDER = sessions.GOOGLE_PROVIDER
    SUBJECT = "110248495921238986420"

    # -- identity links ----------------------------------------------------

    def test_a_link_round_trips(self):
        row = sessions.link_google_identity(self.SUBJECT, "alice",
                                            email="someone@example.com",
                                            name="Someone Example")
        self.assertEqual(row["user_id"], "alice")
        self.assertEqual(row["email"], "someone@example.com")

        link = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER)
        self.assertEqual(link["user_id"], "alice")

    def test_the_returned_row_is_the_stored_row(self):
        # Re-selecting after the upsert is deliberate: a dict built by hand would
        # report a created_at and last_used_at that were never written.
        row = sessions.link_google_identity(self.SUBJECT, "alice")
        stored = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER,
                                                 touch=False)
        self.assertEqual(row["created_at"], stored["created_at"])

    def test_a_subject_cannot_be_moved_to_another_vault(self):
        # The whole point of the (provider, subject) primary key. Without this
        # refusal, the second person to link a subject silently takes over the
        # first person's vault -- and the person who notices is whichever of them
        # looks at their account list last.
        sessions.link_google_identity(self.SUBJECT, "alice")
        with self.assertRaises(ValueError) as caught:
            sessions.link_google_identity(self.SUBJECT, "bob")
        self.assertIn("already linked", str(caught.exception))
        self.assertEqual(
            sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER)["user_id"],
            "alice")

    def test_relinking_to_the_same_vault_updates_the_display_fields(self):
        # Re-pasting a token is normal, and it must not be treated as an attack
        # or as a conflict.
        sessions.link_google_identity(self.SUBJECT, "alice", email="old@example.com")
        row = sessions.link_google_identity(self.SUBJECT, "alice",
                                            email="new@example.com",
                                            name="New Name")
        self.assertEqual(row["email"], "new@example.com")
        self.assertEqual(len(sessions.list_google_identities("alice")), 1)

    def test_two_subjects_may_point_at_one_vault(self):
        # A person with two Google accounts, or one account and a work one.
        sessions.link_google_identity("sub-a", "alice")
        sessions.link_google_identity("sub-b", "alice")
        self.assertEqual(len(sessions.list_google_identities("alice")), 2)

    def test_the_list_is_scoped_to_the_vault(self):
        # Every list query in the app is per-user, so a leak here is every
        # subject in the deployment in one response.
        sessions.link_google_identity("sub-a", "alice")
        sessions.link_google_identity("sub-b", "bob")
        rows = sessions.list_google_identities("alice")
        self.assertEqual([row["subject"] for row in rows], ["sub-a"])

    def test_an_unlinked_subject_resolves_to_nothing(self):
        self.assertIsNone(sessions.resolve_google_identity("never-linked",
                                                          self.PROVIDER))

    def test_a_fresh_link_has_never_been_used(self):
        # last_used_at starts empty rather than at created_at: "never" and "used
        # the instant it was made" are different facts and only one is true.
        row = sessions.link_google_identity(self.SUBJECT, "alice")
        self.assertIsNone(row["last_used_at"])

    def test_resolving_marks_the_link_as_used(self):
        sessions.link_google_identity(self.SUBJECT, "alice")
        first = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER,
                                                 now=1000.0)
        self.assertEqual(first["last_used_at"], 1000.0)
        second = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER,
                                                 now=1500.0)
        self.assertEqual(second["last_used_at"], 1500.0)

    def test_touch_false_leaves_last_used_at_alone(self):
        # The login callback uses touch=False to answer "is this Google account
        # already linked to me?" without counting as a use: a sign-in that is then
        # refused must not leave a timestamp, and a caller that polls would make
        # last_used_at meaningless.
        sessions.link_google_identity(self.SUBJECT, "alice")
        sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER, now=1000.0)
        sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER, now=9000.0,
                                         touch=False)
        after = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER,
                                                 touch=False)
        self.assertEqual(after["last_used_at"], 1000.0,
                         "a preview must not move last_used_at")

    def test_a_failed_resolution_does_not_mark_the_link_as_used(self):
        sessions.link_google_identity(self.SUBJECT, "alice")
        self.assertIsNone(sessions.resolve_google_identity("nobody",
                                                           self.PROVIDER,
                                                           now=9000.0))
        after = sessions.resolve_google_identity(self.SUBJECT, self.PROVIDER,
                                                 touch=False)
        self.assertIsNone(after["last_used_at"])

    def test_unlinking_is_scoped_to_the_owner(self):
        # Deleting by subject alone would let one vault remove another vault's
        # link, so the ownership test has to be in the UPDATE and not in Python
        # after the row has already been read.
        sessions.link_google_identity(self.SUBJECT, "alice")
        self.assertFalse(sessions.unlink_google_identity(self.SUBJECT, "bob",
                                                         self.PROVIDER))
        self.assertIsNotNone(sessions.resolve_google_identity(self.SUBJECT,
                                                             self.PROVIDER))

    def test_unlinking_removes_the_link(self):
        sessions.link_google_identity(self.SUBJECT, "alice")
        self.assertTrue(sessions.unlink_google_identity(self.SUBJECT, "alice",
                                                        self.PROVIDER))
        self.assertIsNone(sessions.resolve_google_identity(self.SUBJECT,
                                                           self.PROVIDER))
        self.assertEqual(sessions.list_google_identities("alice"), [])

    def test_unlinking_twice_is_not_an_error(self):
        sessions.link_google_identity(self.SUBJECT, "alice")
        self.assertTrue(sessions.unlink_google_identity(self.SUBJECT, "alice",
                                                        self.PROVIDER))
        self.assertFalse(sessions.unlink_google_identity(self.SUBJECT, "alice",
                                                         self.PROVIDER))

    def test_an_unlinked_subject_can_be_linked_to_a_different_vault(self):
        # The case that makes the restriction above recoverable: an operator
        # unlinks a mistyped link and gives the account to the right person.
        sessions.link_google_identity(self.SUBJECT, "alice")
        sessions.unlink_google_identity(self.SUBJECT, "alice", self.PROVIDER)
        row = sessions.link_google_identity(self.SUBJECT, "bob")
        self.assertEqual(row["user_id"], "bob")

    # One test covers the group: a blank field that keys a row is refused, and the
    # two cases are the two fields `link_google_identity` requires.
    def test_a_blank_key_field_is_refused(self):
        # An empty subject would make every unlinked token resolve at once; an
        # empty user_id is a link that grants nothing and would resolve to "" for
        # anybody holding the token.
        cases = {
            "empty subject": lambda value: sessions.link_google_identity(value, "alice"),
            "empty vault": lambda value: sessions.link_google_identity(self.SUBJECT, value),
        }
        for label, call in cases.items():
            for value in ("", "   ", None):
                with self.subTest(field=label, value=repr(value)):
                    with self.assertRaises(ValueError):
                        call(value)

    def test_oversized_display_fields_are_truncated_not_refused(self):
        # The opposite policy from the credentials above, and deliberately: these
        # are shown in a list, so cutting the tail is the harmless repair, and a
        # refusal would make a long display name impossible to link at all.
        row = sessions.link_google_identity(self.SUBJECT, "alice",
                                            email="e" * 500, name="n" * 500)
        self.assertEqual(len(row["email"]), sessions.MAX_EMAIL_CHARS)
        self.assertEqual(len(row["display_name"]), sessions.MAX_NAME_CHARS)


# ---------------------------------------------------------------------------
# Admin-facing reads and writes
#
# The functions below are the admin surface added on top of the stores already
# covered above: undo a suspension, kill every key a vault owns, unlink its
# external identities, and list the operator's htpasswd. They are ordinary store
# calls, so they are tested the same way -- by calling them.
# ---------------------------------------------------------------------------

class AccountEnableTests(StoreCase):
    """`enable_credentials`, the inverse of `disable_credentials`.

    The property worth testing is not "returns True", it is that an account
    which was signing in, stopped signing in, and then signs in again. Every
    assertion below therefore goes through `verify_account_password`, because a
    return value is what the function reports about itself and a login is what
    the operator is going to try.
    """

    PASSWORD = "correct horse battery staple"

    def register(self, user_id="alice", email="alice@example.com"):
        """A registered, address-verified account that can actually sign in."""
        sessions.create_credentials(user_id, self.PASSWORD, email)
        sessions.verify_email_token(sessions.issue_verification_token(user_id))

    def test_enabling_restores_login_after_a_disable(self):
        self.register()
        self.assertTrue(sessions.verify_account_password("alice", self.PASSWORD))

        self.assertTrue(sessions.disable_credentials("alice"))
        self.assertFalse(
            sessions.verify_account_password("alice", self.PASSWORD),
            "a disabled account must stop signing in, or disable is not what it claims",
        )

        self.assertTrue(sessions.enable_credentials("alice"))
        self.assertTrue(
            sessions.verify_account_password("alice", self.PASSWORD),
            "enable_credentials must actually restore the login, not just flip a column",
        )

    def test_enabling_an_account_that_is_not_disabled_reports_nothing_happened(self):
        # The `AND disabled_at IS NOT NULL` guard, asserted on the return value
        # *and* on the row. Asserting only the return value would pass against a
        # bare `SET disabled_at = NULL` that also bumped updated_at, which is the
        # defect the guard exists to prevent.
        self.register()
        before = sessions.get_credentials("alice")
        self.assertIsNone(before["disabled_at"])

        self.assertFalse(sessions.enable_credentials("alice", now=9999.0))

        after = sessions.get_credentials("alice")
        self.assertIsNone(after["disabled_at"])
        self.assertEqual(
            after["updated_at"], before["updated_at"],
            "enabling an already-enabled account must not bump updated_at: that "
            "would make 'last changed' track how often an admin looked at the table",
        )

    def test_a_blank_key_is_refused_rather_than_touching_a_row(self):
        # The account is *disabled* going in, which is the half that matters.
        # With a live (never-disabled) account the query's own
        # `AND disabled_at IS NOT NULL` would match nothing, so the assertion
        # would hold even against a predicate that a blank key could match --
        # exactly the defect the `if not key` guard is there to stop.
        self.register()
        self.assertTrue(sessions.disable_credentials("alice", now=1000.0))
        before = sessions.get_credentials("alice")
        self.assertIsNotNone(before["disabled_at"])

        for value in ("", "   ", None):
            with self.subTest(value=repr(value)):
                self.assertFalse(sessions.enable_credentials(value))

        self.assertEqual(
            sessions.get_credentials("alice"), before,
            "a blank vault key must re-enable nothing at all, including an "
            "account that is genuinely suspended",
        )
        self.assertFalse(
            sessions.verify_account_password("alice", self.PASSWORD),
            "the account must still be locked out after a refused enable",
        )

    def test_the_now_argument_is_the_timestamp_that_is_written(self):
        # Explicit rather than defaulted: `time.time()` would make the assertion
        # a range check, and a range check cannot tell an honoured argument from
        # an ignored one that happened to be close to it.
        self.register()
        self.assertTrue(sessions.disable_credentials("alice", now=1000.0))
        disabled = sessions.get_credentials("alice")
        self.assertEqual(disabled["disabled_at"], 1000.0)

        self.assertTrue(sessions.enable_credentials("alice", now=2000.0))
        enabled = sessions.get_credentials("alice")
        self.assertIsNone(enabled["disabled_at"])
        self.assertEqual(
            enabled["updated_at"], 2000.0,
            "updated_at must be the moment passed in, not time.time()",
        )

    def test_enabling_leaves_the_password_and_the_verification_alone(self):
        self.register()
        sessions.disable_credentials("alice", now=1000.0)
        sessions.enable_credentials("alice", now=2000.0)
        row = sessions.get_credentials("alice")
        self.assertIsNotNone(row["password_hash"])
        self.assertIsNotNone(row["email_verified_at"])
        self.assertTrue(sessions.verify_account_password("alice", self.PASSWORD))

    def test_disabling_and_enabling_is_repeatable(self):
        self.register()
        for moment in (1000.0, 2000.0):
            with self.subTest(moment=moment):
                self.assertTrue(sessions.disable_credentials("alice", now=moment))
                self.assertFalse(sessions.verify_account_password("alice", self.PASSWORD))
                self.assertTrue(sessions.enable_credentials("alice", now=moment + 1))
                self.assertTrue(sessions.verify_account_password("alice", self.PASSWORD))


class RevokeAllPsksTests(StoreCase):
    """`revoke_all_psks`, the "disable the account properly" operation.

    Disabling a password login is not enough to disable a vault: `/mcp`
    accepts an access key and nothing else, so an admin who disables an account
    without revoking its keys leaves that account's MCP clients working. The
    ownership filter is the load-bearing half of that, and it is asserted by
    looking at the other user's keys afterwards rather than by reading the SQL.
    """

    def seed(self, user_id, count):
        return [sessions.create_psk(user_id, label=f"{user_id}-{i}") for i in range(count)]

    def statuses(self, user_id):
        return {row["id"]: row["status"] for row in sessions.list_psks(user_id)}

    def test_it_revokes_every_key_the_user_owns(self):
        mine = self.seed("alice", 2)

        self.assertEqual(sessions.revoke_all_psks("alice"), 2)

        self.assertEqual(
            {status for status in self.statuses("alice").values()}, {"revoked"},
            "every key the user owns must end up revoked",
        )
        self.assertEqual(
            set(self.statuses("alice")), {row["id"] for row in mine},
            "the revoked rows are kept, not deleted: a key that vanishes from the "
            "list is indistinguishable from one that was never minted",
        )

    def test_it_leaves_another_users_keys_alone(self):
        # Separate from the test above on purpose. Asserting both halves in one
        # method means the return-value assertion fires first on a dropped
        # `WHERE user_id = ?` -- 3 instead of 2 -- and the ownership claim is
        # never shown to be guarded at all. The failure that matters here is
        # silent: the count is still a number an admin would believe.
        self.seed("alice", 2)
        theirs = self.seed("bob", 1)

        sessions.revoke_all_psks("alice")

        self.assertEqual(
            self.statuses("bob"), {theirs[0]["id"]: "active"},
            "another user's keys must survive: the WHERE clause is the ownership "
            "check, and dropping it revokes every vault's credentials at once",
        )
        self.assertIsNotNone(sessions.resolve_psk(theirs[0]["key"]))

    def test_the_returned_count_is_the_number_of_live_keys(self):
        self.seed("alice", 3)
        self.assertEqual(sessions.revoke_all_psks("alice"), 3)
        # Second pass finds nothing live, so 0 -- not the number of rows the
        # user has ever owned. The `AND revoked_at IS NULL` guard is what makes
        # the count mean "keys killed by this call".
        self.assertEqual(sessions.revoke_all_psks("alice"), 0)

    def test_an_unknown_or_blank_user_revokes_nothing(self):
        keep = self.seed("alice", 2)
        self.assertEqual(sessions.revoke_all_psks("nobody"), 0)
        for value in ("", "   ", None):
            with self.subTest(value=repr(value)):
                self.assertEqual(sessions.revoke_all_psks(value), 0)
        self.assertEqual(
            {status for status in self.statuses("alice").values()}, {"active"},
            "a refused revoke must not have touched anyone's keys",
        )
        for row in sessions.list_psks("alice"):
            self.assertIn(row["id"], {k["id"] for k in keep})

    def test_the_now_argument_is_the_timestamp_that_is_written(self):
        keys = self.seed("alice", 1)
        self.assertEqual(sessions.revoke_all_psks("alice", now=4242.0), 1)
        conn = sqlite3.connect(sessions.db_path())
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT revoked_at FROM psks WHERE id = ?", (keys[0]["id"],)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["revoked_at"], 4242.0)


class HtpasswdListingTests(unittest.TestCase):
    """`list_htpasswd_users` -- the one store this app reads and never writes.

    The file is mounted `:ro` and belongs to the operator, so this function's
    whole contract is "parse it, lose nothing, invent nothing". Every case below
    is a line shape that appears in real htpasswd files, and each one is a way
    a naive parser puts a comment or a hash fragment into a username column in
    an admin table.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vault-htpasswd-")
        self._saved = os.environ.get("HTPASSWD_PATH")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._saved is None:
            os.environ.pop("HTPASSWD_PATH", None)
        else:
            os.environ["HTPASSWD_PATH"] = self._saved

    def write(self, text, name="htpasswd"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.environ["HTPASSWD_PATH"] = path
        return path

    def test_names_come_back_sorted(self):
        self.write("zoe:$2y$05$abcdefghijklmnopqrstuv\nalice:$2y$05$qrstuvwxyz\n")
        self.assertEqual(sessions.list_htpasswd_users(), ["alice", "zoe"])

    def test_blank_lines_and_comments_are_skipped(self):
        self.write(
            "# a comment about alice\n"
            "\n"
            "alice:$2y$05$hash\n"
            "   \n"
            "#bob:$2y$05$notanaccount\n"
        )
        self.assertEqual(
            sessions.list_htpasswd_users(), ["alice"],
            "a comment line is prose, not an account: keeping it would show the "
            "operator a user named '#a comment about alice'",
        )

    def test_a_line_with_no_colon_is_skipped(self):
        self.write("alice:$2y$05$hash\norphan-with-no-colon\nbob:$2y$05$hash\n")
        self.assertEqual(sessions.list_htpasswd_users(), ["alice", "bob"])

    def test_a_bcrypt_hash_is_one_name_and_not_its_fragments(self):
        # bcrypt is `$2y$05$<22-char salt><31-char digest>` and contains no
        # colon, which is the common case. The line is stored verbatim here so
        # that a parser splitting on every colon, or one that keeps the hash,
        # fails visibly rather than by accident.
        digest = "$2y$05$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN"
        self.write("alice:%s\n" % digest)
        self.assertEqual(sessions.list_htpasswd_users(), ["alice"])

    def test_a_hash_containing_a_colon_is_not_split_into_the_name(self):
        # Not a scheme htpasswd writes today, and the docstring says so -- the
        # parse is deliberately "first colon, rest is opaque" because a future
        # scheme might contain one. Splitting on the LAST colon instead would
        # silently rename every such account, which is why this is a test rather
        # than a comment.
        self.write("alice:{SHA}abc:def\n")
        self.assertEqual(sessions.list_htpasswd_users(), ["alice"])

    def test_a_duplicate_name_appears_once(self):
        self.write("alice:$2y$05$one\nalice:$2y$05$two\n")
        self.assertEqual(sessions.list_htpasswd_users(), ["alice"])

    def test_an_unset_path_is_an_empty_list(self):
        os.environ.pop("HTPASSWD_PATH", None)
        self.assertEqual(sessions.list_htpasswd_users(), [])

    def test_a_missing_file_is_an_empty_list(self):
        os.environ["HTPASSWD_PATH"] = os.path.join(self.tmp, "not-here")
        self.assertEqual(sessions.list_htpasswd_users(), [])

    def test_an_empty_path_is_an_empty_list(self):
        os.environ["HTPASSWD_PATH"] = "   "
        self.assertEqual(sessions.list_htpasswd_users(), [])

    def test_an_unreadable_file_is_an_empty_list(self):
        # A path that exists but cannot be opened -- a directory, or a bind
        # mount the container cannot read. Raising here would take down the
        # admin page for a reason that has nothing to do with the vault.
        #
        # The try/except is in the test so that the failure is an assertion
        # rather than an escaped IsADirectoryError: "the function raised" and
        # "the function returned the wrong thing" are the same defect here, and
        # only one of them is a statement about what the function did.
        os.environ["HTPASSWD_PATH"] = self.tmp
        try:
            found = sessions.list_htpasswd_users()
        except OSError as exc:
            self.fail("list_htpasswd_users raised %r on an unreadable path" % (exc,))
        self.assertEqual(found, [])


class AdminGoogleIdentityTests(StoreCase):
    """`list_all_google_identities` and `delete_google_identities`.

    The per-vault direction is already covered by `GoogleIdentityStoreTests`.
    These are the admin direction: walk the whole table, and unlink one vault's
    rows from it. `delete_google_identities` exists because deleting the
    credentials row alone leaves the Google link behind, and a link pointing at
    a vault with no account is a way back in -- `resolve_google_identity` would
    still resolve the subject to a `user_id` that can no longer be disabled,
    because there is nothing left to disable.
    """

    def link(self, subject, user_id, email="", name=""):
        return sessions.link_google_identity(subject, user_id, email=email, name=name)

    def test_it_lists_every_vaults_identities_at_once(self):
        self.link("sub-alice-1", "alice", email="a1@example.com", name="Alice One")
        self.link("sub-alice-2", "alice", email="a2@example.com", name="Alice Two")
        self.link("sub-bob-1", "bob", email="bob@example.com", name="Bob One")

        rows = sessions.list_all_google_identities()
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            sorted(row["user_id"] for row in rows), ["alice", "alice", "bob"],
            "every vault's links must appear -- a row is the only evidence that a "
            "vault has a Google sign-in at all",
        )
        self.assertEqual(
            sorted(row["email"] for row in rows),
            ["a1@example.com", "a2@example.com", "bob@example.com"],
        )

    def test_the_subject_is_never_in_an_admin_row(self):
        # Deliberately NOT a substring search over the function's source: the
        # word appears in the docstring that explains why it is excluded, so
        # that check would pass on the defect it exists to catch. This asserts
        # on the returned dicts, where the key either is or is not.
        self.link("secret-subject-1", "alice")
        self.link("secret-subject-2", "bob")
        rows = sessions.list_all_google_identities()
        self.assertEqual(len(rows), 2)
        for row in rows:
            with self.subTest(user_id=row["user_id"]):
                self.assertNotIn(
                    "subject", row,
                    "subject is the primary key of an identity and has no place "
                    "in an admin listing",
                )
        self.assertNotIn("secret-subject-1", repr(rows))

    def test_deleting_one_vaults_links_leaves_the_others(self):
        self.link("sub-alice-1", "alice")
        self.link("sub-alice-2", "alice")
        self.link("sub-bob-1", "bob")

        self.assertEqual(sessions.delete_google_identities("alice"), 2)

        rows = sessions.list_all_google_identities()
        self.assertEqual([row["user_id"] for row in rows], ["bob"])
        self.assertEqual(
            [r["user_id"] for r in sessions.list_google_identities("bob")], ["bob"]
        )
        self.assertEqual(sessions.list_google_identities("alice"), [])

    def test_deleting_frees_the_vault_key_name(self):
        # The reason the delete exists: an unlinked vault must be able to take
        # the name again, and `user_id_taken` refuses a name held by any store.
        self.link("sub-alice", "alice")
        self.assertTrue(sessions.user_id_taken("alice"))
        sessions.delete_google_identities("alice")
        self.assertFalse(sessions.user_id_taken("alice"))

    def test_an_unlinked_subject_stops_resolving(self):
        self.link("sub-alice", "alice")
        self.assertIsNotNone(sessions.resolve_google_identity("sub-alice"))
        sessions.delete_google_identities("alice")
        self.assertIsNone(
            sessions.resolve_google_identity("sub-alice"),
            "a deleted link must not still resolve: that is the way back into a "
            "vault whose account no longer exists",
        )

    def test_a_blank_vault_deletes_nothing(self):
        self.link("sub-alice", "alice")
        for value in ("", "   ", None):
            with self.subTest(value=repr(value)):
                self.assertEqual(sessions.delete_google_identities(value), 0)
        self.assertEqual(len(sessions.list_all_google_identities()), 1)

    def test_deleting_twice_is_not_an_error(self):
        self.link("sub-alice", "alice")
        self.assertEqual(sessions.delete_google_identities("alice"), 1)
        self.assertEqual(sessions.delete_google_identities("alice"), 0)

    def test_deleting_one_vault_reports_only_its_own_rows(self):
        self.link("sub-alice-1", "alice")
        self.link("sub-alice-2", "alice")
        self.link("sub-bob-1", "bob")
        self.assertEqual(sessions.delete_google_identities("bob"), 1)
        self.assertEqual(
            sorted(row["user_id"] for row in sessions.list_all_google_identities()),
            ["alice", "alice"],
            "the WHERE clause is the ownership check; dropping it wipes every "
            "vault's sign-in links at once",
        )


if __name__ == "__main__":
    unittest.main()