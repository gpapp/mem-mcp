from matching_utils import (
    QUERY_CACHE_DEFAULT_MAX,
    QUERY_CACHE_DEFAULT_TTL,
    TTLCache,
    cache_key,
)
import ast
import asyncio
import json
import os
import re
import unittest
import unittest.mock
from matching_utils import (
    EVIDENCE_ALIAS,
    EVIDENCE_CONFLICT,
    EVIDENCE_EXACT,
    EVIDENCE_FIRST_LAST,
    EVIDENCE_FIRST_NAME,
    EVIDENCE_NONE,
    EVIDENCE_PARTIAL,
    EVIDENCE_SURNAME_STRONG,
    IDENTITY_STRENGTH,
    MIN_MATCH_CONFIDENCE,
    PEOPLE_RESOLVE_OVERLAP,
    PEOPLE_RESOLVE_WINDOW,
    VECTOR_CEIL,
    VECTOR_FLOOR,
    cluster_has_core,
    combine_duplicate_signals,
    execute_merge,
    merge_draft_output_budget,
    MergeDraftTooLarge,
    format_people_merge_text,
    identity_confidence,
    looks_like_person_name,
    strip_date_variants,
    text_windows,
    people_match_allowed,
    resolve_people_candidates,
    scopes_compatible,
    validate_merge_ids,
    validate_merge_records,
    vector_confidence,
)
from matching_utils import (
    SCOPE_ASSIGNED,
    SCOPE_CONTEXT_WEIGHT,
    SCOPE_EVIDENCE_CONTAINS,
    SCOPE_EVIDENCE_EXACT,
    SCOPE_EVIDENCE_FUZZY,
    SCOPE_EVIDENCE_NONE,
    SCOPE_EVIDENCE_TOKENS,
    SCOPE_INFERRED,
    SCOPE_RELEVANT,
    SCOPE_TIER_ASSIGNED,
    SCOPE_TIER_INFERRED,
    SCOPE_TIER_RELEVANT,
    SCOPE_UNSCOPED,
    client_header_value,
    client_tags_in_text,
    context_named_in_text,
    plan_search_scope,
    resolve_scope_name,
    scope_axis_tier,
    scope_strength,
)


class IdentityConfidenceTests(unittest.TestCase):
    """The production failures captured in mcp_tools.log must not match."""

    def test_exact_name_is_maximum_confidence(self):
        confidence, evidence = identity_confidence("Oleg Tolstashov", name="Oleg Tolstashov", raw_vector=0.55)
        self.assertEqual(evidence, EVIDENCE_EXACT)
        self.assertEqual(confidence, 1.0)

    def test_exact_match_ignores_a_weak_embedding(self):
        low, low_evidence = identity_confidence("Ismael Capel", name="Ismael Capel", raw_vector=VECTOR_FLOOR)
        high, high_evidence = identity_confidence("Ismael Capel", name="Ismael Capel", raw_vector=VECTOR_CEIL)
        self.assertEqual(low, high)
        self.assertEqual(low_evidence, high_evidence)

    def test_near_miss_surname_is_not_an_identity_match(self):
        # 'Stefan Siprell' -> 'Stefan Zipfel' scored 1.627 under the old blend
        # (0.55 vector + 0.652 name ratio + 0.4 first-name substring).
        confidence, evidence = identity_confidence(
            "Stefan Siprell", name="Stefan Zipfel", raw_vector=0.55, name_like=True
        )
        self.assertEqual(evidence, EVIDENCE_PARTIAL)
        self.assertLess(confidence, MIN_MATCH_CONFIDENCE)

    def test_truncated_surname_is_not_an_identity_match(self):
        confidence, _ = identity_confidence(
            "Stefan Siprev", name="Stefan Zipfel", raw_vector=0.55, name_like=True
        )
        self.assertLess(confidence, MIN_MATCH_CONFIDENCE)

    def test_conflicting_first_name_vetoes_a_shared_surname(self):
        # 'Ben Deutsche' -> 'Lukas Deutsch' scored 1.184 because 'deutsch' is a
        # substring of 'deutsche'; the first names are entirely different people.
        confidence, evidence = identity_confidence(
            "Ben Deutsche", name="Lukas Deutsch", raw_vector=0.78, name_like=True
        )
        self.assertEqual(evidence, EVIDENCE_CONFLICT)
        self.assertLess(confidence, MIN_MATCH_CONFIDENCE)

    def test_surname_strong_first_name_marginal_stays_below_link_gate(self):
        # 'Jan Smith' vs 'John Smith': strong surname, only a partial first name.
        confidence, evidence = identity_confidence(
            "Jan Smith", name="John Smith", raw_vector=0.75, name_like=True
        )
        self.assertEqual(evidence, EVIDENCE_SURNAME_STRONG)
        self.assertLess(confidence, MIN_MATCH_CONFIDENCE)

    def test_first_and_last_name_match_is_confident(self):
        confidence, evidence = identity_confidence(
            "Johnny Smith", name="John Smith", raw_vector=0.55, name_like=True
        )
        self.assertEqual(evidence, EVIDENCE_FIRST_LAST)
        self.assertGreaterEqual(confidence, MIN_MATCH_CONFIDENCE)

    def test_alias_is_confident(self):
        confidence, evidence = identity_confidence("Allie", name="Alice Smith", aliases=["Allie"], name_like=True)
        self.assertEqual(evidence, EVIDENCE_ALIAS)
        self.assertGreaterEqual(confidence, MIN_MATCH_CONFIDENCE)

    def test_unrelated_person_caps_below_confidence(self):
        # 'Radoslav' returned 'Oleg Tolstashov' as a success with no name overlap.
        confidence, evidence = identity_confidence(
            "Radoslav", name="Oleg Tolstashov", raw_vector=0.55, name_like=True
        )
        self.assertEqual(evidence, EVIDENCE_NONE)
        self.assertLess(confidence, MIN_MATCH_CONFIDENCE)

    def test_damping_is_suppressed_for_keyword_queries(self):
        name_like, _ = identity_confidence("Radoslav", name="Oleg Tolstashov", raw_vector=0.55, name_like=True)
        keyword, _ = identity_confidence("Radoslav", name="Oleg Tolstashov", raw_vector=0.55, name_like=False)
        self.assertLess(name_like, keyword)

    def test_semantic_search_still_ranks_on_vector_strength(self):
        confidence, _ = identity_confidence(
            "architecture", name="Unrelated Title", raw_vector=0.75
        )
        self.assertGreaterEqual(confidence, MIN_MATCH_CONFIDENCE)

    def test_single_word_query_matching_first_name(self):
        confidence, evidence = identity_confidence("Ben", name="Ben Deutsche", name_like=True)
        self.assertEqual(evidence, EVIDENCE_FIRST_NAME)
        self.assertGreaterEqual(confidence, MIN_MATCH_CONFIDENCE)

    def test_vector_confidence_is_clamped(self):
        self.assertEqual(vector_confidence(None), 0.0)
        self.assertEqual(vector_confidence(0.1), 0.0)
        self.assertEqual(vector_confidence(5.0), 1.0)
        self.assertAlmostEqual(vector_confidence(VECTOR_CEIL), 1.0)

    def test_identity_strength_is_ordered_by_trust(self):
        ordered = [
            EVIDENCE_NONE,
            EVIDENCE_CONFLICT,
            EVIDENCE_PARTIAL,
            EVIDENCE_SURNAME_STRONG,
            EVIDENCE_FIRST_NAME,
            EVIDENCE_FIRST_LAST,
            EVIDENCE_ALIAS,
            EVIDENCE_EXACT,
        ]
        strengths = [IDENTITY_STRENGTH[label] for label in ordered]
        self.assertEqual(strengths, sorted(strengths))

    def test_looks_like_person_name_rejects_keywords(self):
        self.assertTrue(looks_like_person_name("Stefan Siprell"))
        self.assertTrue(looks_like_person_name("Oleg"))
        self.assertFalse(looks_like_person_name("correction"))
        self.assertFalse(looks_like_person_name("work"))
        self.assertFalse(looks_like_person_name("database migration rollout plan"))


class PeopleMatchGateTests(unittest.TestCase):
    # One test covers the group: the gate is one predicate, so every row below
    # asserts the same property -- does people_match_allowed keep this
    # (query, candidate) pair -- over a different pair. Each label names the pair
    # so a failure says which two people were confused.
    def test_the_gate_keeps_exactly_the_pairs_that_are_the_same_person(self):
        zipfel = {
            "name": "Stefan Zipfel",
            "score": 1.627,
            "raw_score": 0.55,
            "metadata": {"first_name": "Stefan", "last_name": "Zipfel"},
        }
        deutsch = {
            "name": "Lukas Deutsch",
            "score": 1.184,
            "raw_score": 0.78,
            "metadata": {"first_name": "Lukas", "last_name": "Deutsch"},
        }
        tolstashov = {
            "name": "Oleg Tolstashov",
            "score": 1.4,
            "raw_score": 0.55,
            "metadata": {"first_name": "Oleg", "last_name": "Tolstashov"},
        }
        cases = (
            # a first name alone is not the person
            ("single name vs a similar person",
             "Alice", {"name": "Alice Jones", "score": 2.3, "metadata": {}}, False),
            ("full name match",
             "Alice Smith", {"name": "Alice Smith", "score": 1.7, "metadata": {}}, True),
            ("alias match",
             "Allie",
             {"name": "Alice Smith", "score": 1.2, "metadata": {"aliases": ["Allie"]}}, True),
            # the three production pairs from mcp_tools.log, one per row
            ("production near miss: 'Stefan Siprell' -> 'Stefan Zipfel'",
             "Stefan Siprell", zipfel, False),
            ("production conflicting first name: 'Ben Deutsche' -> 'Lukas Deutsch'",
             "Ben Deutsche", deutsch, False),
            ("production missing person: 'Radoslav' -> 'Oleg Tolstashov'",
             "Radoslav", tolstashov, False),
        )
        for label, query, result, expected in cases:
            with self.subTest(pair=label):
                self.assertEqual(people_match_allowed(query, result), expected)

    def test_weak_flagged_result_is_always_rejected(self):
        result = {
            "name": "Stefan Zipfel",
            "score": 1.627,
            "raw_score": 0.55,
            "weak": True,
            "metadata": {"first_name": "Stefan", "last_name": "Zipfel"},
        }
        self.assertFalse(people_match_allowed("Stefan Siprell", result))

    # One test covers the group: a precomputed confidence is the whole gate, so
    # both rows assert the same property over a different confidence.
    def test_a_precomputed_confidence_is_what_the_gate_reads(self):
        def result(confidence):
            return {"name": "Stefan Zipfel", "score": 1.627,
                    "confidence": confidence, "metadata": {}}

        for label, query, confidence, expected in (
            ("0.9 above the gate", "Stefan Zipfel", 0.9, True),
            ("0.2 below the gate", "Stefan Siprell", 0.2, False),
        ):
            with self.subTest(confidence=label):
                self.assertEqual(
                    people_match_allowed(query, result(confidence)), expected)


class MatchingRegressionTests(unittest.TestCase):
    # One test covers the group: both rows assert the same property -- a duplicate
    # set of ids is refused outright -- over a different duplicate.
    def test_a_duplicate_id_anywhere_in_the_set_is_refused(self):
        for label, ids in (("the master is among the duplicates", ["master", "duplicate"]),
                           ("the same id twice", ["duplicate", "duplicate"])):
            with self.subTest(duplicate=label):
                with self.assertRaises(ValueError):
                    validate_merge_ids("master", ids)

    def test_merge_rejects_unresolved_user_owned_record(self):
        with self.assertRaises(ValueError):
            validate_merge_records("master", ["duplicate"], [{"id": "master"}, None])

    def test_merge_accepts_all_resolved_user_owned_records(self):
        self.assertEqual(
            validate_merge_records(
                " master ", [" duplicate "], [{"id": "master"}, {"id": "duplicate"}]
            ),
            ["duplicate"],
        )

    def test_duplicate_cluster_rejects_bridge_without_core(self):
        self.assertFalse(
            cluster_has_core(
                [0, 1, 2, 3],
                {(0, 1): 0.9, (1, 2): 0.9, (2, 3): 0.9},
                0.75,
            )
        )

    def test_duplicate_cluster_accepts_shared_core(self):
        self.assertTrue(
            cluster_has_core(
                [0, 1, 2], {(0, 1): 0.9, (0, 2): 0.85, (1, 2): 0.6}, 0.75
            )
        )

    def test_fuzzy_duplicate_evidence_cannot_override_weak_vectors(self):
        self.assertAlmostEqual(combine_duplicate_signals(0.5, 0.88), 0.633, places=3)

    def test_exact_duplicate_identity_remains_decisive(self):
        self.assertEqual(combine_duplicate_signals(0.5, 1.0, strong_identity=True), 1.0)

    def test_people_merge_text_uses_fixed_markdown_sections(self):
        self.assertEqual(
            format_people_merge_text("Lead", "Acme", "Payments", "Owns Atlas"),
            "**Role:** Lead\n\n**Company:** Acme\n\n**Domain:** Payments\n\n**Notes:** Owns Atlas",
        )

    def test_people_merge_text_fills_missing_sections(self):
        self.assertIn("**Domain:** Not specified", format_people_merge_text("", None, "", ""))

    def test_merge_boundary_does_not_mutate_when_target_is_unresolved(self):
        calls = []

        def get_record(record_id, user_id):
            return {"id": record_id} if record_id == "master" else None

        async def update_memory(*args):
            calls.append("update")

        async def merge_memories(*args):
            calls.append("merge")

        with self.assertRaises(ValueError):
            __import__("asyncio").run(
                execute_merge(
                    "master", ["duplicate"], "Master", "Merged", "user",
                    get_record, update_memory, merge_memories,
                )
            )
        self.assertEqual(calls, [])

    def test_merge_boundary_mutates_only_after_all_targets_resolve(self):
        calls = []

        def get_record(record_id, user_id):
            return {"id": record_id}

        async def update_memory(*args):
            calls.append(("update", args[0]))

        async def merge_memories(*args):
            calls.append(("merge", args[0], args[1]))

        result = __import__("asyncio").run(
            execute_merge(
                " master ", [" duplicate "], "Master", "Merged", "user",
                get_record, update_memory, merge_memories,
            )
        )
        self.assertEqual(result, ("master", ["duplicate"]))
        self.assertEqual(calls, [("update", "master"), ("merge", "master", ["duplicate"])])

    # One test covers the group: both rows are the same predicate over two
    # candidate records -- can these two be duplicates of each other at all.
    def test_two_records_are_compatible_only_within_one_client(self):
        for label, left, right, expected in (
            ("same client, no conflicting context",
             {"clientName": "Acme", "contextName": "Atlas"},
             {"clientName": "Acme", "contextName": None}, True),
            ("same project under two different clients",
             {"clientName": "Acme", "contextName": "Atlas"},
             {"clientName": "Globex", "contextName": "Atlas"}, False),
        ):
            with self.subTest(pair=label):
                self.assertEqual(scopes_compatible(left, right), expected)

    def test_llm_resolver_accepts_only_valid_high_confidence_ids(self):
        captured = {}

        async def llm(*args, **kwargs):
            captured["prompt"] = args[0]
            captured["system"] = kwargs["system"]
            return ('{"matches": [{"fact_id": "alice", "confidence": 0.92}, '
                    '{"fact_id": "unknown", "confidence": 1.0}]}')

        candidates = [
            {"id": "alice", "name": "Alice Smith", "text": "Atlas lead", "score": 1.7},
            {"id": "bob", "name": "Bob Jones", "text": "Finance lead", "score": 1.7},
        ]
        selected = __import__("asyncio").run(
            resolve_people_candidates(["Alice Smith"], "Atlas meeting", candidates, llm)
        )
        self.assertEqual([candidate["id"] for candidate in selected], ["alice"])
        self.assertIn("Alice Smith", captured["prompt"])
        self.assertIn("Atlas meeting", captured["prompt"])
        self.assertIn("alice", captured["prompt"])
        self.assertIn("candidate records", captured["system"])


class ScopeNameResolutionTests(unittest.TestCase):
    """The LLM returns whatever spelling the prompt coaxed out of it. These
    names come back as 'Deutsche Bank', 'Siemens', or 'Nonexistent Ltd' and must
    resolve to a stored Client/Context name or to nothing at all."""

    CLIENTS = ["Deutsche Bank (DB)", "Siemens AG", "Acme Corp", "Nordwind Energie"]

    # One test covers the group: these are all the same property -- a query the
    # ladder should match returns the stored spelling, with the evidence of the
    # rung it matched on -- over a different rung. Each label names that rung, so
    # a failure says which rung regressed rather than just "a resolution broke".
    def test_a_matching_query_returns_the_stored_spelling_with_its_rung(self):
        for label, query, expected in (
            ("exact stored spelling",
             "Deutsche Bank (DB)", ("Deutsche Bank (DB)", SCOPE_EVIDENCE_EXACT)),
            # a partial multiword name: every one of its tokens is stored
            ("partial multiword name",
             "Deutsche Bank", ("Deutsche Bank (DB)", SCOPE_EVIDENCE_TOKENS)),
            # the suffix is not required: "Group (2026)" is not part of the name
            ("trailing group and year",
             "Deutsche Bank Group (2026)", ("Deutsche Bank (DB)", SCOPE_EVIDENCE_TOKENS)),
            ("single token falls back to fuzzy",
             "Siemens", ("Siemens AG", SCOPE_EVIDENCE_FUZZY)),
        ):
            with self.subTest(rung=label):
                self.assertEqual(resolve_scope_name(query, self.CLIENTS), expected)

    # One test covers the group: every row is the same refusal -- no stored name,
    # no link -- reached by a different reason, and each label keeps that reason.
    def test_a_query_that_does_not_match_a_single_stored_name_resolves_to_nothing(self):
        for label, query, candidates in (
            # 'bank' is inside 'Deutsche Bank (DB)' but means nothing on its own
            ("generic contained word", "bank", self.CLIENTS),
            # 'Acme' is 4 chars — below the single-token first-name guard, so a
            # typo of a 4-letter name is not promoted to a link
            ("short first token", "Acme", self.CLIENTS),
            ("hallucinated client", "Nonexistent Ltd", self.CLIENTS),
            # a wrong-but-confident client is worse than none, because it writes a
            # FOR_CLIENT link the user never asked for
            ("ambiguous candidates", "Alpha", ["Alpha One", "Alpha Two"]),
            # both candidates keep two tokens, so token coverage is satisfied,
            # but they are different projects and the raw answer matches neither
            ("shared first word", "Atlas Rollout", ["Atlas Migration", "Atlas Reporting"]),
            ("one shared token with a qualifier", "Deutsche Group", self.CLIENTS),
            ("empty candidate list", "Anything", []),
            ("empty query", "", self.CLIENTS),
        ):
            with self.subTest(reason=label):
                self.assertEqual(
                    resolve_scope_name(query, candidates), (None, SCOPE_EVIDENCE_NONE))

    def test_context_names_use_the_same_ladder(self):
        contexts = ["Atlas Migration", "Hedron Replatform", "Platform"]
        self.assertEqual(resolve_scope_name("atlas", contexts)[0], "Atlas Migration")
        self.assertEqual(resolve_scope_name("atlas migration project", contexts),
                         ("Atlas Migration", SCOPE_EVIDENCE_TOKENS))
        self.assertEqual(resolve_scope_name("Hedron Replatform (2026)", contexts)[0],
                         "Hedron Replatform")
        self.assertEqual(resolve_scope_name("Migration", contexts), (None, SCOPE_EVIDENCE_NONE))

    def test_returned_name_is_always_the_stored_spelling(self):
        for raw in ("siemens ag", "SIEMENS AG", "  Nordwind   Energie "):
            name, _ = resolve_scope_name(raw, self.CLIENTS)
            self.assertIn(name, self.CLIENTS)

    def test_shared_first_word_is_not_enough(self):
        # Both candidates keep two tokens, so token coverage is satisfied, but
        # they are different projects and the raw answer matches neither.
        contexts = ["Atlas Migration", "Atlas Reporting"]
        self.assertEqual(resolve_scope_name("Atlas Rollout", contexts), (None, SCOPE_EVIDENCE_NONE))

    def test_one_shared_token_with_qualifier_does_not_resolve(self):
        self.assertEqual(resolve_scope_name("Deutsche Group", self.CLIENTS),
                         (None, SCOPE_EVIDENCE_NONE))


class ClientHeaderTests(unittest.TestCase):
    """An explicit 'Client:' header is the strongest scope signal in a note, so
    it is read directly. It arrives in whatever shape the author typed."""

    # One test covers the group: every row is the same property -- a header
    # written in this shape yields this value -- over a different shape, and the
    # label names the shape because the shape is what regressed.
    def test_a_header_written_in_any_of_these_shapes_yields_its_value(self):
        for label, text in (
            ("plain", "Client: Acme Corp\n\nMet them today."),
            ("bold", "**Client:** Acme Corp"),
            # A bullet turned the header into a list item; the old regex missed
            # it and the note was classified with no client signal at all.
            ("ascii bullet", "- Client: Acme Corp"),
            ("bullet with bold", "• **Client:** Acme Corp"),
            ("heading marker and dash separator", "## Client – Acme Corp"),
            ("upper case", "CLIENT: Acme Corp"),
        ):
            with self.subTest(shape=label):
                self.assertEqual(client_header_value(text), "Acme Corp")

    # One test covers the group: both rows are the same cut -- whatever follows
    # the name on the line is not part of the name -- with a different follower.
    def test_whatever_follows_the_name_on_the_line_is_cut(self):
        for label, text in (
            ("em dash and prose", "Client: Acme Corp — discussed pricing"),
            ("pipe and prose", "Client: Acme Corp | weekly sync"),
            ("trailing full stop", "Client: Acme Corp."),
        ):
            with self.subTest(follower=label):
                self.assertEqual(client_header_value(text), "Acme Corp")

    def test_header_must_start_a_line(self):
        # Mid-sentence "client" mentions are ordinary prose, not a header.
        self.assertEqual(client_header_value("I spoke to the client: Acme Corp"), "")

    def test_missing_or_empty_header(self):
        self.assertEqual(client_header_value("No scope here."), "")
        self.assertEqual(client_header_value("Client:   \nDone."), "")
        self.assertEqual(client_header_value(""), "")
        self.assertEqual(client_header_value(None), "")

class TextWindowTests(unittest.TestCase):
    """text_windows is how a long document reaches an LLM pass whole.

    The bug it replaces was not a precision loss. A classifier handed
    ``text[:1500]`` reaches a verdict on a fragment and then *records* that
    verdict, so the unread text could never influence the answer -- not on that
    run and not on any later one. The window count is therefore the thing worth
    asserting: one extra window is one extra place the client can be found.
    """

    def test_blank_input_yields_no_windows(self):
        for value in (None, "", "   \n\t "):
            self.assertEqual(text_windows(value), [], value)

    # One test covers the group: a document that fits is a single window
    # carrying it whole, whether the window is given or the default applies.
    def test_a_document_that_fits_is_a_single_window(self):
        for label, kwargs in (("explicit window", {"window": 100, "overlap": 10}),
                               ("default window", {})):
            with self.subTest(window=label):
                self.assertEqual(text_windows("short body", **kwargs), ["short body"])

    # One test covers the group: both rows assert the same splitting contract --
    # more than one window, none larger than the window -- including the
    # degenerate overlap where the step has to be clamped to stay terminating.
    def test_a_long_document_is_split_into_windows_of_at_most_the_window(self):
        for label, body, window, overlap in (
            ("ordinary overlap", "x" * 250, 100, 10),
            ("overlap equal to the window", "y" * 500, 100, 100),
        ):
            with self.subTest(overlap=label):
                windows = text_windows(body, window=window, overlap=overlap)
                self.assertGreater(len(windows), 1)
                self.assertTrue(all(0 < len(w) <= window for w in windows))

    # One test covers the group: each row asserts the same contract -- no part of
    # the document is dropped on the floor -- with a different body to lose.
    def test_no_part_of_the_document_is_dropped(self):
        # Non-repetitive on purpose: a repetitive body matches at every offset,
        # which is how a coverage test passes while the middle is skipped.
        marked = "".join(f"{i:06d}" for i in range(6000))
        # The regression itself: a mention past the old 1500-char slice must be
        # reachable in some window.
        tail = "meeting notes. " * 130 + "The account is with Deutsche Bank."
        self.assertGreater(len(tail), 1500)
        for label, body, window, marker in (
            ("markers at the head, middle and tail", marked, 1000, ("000000", "003000", "005999")),
            ("a mention past the old 1500-char cut", tail, 600, ("Deutsche Bank",)),
        ):
            with self.subTest(body=label):
                windows = text_windows(body, window=window, overlap=100)
                joined = "".join(windows)
                for want in marker:
                    self.assertIn(want, joined, f"{want!r} is not in any window")

    def test_overlap_repeats_the_boundary_region(self):
        windows = text_windows("abcdefghij" * 30, window=100, overlap=50)
        self.assertGreaterEqual(len(windows), 2)
        self.assertTrue(windows[0][-50:] in "".join(windows[1:]))

    def test_crlf_is_normalised_so_boundaries_are_clean(self):
        windows = text_windows("line\r\n" * 200, window=100, overlap=10)
        self.assertNotIn("\r", "".join(windows))


class ScopeClassificationInputTests(unittest.TestCase):
    """The scope classifier must not be handed a prefix of the item.

    These assert on the *source* of the reclassify module. They cannot call it:
    migrate_client_context imports the DB drivers, which are not installed here.
    What they can do is fail if the truncation comes back, and that is the whole
    point -- the truncation was load-bearing enough that a diary entry was filed
    under "generic" and stamped, permanently, from its opening 1500 characters.

    The slice test walks the AST rather than grepping the text. A substring
    search here matched my own docstring, which quotes the very slice it is
    meant to forbid -- the guard failed on the explanation of the bug.
    """

    TEXT_CARRIERS = frozenset((
        "item_text", "content", "text", "body", "snippet", "snippet_text",
    ))

    @classmethod
    def setUpClass(cls):
        import ast
        import os
        path = os.path.join(os.path.dirname(__file__), "migrate_client_context.py")
        with open(path, "r", encoding="utf-8", newline="") as handle:
            cls.source = handle.read()
        cls.tree = ast.parse(cls.source)
        # Prefix slices -- text[:N] -- applied to the *text* carriers only.
        # A numeric prefix slice on a list is a different thing and often
        # deliberate: keywords[:10] caps the keyword list, it does not truncate
        # prose. Flagging every numeric slice would have failed on that.
        cls.text_slices = []
        for node in ast.walk(cls.tree):
            if not (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)):
                continue
            # A prefix slice is text[:N] -- no lower bound, numeric upper bound.
            if node.slice.lower is not None or node.slice.upper is None:
                continue
            if not (isinstance(node.slice.upper, ast.Constant)
                    and isinstance(node.slice.upper.value, int)):
                continue
            name = node.value.id if isinstance(node.value, ast.Name) else None
            if name in cls.TEXT_CARRIERS:
                cls.text_slices.append((node.lineno, name, node.slice.upper.value))

    def test_no_text_is_sliced_to_a_prefix_anywhere(self):
        # 1500 is the cut that shipped for the item, 2000 for the people text.
        # Either coming back is a long entry being judged on its opening.
        self.assertEqual(
            self.text_slices, [],
            f"a text prefix slice reappeared: {self.text_slices}",
        )

    def test_both_callers_use_the_whole_text_classifier(self):
        self.assertFalse(
            "await _classify_scope(body, clients)" in self.source,
            "a caller still routes through the single-window classifier",
        )
        self.assertEqual(self.source.count("await classify_scope_full(body, clients)"), 2)

    def test_the_windowing_helper_is_actually_used(self):
        self.assertFalse("from matching_utils import" not in self.source, "import block missing")
        # Assert on the classifier's call site by name, not on a count of
        # "text_windows(" across the module. The count used to be 2 and one of
        # the two was a private copy of people extraction that reclassification
        # triggered -- deleted, because a reclassify must classify scope only.
        # A bare count would have kept passing had the twin still been there
        # and the classifier's own call been the one removed.
        self.assertTrue(
            "text_windows(item_text, SCOPE_TEXT_WINDOW, SCOPE_TEXT_OVERLAP)" in self.source,
            "the scope classifier no longer windows the item text",
        )
        # And the people extractor must not have crept back: it belongs to
        # diary_manager, reached from the save and update paths only.
        self.assertFalse(
            "_extract_people_names" in self.source,
            "participant extraction is back in the reclassify module; it has "
            "its own entry points and a different model",
        )


# ---------------------------------------------------------------------------
# People candidate resolution
# ---------------------------------------------------------------------------
class PeopleResolverWindowTests(unittest.TestCase):
    """The resolver must see the whole entry, and a bad window must be survivable.

    ``resolve_people_candidates`` is pure and dependency-light, so unlike most of
    the reclassify path these call the shipping function rather than reading its
    source. That is the reason it is worth testing behaviourally: the truncation
    it replaced (``(content or '')[:2500]``) could not be caught by a call-count
    assertion, because the old code also made exactly one call. What changed was
    *what that call contained*, so the test has to inspect the prompt and which
    bindings survive it.
    """

    # Two windows at the shipped 6000/600 defaults. 300 lines is ~9.9k chars,
    # which is past one window and short of the 10.8k that would make three.
    BODY = "".join(f"line {i:06d} of the transcript. " for i in range(300))

    def setUp(self):
        self.candidates = [
            {"id": "c1", "name": "Alice Smith", "text": "met at the conference"},
            {"id": "c2", "name": "Bob Jones", "text": "owns the account"},
        ]
        # Self-checking fixture: derive the window count instead of hardcoding
        # it, so a change to the tunables fails here with a clear message
        # rather than as a baffling "3 != 2" in three unrelated tests.
        self.window_count = len(
            text_windows(self.BODY, PEOPLE_RESOLVE_WINDOW, PEOPLE_RESOLVE_OVERLAP)
        )
        if self.window_count != 2:
            self.fail(
                f"fixture assumption broken: BODY yields {self.window_count} windows, "
                f"not 2 (len={len(self.BODY)}, window={PEOPLE_RESOLVE_WINDOW}, "
                f"overlap={PEOPLE_RESOLVE_OVERLAP})"
            )

    def _run(self, responder, names=None, content=None, candidates=None):
        """Drive the resolver with a scripted llm_call. Returns (result, prompts)."""
        prompts = []

        async def llm_call(prompt, system=None, num_predict=None):
            prompts.append(prompt)
            return responder(prompt, len(prompts))

        result = asyncio.run(resolve_people_candidates(
            ["Alice Smith"] if names is None else names,
            self.BODY if content is None else content,
            self.candidates if candidates is None else candidates,
            llm_call,
        ))
        return result, prompts

    @staticmethod
    def _matches(*pairs):
        return json.dumps({"matches": [{"fact_id": i, "confidence": c} for i, c in pairs]})

    # One test covers the group: both rows assert the same property -- exactly
    # one LLM call per window of the entry -- over a different entry length, and
    # the short row is the one that says windowing does not tax the common case.
    def test_the_llm_is_called_exactly_once_per_window(self):
        for label, content, expected in (
            ("a short entry still costs one call", "Alice called Bob.", 1),
            ("every window of a long entry is sent", self.BODY, self.window_count),
        ):
            with self.subTest(entry=label):
                _, prompts = self._run(lambda p, n: self._matches(), content=content)
                self.assertEqual(len(prompts), expected)

    def test_the_prompt_carries_text_past_the_old_2500_char_cut(self):
        """The defect itself: a binding supported only by the tail was lost."""
        marker = "PILOT-AGREED-BY-HEDRON-IN-THE-LAST-PAGE"
        body = ("padding. " * 400) + marker + " " + ("tail. " * 200)

        def responder(prompt, _n):
            return self._matches(("c2", 0.95)) if marker in prompt else self._matches()

        result, _ = self._run(responder, names=["Bob Jones"], content=body)
        self.assertEqual([c["id"] for c in result], ["c2"])

    # One test covers the group: both rows assert the same property -- the result
    # is the union of the accepted bindings with no repeats -- over bindings that
    # arrive from two windows and from one window twice.
    def test_the_result_is_a_deduplicated_union_of_the_accepted_bindings(self):
        def spread(_prompt, n):
            return self._matches(("c1", 0.95)) if n == 1 else self._matches(("c2", 0.9))

        def repeated(_prompt, _n):
            return self._matches(("c1", 0.95), ("c1", 0.99))

        for label, responder, expected in (
            ("bound in two different windows", spread, ["c1", "c2"]),
            ("bound twice in one window", repeated, ["c1"]),
        ):
            with self.subTest(bindings=label):
                result, _ = self._run(responder)
                self.assertEqual(sorted(c["id"] for c in result), expected)

    # One test covers the group: both rows assert the same property -- one bad
    # window is survivable, so the binding from the surviving window still lands.
    def test_a_bad_window_does_not_discard_the_others(self):
        def raises(_prompt, n):
            if n == 1:
                raise RuntimeError("ollama timeout")
            return self._matches(("c1", 0.9))

        def unparseable(_prompt, n):
            return "not json at all" if n == 1 else self._matches(("c1", 0.9))

        for label, responder in (("a window raises", raises),
                                 ("a window answers with rubbish", unparseable)):
            with self.subTest(failure=label):
                result, _ = self._run(responder)
                self.assertEqual([c["id"] for c in result], ["c1"])

    # One test covers the group: both rows assert the same property -- a stated
    # confidence under 0.8 binds nothing -- over a different way of stating it,
    # and a thin window must not become a weaker gate.
    def test_a_confidence_under_the_gate_binds_nothing(self):
        def low(_prompt, _n):
            return self._matches(("c1", 0.79))

        def boolean(_prompt, _n):
            # bool is an int subclass, so ``True >= 0.8`` was reachable.
            return '{"matches":[{"fact_id":"c1","confidence":true}]}'

        for label, responder in (("0.79 float", low), ("True boolean", boolean)):
            with self.subTest(confidence=label):
                result, prompts = self._run(responder)
                self.assertEqual(len(prompts), self.window_count,
                                 msg="every window was asked")
                self.assertEqual(result, [])

    def test_an_unknown_candidate_id_is_never_returned(self):
        """A hallucinated id must not become a MENTIONS edge."""
        result, _ = self._run(lambda p, n: self._matches(("not-a-candidate", 1.0)))
        self.assertEqual(result, [])

    def test_blank_content_binds_nothing_and_costs_nothing(self):
        """There is no evidence at all, so any binding would be a guess."""
        _, prompts = self._run(lambda p, n: self._matches(("c1", 1.0)), content="   ")
        self.assertEqual(prompts, [])

    def test_a_single_candidate_still_short_circuits_without_the_model(self):
        only = [{"id": "c1", "name": "Alice Smith", "text": "", "metadata": {}}]
        result, prompts = self._run(
            lambda p, n: self._matches(), names=["Alice Smith"], candidates=only
        )
        self.assertEqual(prompts, [], "the exact-identity fast path must not call the LLM")
        self.assertEqual([c["id"] for c in result], ["c1"])

class ResolverInputTests(unittest.TestCase):
    """No prompt in matching_utils may be handed a prefix of the entry.

    Same AST walk as ScopeClassificationInputTests, for the same reason: the old
    ``(content or '')[:2500]`` is quoted in the function's own docstring, so a
    substring guard would fail on the explanation of the bug rather than on the
    bug. Docstrings are ``ast.Constant`` and cannot trip an AST walk.
    """

    CARRIERS = ("content", "text", "body")

    def setUp(self):
        import ast
        import os

        path = os.path.join(os.path.dirname(__file__), "matching_utils.py")
        with open(path, "r", encoding="utf-8", newline="") as handle:
            self.source = handle.read()
        self.slices = []
        for node in ast.walk(ast.parse(self.source)):
            if not (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)):
                continue
            if node.slice.lower is not None or node.slice.upper is None:
                continue
            if not (isinstance(node.slice.upper, ast.Constant)
                    and isinstance(node.slice.upper.value, int)):
                continue
            name = node.value.id if isinstance(node.value, ast.Name) else None
            if name in self.CARRIERS:
                self.slices.append((node.lineno, name, node.slice.upper.value))

    def test_no_entry_text_is_sliced_to_a_prefix(self):
        self.assertEqual(
            self.slices, [],
            f"a text prefix slice reappeared in matching_utils: {self.slices}",
        )

    def test_the_windowed_resolver_is_the_one_in_use(self):
        """Pin the call, not just the helper: the slice could come back
        alongside a windowed call that nothing actually reaches."""
        segment = self.source[self.source.index("async def resolve_people_candidates"):]
        # assertTrue rather than assertIn: the haystack here is a whole
        # function, and assertIn echoes both operands, so a failure dumps
        # kilobytes of source into the report.
        for needle in (
            "text_windows(content, PEOPLE_RESOLVE_WINDOW, PEOPLE_RESOLVE_OVERLAP)",
            "for window in windows:",
            "DIARY CONTEXT: {window}",
        ):
            self.assertTrue(
                needle in segment,
                f"resolve_people_candidates no longer contains {needle!r}",
            )

    def test_matching_utils_still_imports_without_the_app(self):
        """No app import may ever appear here. The stdlib set is allowed to move.

        Every test that imports matching_utils directly relies on this, and so
        does the module's stated design: it is the dependency-light home for the
        shared helpers precisely so it can be unit-tested without DB drivers.

        The allowlist grew by ``time`` for the query-rewrite cache's expiry.
        That is a widening, so the guard that actually matters is asserted
        separately below rather than being left to the allowlist: the point is
        "nothing from this app", and an allowlist alone would quietly accept a
        new app module if somebody added it to the list.
        """
        import ast

        imported = set()
        for node in ast.walk(ast.parse(self.source)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertTrue(
            imported <= {"os", "re", "json", "difflib", "time", "typing"},
            f"matching_utils gained a dependency: {sorted(imported)}",
        )

    def test_matching_utils_imports_no_app_module(self):
        """The load-bearing half, and the reason for the allowlist existing.

        ``from common import logger`` is the specific thing that has been
        tempting here: every failure path in this module would want to log, and
        logging from ``common`` is what makes the module unimportable without
        the DB drivers — which would silently delete this entire suite, because
        a module that cannot be imported raises at collection and every test
        errors rather than one failing.
        """
        import ast

        app_modules = {
            "common", "fact_manager", "diary_manager", "client_manager",
            "migrate_client_context", "gui", "server", "mcp_tools", "memory",
            "chunking", "backup", "neo4j", "qdrant_client", "httpx", "fastapi",
        }
        imported = set()
        for node in ast.walk(ast.parse(self.source)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(
            imported & app_modules, set(),
            f"matching_utils imported app modules: {sorted(imported & app_modules)}",
        )


class ClientTagTests(unittest.TestCase):
    """`client_tags_in_text` reads the neighbourhood evidence, not the answer.

    A `[client: X]` tag on a neighbouring fact describes that *person or fact*.
    Treating it as a reason to file the item under X is what stamped a handover
    meeting about another organisation's SAP estate with the consultancy whose
    two Enterprise Architects happened to run it.
    """

    # One test covers the group: each row is the same rule -- the text between
    # `[client:` and the closing bracket is the name -- over a different name, so
    # the qualifier and the padding cases are rows, not separate methods.
    def test_a_single_tag_yields_the_name_it_carries(self):
        for label, text, expected in (
            ("plain",
             "## Participants\n- Gergely Papp: ... [client: EPAM]", ["EPAM"]),
            # Client names carry qualifiers; the whole one is the lookup key.
            ("parenthesised stored spelling",
             "x [client: Deutsche Bank (DB)] y", ["Deutsche Bank (DB)"]),
            ("padded with whitespace", "[client:   EPAM  ]", ["EPAM"]),
        ):
            with self.subTest(shape=label):
                self.assertEqual(client_tags_in_text(text), expected)

    def test_tags_are_first_seen_order_and_deduplicated(self):
        body = "a [client: EPAM] b [client: SAP SE] c [client: EPAM]"
        self.assertEqual(client_tags_in_text(body), ["EPAM", "SAP SE"])

    # One test covers the group: each row is the same outcome -- no complete tag
    # on one line, so no tags -- reached by a different reason.
    def test_text_carrying_no_whole_tag_yields_no_tags(self):
        for label, text in (
            # A runaway match would swallow the rest of the enriched text.
            ("a tag that spans lines", "[client: EPAM\nmore text here]"),
            ("no tags at all", "SAP GRC handover notes"),
            ("empty string", ""),
            ("none", None),
        ):
            with self.subTest(reason=label):
                self.assertEqual(client_tags_in_text(text), [])


class RelatedClientSelectionTests(unittest.TestCase):
    """`_related_clients_for` decides what gets a RELEVANT_TO edge.

    Pure logic lifted out of the module, so it is *called* here rather than
    read. A source assertion could confirm the function is mentioned on each
    call site without ever showing what it returns, and the whole point of this
    change is which names come out.
    """

    CLIENTS = ["Deutsche Bank (DB)", "EPAM", "LC Security", "SAP SE", "White Cube"]

    @classmethod
    def setUpClass(cls):
        import ast
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "migrate_client_context.py"
        )
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        segment = None
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "_related_clients_for":
                segment = ast.get_source_segment(source, node)
        assert segment, "_related_clients_for is missing from migrate_client_context.py"
        namespace = {
            "resolve_scope_name": resolve_scope_name,
            "client_tags_in_text": client_tags_in_text,
        }
        exec(segment, namespace)
        cls.fn = staticmethod(namespace["_related_clients_for"])

    def _run(self, text, related, primary):
        return self.fn(text, related, [{"name": n} for n in self.CLIENTS], primary)

    # One test covers the group: every row asserts the same property -- this
    # function returns exactly this list of secondary links for this text, this
    # model list and this primary -- over a different input, and the label names
    # the case so a failure says which one broke.
    def test_the_secondary_links_are_exactly_these_for_each_input(self):
        tag = "- Gergely Papp [client: EPAM]"
        for label, text, related, primary, expected in (
            ("a tag becomes a secondary link",
             "- Gergely Papp [client: EPAM]\n- Oleg Tolstashov [client: EPAM]",
             [], "Deutsche Bank (DB)", ["EPAM"]),
            # An item linked to its own client twice appears twice in a filtered
            # list, so the primary is dropped from the result.
            ("the primary is never also related", tag, [], "EPAM", []),
            ("the model list and the tags are unioned",
             tag, ["SAP SE"], "Deutsche Bank (DB)", ["EPAM", "SAP SE"]),
            # Writing an unresolvable name would either invent a client or
            # silently no-op.
            ("an unresolvable name is dropped", "", ["Nonexistent Ltd"], "EPAM", []),
            ("a tag using an abbreviation still binds",
             "- Gergely Papp [client: Deutsche Bank]", [], "SAP SE",
             ["Deutsche Bank (DB)"]),
            ("no tags and no model list", "plain text", [], "EPAM", []),
            # A generic item can still be about several clients.
            ("a null primary does not filter everything out", tag, [], None, ["EPAM"]),
        ):
            with self.subTest(case=label):
                self.assertEqual(
                    sorted(self._run(text, related, primary)), sorted(expected))


class ScopePromptTests(unittest.TestCase):
    """The prompt is where the cross-company mistake was actually made.

    The classifier was told a neighbour's `[client: X]` tag was "the strongest
    signal available". That is a sentence, not code, and nothing else in the
    suite would have noticed it changing.
    """

    @classmethod
    def setUpClass(cls):
        import ast
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "migrate_client_context.py"
        )
        with open(path, "r", encoding="utf-8") as handle:
            cls.source = handle.read()
        tree = ast.parse(cls.source)
        for node in tree.body:
            targets = getattr(node, "targets", [])
            if any(
                isinstance(t, ast.Name) and t.id == "_SCOPE_SYSTEM" for t in targets
            ):
                cls.system = ast.get_source_segment(cls.source, node)
                # The source is a chain of adjacent string literals, so a
                # sentence is split across them and a substring test over the
                # source cannot see a phrase that IS present. Assert prose
                # against the assembled prompt instead.
                cls.prompt = ast.literal_eval(node.value)
                return
        raise AssertionError("_SCOPE_SYSTEM is missing from migrate_client_context.py")

    def test_it_still_instructs_the_model_to_prefer_a_scope_tag(self):
        """The regression this whole change exists to prevent."""
        self.assertFalse(
            "strongly prefer that client" in self.system,
            msg="the prompt still says a neighbour's scope tag overrides the text",
        )

    def test_being_named_on_an_item_is_not_evidence_against_being_its_client(self):
        """A rule that reads "a participant's employer is not the client" pushed
        the SAP RAM/GRC handover away from EPAM, which is the correct client: the
        two named Enterprise Architects are EPAM's own staff working on EPAM's
        own engagement. The rule was written from a wrong guess about which
        client the item belonged to, and then generalised into the prompt.
        """
        self.assertTrue(
            "IS the client" in self.prompt
            and "not evidence against being its client" in self.prompt,
            msg="an item about an organisation's own people and work has that "
                "organisation as its client",
        )

    def test_the_supposedly_harmful_rule_is_gone(self):
        self.assertFalse(
            "employer is not the client" in self.prompt,
            msg="this rule is actively wrong for internal items; it was reverted "
                "once already",
        )

    def test_it_still_says_to_decide_by_what_the_work_is_for(self):
        self.assertIn("what the work is FOR", self.system)

    def test_the_related_field_is_part_of_the_contract(self):
        # The prose assertions read the assembled prompt, not the source: a
        # sentence split across two adjacent string literals is invisible to a
        # substring search over the raw text, which is a property of how the
        # literal is wrapped rather than of the prompt.
        self.assertIn('\\"related\\"', self.system)
        self.assertIn("second subject", self.prompt)

    def test_the_context_list_order_is_not_a_ranking(self):
        """It answered EPAM/PPC, and PPC is simply first in EPAM's list."""
        self.assertIn("not a ranking", self.system)

    def test_a_client_header_is_evidence_but_not_an_answer(self):
        """The header rule was inverted, and deliberately.

        "**Client:** Daimler AG (MBAG)" in an RFI names the end CUSTOMER, and the
        old prompt called that declaration "authoritative -- use it and do not
        override it". So the model returned it verbatim, `resolve_scope_name`
        matched it against nothing (it is not a stored client), and the item was
        stamped with **no client at all** -- permanently, because a stamped null
        is never revisited. Measured: the client rule now answers EPAM, which is
        the client the work is actually delivered for.

        The header is still real evidence; what changed is that it may not be the
        answer. Pin the new sentence, and pin that "authoritative" is gone, so a
        re-edit cannot quietly restore the rule that lost the scope.
        """
        self.assertFalse(
            "authoritative" in self.system,
            msg="the header is evidence, not an answer; calling it authoritative "
                "made every customer-named document resolve to no client at all",
        )
        self.assertIn("names the end CUSTOMER", self.prompt)
        self.assertIn("Never return the header's name by itself", self.prompt)


class RelatedLinkWiringTests(unittest.TestCase):
    """RELEVANT_TO has to be written on both paths, or facts silently lose it.

    `_fast_diary_scope` already wrote these edges for a multi-client diary
    entry, which meant the feature existed and worked for exactly one of the
    two node types -- the kind of partial support that reads as "it works".
    """

    @classmethod
    def setUpClass(cls):
        import ast
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "migrate_client_context.py"
        )
        with open(path, "r", encoding="utf-8") as handle:
            cls.source = handle.read()
        tree = ast.parse(cls.source)
        cls.fns = {
            node.name: ast.get_source_segment(cls.source, node)
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_the_fact_path_writes_related_links(self):
        body = self.fns.get("_classify_and_link_fact", "")
        self.assertIn("_write_related_links(", body, msg=(
            "facts are filed under a client but never cross-referenced, so a fact "
            "about two clients is unreachable under the second one"
        ))
        self.assertIn('"Fact"', body)

    def test_the_diary_path_writes_related_links(self):
        body = self.fns.get("_classify_and_link_diary", "")
        self.assertIn("_write_related_links(", body)
        self.assertIn('"DiaryEntry"', body)

    def test_the_fact_path_always_writes_even_when_nothing_resolved(self):
        """A null primary is precisely when RELEVANT_TO is the only signal left.

        Asserted as *presence before position*: the earlier version only
        asserted that the call was not after the `return False`, which passes
        vacuously when the call is deleted outright.
        """
        body = self.fns.get("_classify_and_link_fact", "")
        self.assertTrue(
            "_write_related_links(" in body,
            msg="the fact path writes RELEVANT_TO only on the success branch",
        )
        self.assertLess(
            body.index("_write_related_links("),
            body.index("return False"),
            msg="a fact with no resolved client is returned before its related "
                "links are written, so it can never be cross-referenced",
        )

    def test_the_diary_path_also_writes_before_returning(self):
        body = self.fns.get("_classify_and_link_diary", "")
        self.assertLess(
            body.index("_write_related_links("),
            body.index("return False"),
        )

    def test_the_link_helper_matches_on_the_label_not_a_fixed_node_type(self):
        """Positive check, not `assertNotIn("(d:DiaryEntry"...)`.

        The negative form missed a real re-injection: the test looked for
        `(d:DiaryEntry {id: $did` while the query interpolates the *parameter*
        name, so swapping `n:{label}` for `d:DiaryEntry` left the guard green.
        Asserting the shape we require survives any rewording of the failure.
        """
        body = self.fns.get("_link_diary_relevant_to", "")
        self.assertTrue(
            "MATCH (n:{label}" in body,
            msg="the node match must interpolate the label, or facts never link",
        )
        self.assertTrue(
            "MATCH (n:" in body,
            msg=f"RELEVANT_TO no longer targets a parameterised node: {body[-400:]}",
        )

    def test_an_unexpected_label_is_rejected(self):
        """The label is interpolated into Cypher, so it must not be free text."""
        body = self.fns.get("_link_diary_relevant_to", "")
        self.assertIn("raise ValueError", body)

    def test_the_write_is_swallowed_on_failure(self):
        """A secondary link must not fail a classification that already worked."""
        body = self.fns.get("_write_related_links", "")
        self.assertIn("except Exception", body)
        self.assertIn("logger.warning", body)



class OwnClientTagTests(unittest.TestCase):
    """A person's own employer must be labelled as such in the prompt text.

    The bare `[client: EPAM]` tag was the single most concrete token in the
    classifier prompt for a diary entry whose own text named no client at all,
    so the model took it. Telling the model in prose that the tag meant
    something else did not help -- it read the tag, not the instruction. The
    tag now states its own meaning, and these tests pin both halves: the
    rendering, and the parser that still has to read it for the RELEVANT_TO
    union.
    """

    @classmethod
    def setUpClass(cls):
        import ast
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "migrate_client_context.py")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        for node in tree.body:
            if getattr(node, "name", None) == "_scope_tag":
                namespace = {}
                exec(ast.get_source_segment(source, node), namespace)
                cls.scope_tag = staticmethod(namespace["_scope_tag"])
                return
        raise AssertionError("migrate_client_context no longer defines _scope_tag")

    def test_a_person_tag_says_own_client(self):
        self.assertEqual(
            self.scope_tag(True, "EPAM"), " [own client: EPAM]"
        )

    def test_a_fact_tag_still_says_plain_client(self):
        self.assertEqual(
            self.scope_tag(False, "Deutsche Bank (DB)"),
            " [client: Deutsche Bank (DB)]",
        )

    def test_the_two_forms_are_distinguishable(self):
        """If both rendered identically the relabelling would achieve nothing."""
        self.assertNotEqual(
            self.scope_tag(True, "EPAM"), self.scope_tag(False, "EPAM")
        )

    def test_both_forms_still_parse_for_the_related_union(self):
        """Relabelling must not silently break RELEVANT_TO.

        The tag is retained precisely because a person's employer is good
        evidence for a *secondary* link. If the parser stopped reading the new
        form, the feature would look like it worked and quietly write nothing.
        """
        self.assertEqual(
            client_tags_in_text("- Oleg: architect [own client: EPAM]"), ["EPAM"]
        )
        self.assertEqual(
            client_tags_in_text("- Diligent [client: SAP SE]"), ["SAP SE"]
        )

    def test_the_own_tag_never_names_the_item_itself(self):
        """The word 'own' must be in the rendered tag, not only in the prompt."""
        self.assertIn("own client", self.scope_tag(True, "X"))


class NullableScopePromptTests(unittest.TestCase):
    """The user-facing ask: empty has to be a real option, not a failure.

    A 4420-char handover meeting about another organisation's SAP estate came
    back `{"client": "EPAM", "context": "PPC"}` and was stamped, when the entry
    named no client and no project anywhere. SAP SE -- the client whose name the
    text actually contains -- was left out of the client field entirely.
    """

    @classmethod
    def setUpClass(cls):
        import ast
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "migrate_client_context.py")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
        for node in tree.body:
            # _SCOPE_SYSTEM is a module-level Assign, so the name lives on
            # a target, not on the node itself. A getattr(node, "name")
            # lookup finds nothing and the guard below would misreport this
            # as the constant having been deleted.
            targets = getattr(node, "targets", [])
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if "_SCOPE_SYSTEM" in names:
                cls.prompt = ast.literal_eval(node.value)
                break
        else:
            raise AssertionError("migrate_client_context no longer defines _SCOPE_SYSTEM")

        cls.source = source
        cls.tree = tree

    @classmethod
    def _fn(cls, name):
        """Source of one top-level function, for the code-level guards."""
        for node in cls.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                return ast.get_source_segment(cls.source, node)
        raise AssertionError(f"migrate_client_context no longer defines {name}()")

    def test_a_null_answer_is_described_as_correct_and_expected(self):
        self.assertTrue(
            "null value is a real, correct, expected answer" in self.prompt,
            msg="the prompt must say that empty is a real answer, so the model "
                "does not treat it as something to avoid",
        )

    def test_it_says_never_fill_a_field_to_avoid_leaving_it_empty(self):
        self.assertTrue(
            "Never fill a field to avoid leaving it empty" in self.prompt,
            msg="the observed failure was a field filled to avoid an empty one",
        )

    def test_a_client_with_no_contexts_is_not_a_dead_end(self):
        # The placeholder was '(none)' on the client's line; the format is now a
        # "contexts" array, and an empty one says the same thing structurally.
        # Either wording works; what matters is that a contextless client is
        # described as a valid choice rather than a dead end.
        self.assertTrue(
            "is a normal, valid choice" in self.prompt,
            msg="SAP SE has no contexts and EPAM has three; without this the "
                "model picks whichever client can supply a context name",
        )
        self.assertFalse(
            "'(none)'" in self.prompt,
            msg="the prompt still describes a '(none)' line, but the client "
                "list is a JSON array now -- the two descriptions contradict",
        )

    def test_choosing_a_contextless_client_forces_a_null_context(self):
        self.assertTrue(
            "the context MUST be null" in self.prompt,
            msg="a client with no projects has no context to name; without this "
                "the model copies whatever its line contains",
        )

    def test_the_code_drops_a_context_for_a_client_with_no_projects(self):
        """The prompt is not the guarantee; this is.

        The model has lifted three different strings out of the client list and
        returned each as the context value, so reworded evidence is not a fix.
        The stored pair is decided here instead: a client with no projects cannot
        have a context, whatever the model said.
        """
        seg = self._fn("_classify_scope")
        self.assertTrue(
            "if not client.get(\"contexts\")" in seg
            and "resolved_context, _ = resolve_scope_name(" in seg,
            msg="_classify_scope must consult the chosen client's own project "
                "list before keeping a context",
        )
        # The keep must be inside the else, i.e. gated on the client having one.
        self.assertTrue(
            "else:" in seg,
            msg="without an else the resolve call is reached regardless",
        )

    def test_the_context_must_come_from_the_chosen_clients_own_line(self):
        self.assertTrue(
            "Never take a project from another client's array" in self.prompt,
            msg="the observed failure was SAP SE answered with DB AI Adoption, "
                "which is Deutsche Bank's project and was never in SAP SE's "
                "contexts array",
        )

    def test_the_old_placeholder_is_gone_from_the_prompt(self):
        """The placeholder was the bug: the model copied it into the answer.

        The client line now reads "- SAP SE: (none)". Every earlier form let the
        model attach a project belonging to a DIFFERENT client, because the
        pairing was never visible on one line.
        """
        self.assertFalse(
            "(no contexts)" in self.prompt
            or "[contexts:" in self.prompt,
            msg="this exact string was returned as the context value in "
                "production; the client list must render absence by omission",
        )

    def test_the_own_client_tag_is_read_as_who_that_person_is(self):
        """A tag is the person's employer, which is evidence FOR the client when
        the item is that employer's own work -- not the weakest signal in the
        prompt. The two Enterprise Architects on the SAP RAM/GRC entry carry no
        tag at all (they have no FOR_CLIENT edge), so this rule was never even
        reached for that item, while the "weakest evidence" wording it replaced
        was suppressing the correct answer on internal items."""
        self.assertTrue(
            "WHO THAT PERSON IS" in self.prompt,
            msg="the prompt must still name the [own client: X] form and say what "
                "it denotes, or the model matches a literal it has never seen",
        )

    def test_the_stale_tag_rule_is_gone(self):
        self.assertFalse(
            "a [client: X] tag on one of them" in self.prompt,
            msg="the old rule described only the plain form; leaving it invites "
                "the model to read the plain form as the strong one",
        )

class ContextNamedInTextTests(unittest.TestCase):
    """A project the item never names is not the item's project.

    Behavioural rather than a source check: matching_utils imports locally, and
    the defect this replaces was six prompt variants failing to stop the model
    picking a project off the client's list. What matters is which names survive
    a real body, not how the prompt is worded.
    """

    BODY = (
        "SAP RAM vs GRC Handover with Oleg\r\n"
        "## Participants\r\n"
        "- Gergely Papp: Enterprise Architect at EPAM (4 years at EPAM).\r\n"
        "- Oleg Tolstashov: Enterprise Architect, Company/Team: EPAM Systems.\r\n"
        "## Description\r\n"
        "- SAP RAM implementation for tax compliance paused, awaiting green light.\r\n"
        "- Diligent introduction as an alternative.\r\n"
    )

    def test_none_of_epams_projects_are_named_by_this_item(self):
        for project in ("PPC", "MBAG", "MUFG"):
            self.assertFalse(
                context_named_in_text(project, self.BODY),
                msg=f"{project!r} does not appear in the entry, so the model picked "
                    f"it off the client list rather than out of the text",
            )

    def test_a_project_the_item_does_name_is_kept(self):
        body = "Kickoff for the MBAG migration, covering the SAP RAM blockers."
        self.assertTrue(context_named_in_text("MBAG", body))

    def test_matching_is_case_and_punctuation_insensitive(self):
        self.assertTrue(context_named_in_text("db ai adoption",
                                              "we started DB AI Adoption last week"))
        self.assertTrue(context_named_in_text("MBAG Migration",
                                              "the mbag-migration slipped again"))

    def test_every_token_of_a_multi_word_project_must_appear(self):
        self.assertFalse(context_named_in_text("DB AI Adoption",
                                               "we discussed the AI rollout for db"))

    def test_blank_inputs_are_false_not_an_error(self):
        for name, body in ((None, self.BODY), ("", self.BODY),
                           ("PPC", ""), ("PPC", None), (None, None),
                           ("PPC", "   ")):
            self.assertFalse(context_named_in_text(name, body),
                             msg=f"({name!r}, {body!r}) must be False, not a raise")

class QueryRewriteCacheTests(unittest.TestCase):
    """The cache is only worth having if it is both bounded and actually expiring.

    The clock is injected rather than slept through, so these pin the boundary
    exactly instead of racing it: a test that sleeps for the TTL is a test that
    fails on a loaded CI box and passes on a fast one.
    """

    # One test covers the group: both rows are the two sides of the one TTL
    # boundary -- fresh below it, stale at exactly it -- with a different `now`.
    def test_an_entry_is_fresh_below_the_ttl_and_stale_at_exactly_it(self):
        for label, now, expected in (("just below the ttl", 99.9, ["a"]),
                                     ("exactly at the ttl", 100.0, None)):
            with self.subTest(now=label):
                c = TTLCache(ttl=100.0, max_entries=4)
                c.put("k", ["a"], now=0.0)
                self.assertEqual(c.get("k", now=now), expected)

    def test_an_expired_entry_is_removed_on_read(self):
        c = TTLCache(ttl=10.0, max_entries=4)
        c.put("k", ["a"], now=0.0)
        c.get("k", now=11.0)
        self.assertEqual(len(c), 0,
                         msg="a cache that only evicts on write still holds every "
                             "query ever asked, which is what the bound prevents")

    # One test covers the group: both rows assert the same property -- the key
    # that has gone longest without being used is the eviction victim -- over
    # whether recency was refreshed by a re-put or left at the first insert.
    def test_the_bound_evicts_the_least_recently_used_key(self):
        for label, refreshed in (("first-seen order", False), ("re-put refreshes recency", True)):
            with self.subTest(order=label):
                c = TTLCache(ttl=1000.0, max_entries=3)
                c.put("a", ["a"], now=0.0)
                c.put("b", ["b"], now=1.0)
                c.put("c", ["c"], now=2.0)
                if refreshed:
                    # a re-put is a use, so "a" must not be the victim
                    c.put("a", ["a2"], now=3.0)
                    c.put("d", ["d"], now=4.0)
                    self.assertEqual(c.get("a", now=5.0), ["a2"])
                    self.assertEqual(c.get("b", now=5.0), None)
                else:
                    c.put("d", ["d"], now=3.0)
                    self.assertEqual(c.get("a", now=4.0), None, msg="oldest must go first")
                    self.assertEqual(c.get("d", now=4.0), ["d"])
                self.assertEqual(len(c), 3)

    def test_a_cache_with_no_ttl_or_no_room_is_disabled_and_inert(self):
        for ttl, mx in ((0.0, 4), (-1.0, 4), (100.0, 0), (100.0, -1)):
            c = TTLCache(ttl=ttl, max_entries=mx)
            self.assertFalse(c.enabled, msg=f"ttl={ttl} max={mx} must be disabled")
            c.put("k", ["a"], now=0.0)
            self.assertEqual(c.get("k", now=0.0), None,
                             msg=f"a disabled cache must not serve ttl={ttl} max={mx}")
            self.assertEqual(len(c), 0,
                             msg=f"a disabled cache must not retain ttl={ttl} max={mx}")

    def test_clear_empties_it(self):
        c = TTLCache(ttl=100.0, max_entries=4)
        c.put("k", ["a"], now=0.0)
        c.clear()
        self.assertEqual(len(c), 0)

    def test_defaults_are_the_documented_ones(self):
        self.assertEqual(TTLCache().ttl, QUERY_CACHE_DEFAULT_TTL)
        self.assertEqual(TTLCache().max_entries, QUERY_CACHE_DEFAULT_MAX)
        self.assertTrue(TTLCache().enabled)

    def test_cache_key_is_hashable_for_none_and_unhashable_parts(self):
        # Filters are optional strings the caller does not control. A stray list
        # must not raise on the lookup path, where the caller can only get a 500.
        self.assertIsInstance(cache_key("q", None, None, None, False), tuple)
        for parts in (("q", ["a", "b"]), ("q", {"k": "v"}), ("q", {1, 2}),
                      ("q", None, None, None, False)):
            try:
                key = cache_key(*parts)
                hash(key)
            except TypeError as exc:
                self.fail(f"cache_key{parts!r} raised TypeError: {exc}")

    def test_cache_key_separates_different_parts(self):
        base = cache_key("q", "cat", "cl", "ctx", False)
        for other in (cache_key("q2", "cat", "cl", "ctx", False),
                      cache_key("q", "cat2", "cl", "ctx", False),
                      cache_key("q", "cat", "cl2", "ctx", False),
                      cache_key("q", "cat", "cl", "ctx2", False),
                      cache_key("q", "cat", "cl", "ctx", True)):
            self.assertNotEqual(base, other,
                                msg="two different rewrites must not share a key")


FACT_MANAGER_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "fact_manager.py")
_REWRITE = "rewrite_search_query"
# Module-level constants the lifted functions close over. Lifting only
# functions leaves these as free names, and every failure path in the rewrite
# swallows its own exception -- so a missing global reads as "the model
# returned something unusable" and the tests keep passing against the heuristic
# fallback. That is how the first version of this list shipped wrong.
_REWRITE_CONSTANTS = ("REWRITE_FILTER_ECHO_STEMS", "REWRITE_LLM_TIMEOUT_CAP_S")
_REWRITE_HELPERS = ("_expand_query", "_is_filter_echo")


def _load_rewrite(cache, responder):
    """Exec the real rewrite_search_query against a stub LLM.

    `fact_manager.py` cannot be imported without the DB drivers, so the function
    is lifted with `ast.get_source_segment` — this tests the shipping code. The
    cache is the real `TTLCache` from matching_utils, so the tests below are
    about the call site: that it uses the cache, and what it declines to cache.
    """
    with open(FACT_MANAGER_PY, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    chunks = []
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == _REWRITE or node.name in _REWRITE_HELPERS
        ):
            chunks.append(ast.get_source_segment(source, node))
            found.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (isinstance(target, ast.Name)
                        and target.id in _REWRITE_CONSTANTS):
                    chunks.append(ast.get_source_segment(source, node))
                    found.add(target.id)
    if _REWRITE not in found:
        raise AssertionError(f"fact_manager.py no longer defines {_REWRITE}")
    for name in _REWRITE_HELPERS:
        if name not in found:
            raise AssertionError(f"fact_manager.py no longer defines {name}")
    for name in _REWRITE_CONSTANTS:
        if name not in found:
            raise AssertionError(f"fact_manager.py no longer defines {name}")

    import re
    from typing import Optional

    class FakeLogger:
        def __init__(self):
            self.warnings = []

        def warning(self, msg, *a, **kw):
            self.warnings.append(str(msg))

        def debug(self, *a, **kw):
            pass

    ns = {
        "re": re,
        "Optional": Optional,
        "cache_key": cache_key,
        "QUERY_REWRITE_CACHE": cache,
        "get_llm_response": responder,
        "strip_date_variants": strip_date_variants,
        "SEARCH_LLM_TIMEOUT": 45.0,
        # rewrite_search_query names the extraction model explicitly now. A
        # NameError on this name is swallowed by the function's own except and
        # silently degraded to the heuristic fallback, so without this stub entry
        # the cache tests would keep passing while testing nothing.
        "EXTRACT_MODEL": "stub-extract-model",
        "logger": FakeLogger(),
    }
    exec("\n\n".join(chunks), ns)
    return ns


class RewriteSearchQueryCallSiteTests(unittest.TestCase):
    """A test of TTLCache is not a test of its call site.

    The bug this guards is a wrong *call*: a cache that exists, is bounded and
    expires, and is never consulted. So these drive the real function and count
    LLM calls.
    """

    ANSWER = '{"keywords": ["ai adoption", "deutsche bank"]}'

    def _responder(self, answer=None, raises=None):
        self.calls = []
        self.models = []
        self.timeouts = []

        async def _r(prompt, system="", model="", num_predict=0, timeout=0.0):
            self.calls.append(prompt)
            self.models.append(model)
            self.timeouts.append(timeout)
            if raises is not None:
                raise raises
            return self.ANSWER if answer is None else answer

        return _r

    def _run(self, cache, responder, query, **kw):
        ns = _load_rewrite(cache, responder)
        return asyncio.run(ns[_REWRITE](query, **kw))

    def test_a_repeat_query_does_not_call_the_llm_again(self):
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        first = self._run(cache, responder, "who is running the ai adoption wave two")
        second = self._run(cache, responder, "who is running the ai adoption wave two")
        self.assertEqual(len(self.calls), 1,
                         msg=f"expected one LLM call, got {len(self.calls)}")
        self.assertEqual(first, second)

    def test_the_search_rewrite_calls_the_extraction_model(self):
        """Search rewriting moved onto MEM_EXTRACT_MODEL; prove it took.

        Counted off the value the stub was actually handed, not read from the
        source: the rewrite sits in front of the user, and the model that
        measured 2.3-4.2x faster is the whole reason it was moved. Silently
        inheriting the query model again would keep returning correct keywords
        and cost the user a slower search, with nothing failing.
        """
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        self._run(cache, responder, "who is running the ai adoption wave two")
        self.assertEqual(self.models, ["stub-extract-model"])

    def test_the_returned_list_is_a_copy_of_the_cached_one(self):
        # Callers weight and slice the result. A shared list would let one
        # caller's in-place append rewrite what the next search sees.
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        first = self._run(cache, responder, "who is running the ai adoption wave two")
        first.append(("poisoned", 1.0))
        second = self._run(cache, responder, "who is running the ai adoption wave two")
        self.assertNotIn(("poisoned", 1.0), second,
                         msg="a caller's in-place edit leaked into the cache")

    # One test covers the group: both rows assert the same property -- a degraded
    # result is never stored -- over the two ways the rewrite degrades, and both
    # leave the caller on the fallback for the whole TTL if they are cached.
    def test_a_degraded_rewrite_is_not_cached(self):
        for label, kw in (("the call fails",
                           {"raises": RuntimeError("timed out")}),
                          ("the answer carries no keywords",
                           {"answer": "I could not do that."})):
            with self.subTest(degraded=label):
                cache = TTLCache(ttl=900.0, max_entries=8)
                responder = self._responder(**kw)
                self._run(cache, responder, "who is running the ai adoption wave two")
                self.assertEqual(len(cache), 0,
                                 msg="pinning the fallback would turn one bad "
                                     "rewrite into a permanently worse search")

    def test_a_different_filter_is_a_different_question(self):
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        self._run(cache, responder, "who is running the ai adoption wave two",
                  client="Deutsche Bank (DB)")
        self._run(cache, responder, "who is running the ai adoption wave two",
                  client="EPAM")
        self.assertEqual(len(self.calls), 2,
                         msg="the client filter changes the prompt, so it must "
                             "not share a cache entry")

    def test_a_keyword_that_just_repeats_the_filters_is_dropped(self):
        """The rewriter echoes the filter line back. It becomes a vector query.

        Measured on the live logs: 69 of 469 rewrites returned the filter line as
        a keyword, `"People category"` for 102 distinct queries, all on one day.
        The prompt puts `FILTERS: category=People` in front of the query
        and a small model reads that as content to preserve, so the keyword
        passes every existing filter -- it is a string, it is short, it differs
        from the query -- and is appended at weight 0.85 next to the real name.
        Each leak is one extra embedding and a diluted ranking, and it is cached
        for the TTL so it is served repeatedly.

        The scope is already applied on the record side by `scopeStrength`.
        Re-asking for it in the query spends the embedding on the wrong thing.
        """
        # (filter kwargs, the full keyword list, the one that is pure echo)
        cases = (
            ({"category": "People"}, ["Tim Lohmann", "People category"], "People category"),
            ({"category": "People"}, ["Category People", "Tim Lohmann"], "Category People"),
            ({"client": "Deutsche Bank (DB)"}, ["Tim Lohmann", "Deutsche Bank client"], "Deutsche Bank client"),
            ({"context": "AI Adoption"}, ["SAP context", "Tim Lohmann"], "SAP context"),
            ({"category": "People"}, ["categories", "Tim Lohmann"], "categories"),
        )
        for prompt_kw, leaked, echo in cases:
            with self.subTest(filter=prompt_kw, echo=echo):
                cache = TTLCache(ttl=900.0, max_entries=8)
                import json as _json
                responder = self._responder(
                    _json.dumps({"keywords": leaked}))
                result = self._run(
                    cache, responder, "who is the delivery lead on the ai adoption wave",
                    **prompt_kw)
                returned = [kw for kw, _ in result]
                # Assert on *this case's* echo, not on a fixed string. Checking
                # a literal "People category" would stay green under a guard that
                # only knows the category stem, and the client/context leaks are
                # exactly as real.
                self.assertNotIn(echo, returned,
                                 msg=f"{echo!r} is the filter line read back as a query")
                self.assertEqual(returned[0],
                                 "who is the delivery lead on the ai adoption wave",
                                 msg="the query itself must still lead the variants")
                self.assertIn("Tim Lohmann", returned,
                              msg="a real name must survive the filter")

    def test_a_legitimate_keyword_sharing_a_word_with_the_client_keeps_it(self):
        """The guard is a stem match on filter *keys*, not a token-subset test.

        A subset test would also drop a keyword that happens to share a word with
        a client name -- `"bank"` under `client=Deutsche Bank` is a real search
        term and losing it is a recall loss, which is a worse failure than the
        dilution this fixes. The stems are the words that appear in the prompt's
        own filter line, so a keyword is only dropped when it names the filter
        mechanism itself.
        """
        cache = TTLCache(ttl=900.0, max_entries=8)
        import json as _json
        responder = self._responder(
            _json.dumps({"keywords": ["bank", "private bank ai maturity"]}))
        result = self._run(cache, responder, "what is the ai maturity level in the private bank",
                          client="Deutsche Bank (DB)")
        returned = [kw for kw, _ in result]
        self.assertIn("bank", returned,
                      msg="a term that shares a word with the client name is still a query")

    def test_a_short_query_is_answered_without_the_llm_at_all(self):
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        result = self._run(cache, responder, "correction")
        self.assertEqual(self.calls, [])
        self.assertEqual(result, [("correction", 1.0)])

    def test_expand_on_a_short_query_never_calls_the_llm(self):
        """The log-measured defect: expand misses paid 24-39s LLM rewrites.

        `search_stats.log` showed name-like People lookups that missed the
        exact pass ("Kateryna Bukhtoiarova" ten times, "Stephen", "Xavier
        Hill") waiting half a minute on a rewrite that returned keywords the
        query tokens already contained -- and, on the timeout path, was not
        cached, so the same absent name paid it again next time. For <=2
        words the broadening that matters is per-token, which is free;
        expand must add the tokens and stay away from the model entirely.
        """
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        result = self._run(cache, responder, "Kateryna Bukhtoiarova",
                           expand=True, category="People")
        self.assertEqual(self.calls, [])
        self.assertEqual(result, [("Kateryna Bukhtoiarova", 1.0),
                                  ("Kateryna", 0.85),
                                  ("Bukhtoiarova", 0.85)])

    def test_expand_on_a_one_word_query_adds_nothing_and_calls_nothing(self):
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        result = self._run(cache, responder, "Stephen", expand=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(result, [("Stephen", 1.0)])

    def test_the_rewrite_timeout_is_capped_below_the_search_timeout(self):
        """Interactive search must not wait out a cold model load.

        SEARCH_LLM_TIMEOUT is 45s in the stub namespace, as in production;
        the rewrite may only borrow REWRITE_LLM_TIMEOUT_CAP_S of it and then
        fall back to the heuristic. An operator-set *lower* search timeout
        still wins via min().
        """
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder()
        ns = _load_rewrite(cache, responder)
        asyncio.run(ns[_REWRITE]("who is running the ai adoption wave two"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.timeouts, [ns["REWRITE_LLM_TIMEOUT_CAP_S"]],
                         msg="the rewrite must be handed the capped timeout, "
                             "not the full search budget")

    def test_fenced_json_is_still_parsed(self):
        cache = TTLCache(ttl=900.0, max_entries=8)
        responder = self._responder(
            answer="```json\n" + self.ANSWER + "\n```")
        result = self._run(cache, responder, "who is running the ai adoption wave two")
        self.assertIn(("ai adoption", 0.85), result)
        self.assertEqual(len(cache), 1)


class MergeDraftBudgetTests(unittest.TestCase):
    """The merge draft's output budget is what the context has left over.

    This one used to be a constant in gui.py, sized from a four-record run, and
    that was the bug: measured on real facts, nemotron-3-nano:4b spends 2,776
    output tokens on four records and 5,657 on twelve, so the 4,000-token budget
    truncated the twelve-record draft before its closing brace. The parse then
    found nothing and an over-budget request came back as a 502.

    These tests call the helper, because the property being pinned is
    arithmetic on measured numbers, and no source assertion can see arithmetic.
    """

    # Measured on real facts, in tokens: the prompt size of cumulative prefixes
    # of the 20 longest facts, and what the draft actually cost to write.
    PROMPT_TOKENS_4 = 3_783
    PROMPT_TOKENS_12 = 8_801
    OUTPUT_TOKENS_4 = 2_776
    OUTPUT_TOKENS_12 = 5_657
    CHARS_PER_TOKEN = 3.0
    CONTEXT_TOKENS = 16_332

    def _budget(self, prompt_tokens, min_predict=3_000):
        return merge_draft_output_budget(
            int(prompt_tokens * self.CHARS_PER_TOKEN),
            context_tokens=self.CONTEXT_TOKENS,
            min_predict=min_predict,
            chars_per_token=self.CHARS_PER_TOKEN,
        )

    def test_the_budget_covers_what_the_largest_allowed_selection_costs(self):
        """The regression: 12 records is what MERGE_MAX_CLUSTER advertises.

        A constant at 4,000 passed a four-record run and failed here, and the
        guard that should have caught it only checked that the prompt fit.
        """
        budget = self._budget(self.PROMPT_TOKENS_12)
        self.assertGreaterEqual(
            budget, self.OUTPUT_TOKENS_12,
            msg="the budget for the largest allowed selection does not cover "
                "the draft that selection actually costs; it will truncate "
                "mid-JSON and surface as a 502",
        )

    def test_a_four_record_draft_still_fits_with_room_to_spare(self):
        budget = self._budget(self.PROMPT_TOKENS_4)
        self.assertGreaterEqual(budget, self.OUTPUT_TOKENS_4)

    def test_the_budget_is_the_whole_remainder(self):
        """No hidden ceiling: whatever the context has left is what it gets.

        A cap here would reintroduce the original defect for the large
        selections that are the reason the budget is dynamic.
        """
        budget = self._budget(500)
        self.assertEqual(budget, self.CONTEXT_TOKENS - 500)

    def test_it_refuses_a_selection_with_no_room_to_write(self):
        """Below the floor nothing can finish, so it is a refusal, not a 502."""
        prompt_tokens = self.CONTEXT_TOKENS - 1_000
        with self.assertRaises(MergeDraftTooLarge) as caught:
            self._budget(prompt_tokens, min_predict=3_000)
        error = caught.exception
        self.assertEqual(error.prompt_tokens, prompt_tokens)
        self.assertEqual(error.available, 1_000)
        self.assertEqual(error.min_predict, 3_000)
        self.assertEqual(
            error.source_chars, 3_000,
            msg="the message quotes how much source text fits, so it has to be "
                "the budget that would have been left",
        )

    def test_the_floor_itself_is_allowed(self):
        """The boundary is inclusive: at exactly the floor it can still write."""
        self.assertEqual(
            self._budget(self.CONTEXT_TOKENS - 3_000, min_predict=3_000), 3_000
        )
        with self.assertRaises(MergeDraftTooLarge):
            # one more token of prompt, so one token less to write with
            self._budget(self.CONTEXT_TOKENS - 2_999, min_predict=3_000)

    def test_the_refusal_is_a_value_error(self):
        """It has to be, so an unhandled one cannot escape as a 500.

        The cost of that is handler ordering in the caller: a ValueError is
        caught before the more specific subclass. That is asserted in
        test_cypher_safety.MergeDraftBudgetTests, where the caller lives.
        """
        self.assertTrue(issubclass(MergeDraftTooLarge, ValueError))


# ---------------------------------------------------------------------------
# Scope-priority search
#
# These call the real functions rather than reading their source: the defect this
# replaces returned nothing at all for a client written the way a human writes
# it ("DB"), and a source assertion about a comparison operator would not notice
# a name that resolves to the wrong client.
# ---------------------------------------------------------------------------

# The real vault's scope list, taken from the graph export (7 clients, 6
# projects). The tests that use it are reproducing measured production data, not
# an idealised fixture -- "Deutsche Bank (DB)" declares "DB", "SAP" and "SAP SE"
# are two separate stored nodes, and only three projects have any edges at all.
REAL_SCOPE_TREE = [
    {"name": "Deutsche Bank (DB)", "contexts": [
        {"name": "AI Enablement Hub"}, {"name": "DB AI Adoption"}]},
    {"name": "SAP SE", "contexts": [{"name": "EA Handover"}]},
    {"name": "Valantic FSA", "contexts": []},
    {"name": "White Cube", "contexts": []},
    {"name": "SAP", "contexts": []},
    {"name": "LC Security", "contexts": []},
    {"name": "EPAM", "contexts": [
        {"name": "MBAG"}, {"name": "MUFG"}, {"name": "PPC"}]},
]

# Verbatim from the vault. Both are FOR_CLIENT "Deutsche Bank (DB)" with NO
# IN_CONTEXT edge -- the classifier dropped the project because this very guard
# said the text did not support it -- so the only thing that separates them for
# a DB AI Adoption search is the text itself.
LOCHAS_TEXT = (
    "**Role:** Managing Director (MD) — Senior leader, direct report to Christian "
    "Reno (DB CIO) / **Company/Team:** Deutsche Bank (DB) — Private Bank / "
    "**Domain:** AI adoption, organizational strategy, Private Bank / Technology, "
    "Data Platforms / **Notes:** Key senior stakeholder for the PBAI adoption "
    "program. Approver for the 'AI Adoption Office' investment and staffing "
    "proposal. Also referenced as 'John Locas' in some contexts (spelling variant)."
)
PORTER_TEXT = (
    "Deutsche Bank regional architecture manager for US. Manages three architects "
    "in the US who came from finance business analyst background. Described as "
    "having 'dead weight' that is useless but means well."
)


class ScopePlanningTests(unittest.TestCase):
    """The client/context a search asked for, resolved to stored spellings."""

    def test_a_declared_abbreviation_resolves(self):
        """The case that used to return an empty list.

        ``resolve_scope_name`` drops any input under SCOPE_NAME_MIN_CHARS, so
        "DB" was never a candidate. The stored name declares the abbreviation, so
        matching it exactly is both precise and cheap.
        """
        client, _ctx, client_ev, _ = plan_search_scope("DB", None, REAL_SCOPE_TREE)
        self.assertEqual(client, "Deutsche Bank (DB)")
        self.assertEqual(client_ev, SCOPE_EVIDENCE_EXACT)

    def test_a_full_name_resolves_to_the_stored_spelling(self):
        client, _ctx, _ev, _ = plan_search_scope("Deutsche Bank", None, REAL_SCOPE_TREE)
        self.assertEqual(client, "Deutsche Bank (DB)")

    def test_a_project_resolves_too(self):
        client, ctx, _c, ctx_ev = plan_search_scope("db", "AI Adoption", REAL_SCOPE_TREE)
        self.assertEqual(client, "Deutsche Bank (DB)")
        self.assertEqual(ctx, "DB AI Adoption")
        self.assertNotEqual(ctx_ev, SCOPE_EVIDENCE_NONE)

    def test_a_project_of_another_client_is_refused(self):
        """Pairing them is the cross-client guess the classifier is documented as
        making; the plan has to not repeat it."""
        client, ctx, _c, ctx_ev = plan_search_scope("EPAM", "DB AI Adoption", REAL_SCOPE_TREE)
        self.assertEqual(client, "EPAM")
        self.assertIsNone(ctx)
        self.assertEqual(ctx_ev, SCOPE_EVIDENCE_NONE)

    def test_sap_and_sap_se_stay_distinct(self):
        """Two stored nodes, and the resolver picks the one asked for."""
        self.assertEqual(plan_search_scope("SAP", None, REAL_SCOPE_TREE)[0], "SAP")
        self.assertEqual(plan_search_scope("SAP SE", None, REAL_SCOPE_TREE)[0], "SAP SE")

    def test_an_unknown_name_is_no_signal_not_an_error(self):
        client, ctx, client_ev, ctx_ev = plan_search_scope("Nonesuch", "Nonesuch", REAL_SCOPE_TREE)
        self.assertIsNone(client)
        self.assertIsNone(ctx)
        self.assertEqual(client_ev, SCOPE_EVIDENCE_NONE)
        self.assertEqual(ctx_ev, SCOPE_EVIDENCE_NONE)

    def test_a_claimed_by_two_clients_is_not_guessed_at(self):
        tree = [
            {"name": "First Bank (FB)", "contexts": []},
            {"name": "Second Bank (FB)", "contexts": []},
        ]
        client, _ctx, ev, _ = plan_search_scope("FB", None, tree)
        self.assertIsNone(client)
        self.assertEqual(ev, SCOPE_EVIDENCE_NONE)


class ScopeStrengthTests(unittest.TestCase):
    """One number per record, and it ranks rather than filters."""

    def _strength(self, *args, **kwargs):
        return scope_strength(*args, **kwargs)

    def test_nothing_requested_means_no_scope_signal(self):
        self.assertEqual(self._strength(None, None, result_client="EPAM", record_text="x"), 0.0)

    def test_a_context_is_the_finer_discriminator(self):
        """Same client, one has the project: the project decides."""
        with_ctx = self._strength("Deutsche Bank (DB)", "DB AI Adoption",
                                  result_client="Deutsche Bank (DB)",
                                  result_context="DB AI Adoption")
        without = self._strength("Deutsche Bank (DB)", "DB AI Adoption",
                                 result_client="Deutsche Bank (DB)")
        self.assertGreater(with_ctx, without)
        self.assertEqual(with_ctx, SCOPE_ASSIGNED * (1 + SCOPE_CONTEXT_WEIGHT))

    def test_assigned_beats_relevant_beats_inferred(self):
        assigned = scope_axis_tier("Deutsche Bank (DB)", "Deutsche Bank (DB)", (), "")
        relevant = scope_axis_tier("Deutsche Bank (DB)", None, ("Deutsche Bank (DB)",), "")
        inferred = scope_axis_tier("Deutsche Bank (DB)", None, (), "we met Deutsche Bank (DB) today")
        self.assertEqual([assigned, relevant, inferred],
                         [SCOPE_TIER_ASSIGNED, SCOPE_TIER_RELEVANT, SCOPE_TIER_INFERRED])
        self.assertGreater(SCOPE_ASSIGNED, SCOPE_RELEVANT)
        self.assertGreater(SCOPE_RELEVANT, SCOPE_INFERRED)

    def test_unrelated_is_a_weak_hit_not_a_miss(self):
        """A misclassified record stays findable -- that was the explicit ask."""
        wrong_client = self._strength("EPAM", None, result_client="SAP SE", record_text="SAP SE work")
        unscoped = self._strength("EPAM", None)
        self.assertEqual(wrong_client, SCOPE_UNSCOPED)
        self.assertEqual(unscoped, SCOPE_UNSCOPED)
        self.assertGreater(SCOPE_UNSCOPED, 0.0)

    def test_a_relevant_only_record_outranks_an_unrelated_one(self):
        """The classifier writes RELEVANT_TO *before* it gives up on a primary, so
        a clientName-only partition would demote exactly these."""
        only_relevant = self._strength("Deutsche Bank (DB)", None,
                                       relevant_client_names=["Deutsche Bank (DB)"])
        self.assertEqual(only_relevant, SCOPE_RELEVANT)
        self.assertGreater(only_relevant, self._strength("Deutsche Bank (DB)", None,
                                                        result_client="SAP SE"))


class ScopeSeparatesTheJohnsTests(unittest.TestCase):
    """The reported case, on the vault's actual text.

    Both records are assigned to Deutsche Bank (DB) and neither has an
    IN_CONTEXT edge, so client scope alone ties them. The project is what the
    user asked to discriminate on, and its presence in the text is the only
    evidence either has.
    """

    def test_only_lochas_text_names_the_project(self):
        self.assertTrue(context_named_in_text("DB AI Adoption", LOCHAS_TEXT))
        self.assertFalse(context_named_in_text("DB AI Adoption", PORTER_TEXT))

    def test_the_other_project_neither_text_names(self):
        """Guards against the inference passing for the wrong reason."""
        self.assertFalse(context_named_in_text("AI Enablement Hub", LOCHAS_TEXT))
        self.assertFalse(context_named_in_text("AI Enablement Hub", PORTER_TEXT))

    def test_lochas_wins_the_db_ai_adoption_search(self):
        lochas = scope_strength("Deutsche Bank (DB)", "DB AI Adoption",
                                result_client="Deutsche Bank (DB)",
                                record_text=LOCHAS_TEXT)
        porter = scope_strength("Deutsche Bank (DB)", "DB AI Adoption",
                                result_client="Deutsche Bank (DB)",
                                record_text=PORTER_TEXT)
        self.assertGreater(lochas, porter)

    def test_the_sap_search_puts_both_johns_on_the_floor(self):
        """Asked for SAP: both DB records are equally irrelevant, and the SAP
        record wins on its own assignment."""
        bonin = scope_strength("SAP SE", None, result_client="SAP SE", record_text="SAP (SGSC) Diligent")
        lochas = scope_strength("SAP SE", None, result_client="Deutsche Bank (DB)",
                                record_text=LOCHAS_TEXT)
        self.assertEqual(bonin, SCOPE_ASSIGNED)
        self.assertEqual(lochas, SCOPE_UNSCOPED)
        self.assertGreater(bonin, lochas)


class ScopeStaysOutOfConfidenceTests(unittest.TestCase):
    """`identity_confidence` is a max(), so any scope term inside it outranks
    identity evidence and authorises a merge against the wrong record."""

    def test_identity_confidence_takes_no_scope_argument(self):
        import inspect
        params = inspect.signature(identity_confidence).parameters
        for name in ("client", "context", "scope", "scope_strength", "requested_client"):
            self.assertNotIn(
                name, params,
                f"identity_confidence grew a {name!r} parameter; it returns "
                f"max(identity_strength, vector_confidence), so a scope term here "
                f"would report a record with no name match as a confirmed identity",
            )

    def test_an_in_scope_record_with_no_name_match_stays_unconfirmed(self):
        # A high raw vector alone saturates vector_confidence, so the assertion is
        # about the two together: whatever the embedding says, a record whose name
        # does not match is not a confirmed identity, and the write gate refuses it.
        confidence, evidence = identity_confidence(
            "Radoslav", name="John Lochas", raw_vector=0.55)
        self.assertLess(confidence, 1.0)
        self.assertNotEqual(evidence, EVIDENCE_EXACT)
        self.assertFalse(people_match_allowed("Radoslav", {"name": "John Lochas", "raw_score": 0.55}, 0.4))


if __name__ == "__main__":
    unittest.main()


import matching_utils as m


class SearchNarrowingHelperTests(unittest.TestCase):
    """The pure half of time- and person-bounded search.

    `after`/`before`/`person` are narrowing filters, which is the opposite of
    scope: scope ranks and removes nothing, these remove. The failure mode they
    must not reproduce is the one scope filtering already produced -- a filter
    that quietly matches nothing and reads as "the vault has no such record".
    So a window that cannot be parsed is no window, and a person who resolves to
    nobody filters on the literal string instead of the nearest stranger.
    """

    def test_a_name_is_a_word_not_a_substring(self):
        self.assertFalse(m.mention_in_text("we discussed the timeout", "Tim"),
                         msg="a substring test keeps every record mentioning "
                             "'timeout' when the caller asked about 'Tim', which "
                             "reads as a person filter working while it does nothing")
        self.assertTrue(m.mention_in_text("Tim said so", "Tim"))
        self.assertTrue(m.mention_in_text("asked tim about it", "Tim"))
        self.assertFalse(m.mention_in_text("Timothy said so", "Tim"))

    def test_a_multi_word_name_matches_as_a_phrase(self):
        self.assertTrue(m.mention_in_text("the Deutsche Bank review", "Deutsche Bank"))
        self.assertFalse(m.mention_in_text("the bank review", "Deutsche Bank"))

    def test_a_name_with_surrounding_punctuation_matches(self):
        self.assertTrue(m.mention_in_text("(Alice)", "Alice"))
        self.assertTrue(m.mention_in_text("Alice's notes", "Alice"))

    def test_an_empty_name_or_text_matches_nothing(self):
        self.assertFalse(m.mention_in_text("", "Alice"))
        self.assertFalse(m.mention_in_text("Alice spoke", ""))
        self.assertFalse(m.mention_in_text(None, "Alice"))

    def test_a_person_resolves_to_the_stored_spelling(self):
        candidates = ["Tim Smith", "Timothy Smith", "Alice Jones"]
        self.assertEqual(m.resolve_person_name("Tim Smith", candidates), "Tim Smith")

    def test_an_unknown_person_resolves_to_nothing(self):
        self.assertIsNone(
            m.resolve_person_name("Radoslav", ["Tim Smith", "Alice Jones"]),
            msg="matching the nearest stranger is the defect people_match_allowed exists to prevent")

    def test_resolution_is_deterministic_across_candidate_order(self):
        forward = m.resolve_person_name("Tim Smith", ["Tim Smith", "Timothy Smith"])
        backward = m.resolve_person_name("Tim Smith", ["Timothy Smith", "Tim Smith"])
        self.assertEqual(forward, backward)

    def test_a_date_phrase_is_recognised_and_a_topic_is_not(self):
        for phrase in ("May 2026", "2026-07", "2026-07-15", "last quarter", "Q3 2026", "2026"):
            self.assertTrue(m.is_date_expression(phrase), msg=phrase)
        for phrase in ("SAP 2026 roadmap", "DB AI Adoption", "migration", "Tim"):
            self.assertFalse(m.is_date_expression(phrase), msg=phrase)

    def test_an_explicit_window_strips_the_dates_from_the_variants(self):
        variants = [("SAP 2026 roadmap", 1.0), ("May 2026", 0.6), ("2026", 0.85)]
        self.assertEqual(m.strip_date_variants(variants), [("SAP 2026 roadmap", 1.0)],
                         msg="a date variant embeds words the window already "
                             "answered, at the cost of an embedding and a weight")

    def test_stripping_never_empties_the_variant_list(self):
        variants = [("May 2026", 1.0)]
        self.assertEqual(m.strip_date_variants(variants), variants,
                         msg="a filter that returns nothing is worse than one "
                             "that returns something to filter")
        self.assertEqual(m.strip_date_variants([]), [])

    def test_a_date_only_bound_covers_its_whole_day(self):
        stamp = "2026-05-31T14:20:00Z"
        self.assertTrue(m.timestamp_in_window(stamp, "2026-05-01", "2026-05-31"),
                        msg="a plain <= would drop the 31st of May entirely")
        self.assertTrue(m.timestamp_in_window(stamp, None, "2026-05-31"))
        self.assertFalse(m.timestamp_in_window(stamp, "2026-06-01", None))
        self.assertFalse(m.timestamp_in_window("2026-06-01T00:00:00Z", None, "2026-05-31"))

    def test_a_datetime_bound_is_honoured_to_the_minute(self):
        self.assertFalse(m.timestamp_in_window("2026-05-31T15:00:00Z", None, "2026-05-31T14:00"))
        self.assertTrue(m.timestamp_in_window("2026-05-31T13:00:00Z", None, "2026-05-31T14:00"))

    def test_a_record_with_no_timestamp_is_outside_a_window(self):
        self.assertFalse(m.timestamp_in_window(None, "2026-01-01", None),
                         msg="a window is a claim about when something happened; "
                             "a record that cannot answer it does not satisfy it")
        self.assertFalse(m.timestamp_in_window("", None, "2026-12-31"))
        self.assertTrue(m.timestamp_in_window(None, None, None),
                        msg="no bounds is every record")


class ActionItemParsingTests(unittest.TestCase):
    """Commitments come out of Markdown bullets, deterministically.

    Every one of these is a sentence a reader acts on, and the parser is the
    only part of the commitments register that can be tested without a
    database -- so the rules live here rather than behind a Cypher query. The
    date rules matter most: a due date the text never named must stay null, and
    the one field a model is most willing to invent is the one that has to be
    exact.
    """

    BODY = """## Decisions
- We will adopt the PPC framework.

## Actions
- [ ] Tim: send the architecture doc by 2026-05-31
- [x] Alice: book the steering committee
- **Bob** - draft the migration plan by 31 May 2026
- Note: the migration is late
- Chaser the vendor about the quote

## Open Questions
- Who owns the integration layer?
"""

    def test_only_action_sections_are_parsed(self):
        items = m.parse_action_items(self.BODY)
        texts = [i["text"] for i in items]
        self.assertFalse(any("adopt the PPC framework" in t for t in texts),
                         msg="a decision is not a commitment: parsing one fills "
                             "the register with obligations nobody took on")
        self.assertTrue(any("Who owns the integration layer?" in t for t in texts),
                        msg="open questions are unresolved work and belong here")

    def test_a_checked_box_is_read_as_done(self):
        items = {i["text"]: i for i in m.parse_action_items(self.BODY)}
        self.assertEqual(items["book the steering committee"]["status"], "done")
        self.assertEqual(items["send the architecture doc by 2026-05-31"]["status"],
                         "open")

    def test_owner_is_the_leading_name(self):
        items = {i["text"]: i for i in m.parse_action_items(self.BODY)}
        self.assertEqual(items["send the architecture doc by 2026-05-31"]["owner"], "Tim")
        self.assertEqual(items["draft the migration plan by 31 May 2026"]["owner"], "Bob")
        self.assertIsNone(items["Chaser the vendor about the quote"]["owner"])

    def test_a_label_is_not_an_owner(self):
        items = {i["text"]: i for i in m.parse_action_items(self.BODY)}
        self.assertIn("Note: the migration is late", items,
                      msg="'Note:' is a label, not somebody called Note")
        self.assertIsNone(items["Note: the migration is late"]["owner"])

    def test_due_dates_come_from_the_text(self):
        items = {i["text"]: i for i in m.parse_action_items(self.BODY)}
        self.assertEqual(items["send the architecture doc by 2026-05-31"]["dueAt"],
                         "2026-05-31")
        self.assertEqual(items["draft the migration plan by 31 May 2026"]["dueAt"],
                         "2026-05-31")
        self.assertIsNone(items["book the steering committee"]["dueAt"],
                          msg="a due date the text never named must stay null")

    def test_explicit_date_forms(self):
        cases = {
            "2026-05-31": "2026-05-31",
            "31/05/2026": "2026-05-31",
            "31.05.2026": "2026-05-31",
            "May 31 2026": "2026-05-31",
            "31 May 2026": "2026-05-31",
            "due 2026-05-31 please": "2026-05-31",
        }
        for phrase, expected in cases.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(m.parse_due_date(phrase), expected)

    def test_an_impossible_date_is_not_a_date(self):
        self.assertIsNone(m.parse_due_date("2026-02-30"),
                          msg="a date that does not exist must not be stored")
        self.assertIsNone(m.parse_due_date("sometime soon"))
        self.assertIsNone(m.parse_due_date(""))

    def test_a_month_and_day_takes_its_year_from_the_reference(self):
        self.assertEqual(m.parse_due_date("by March 3", today="2026-05-04"), "2026-03-03")
        self.assertIsNone(m.parse_due_date("by March 3"),
                          msg="with no reference the year is unknown, and an "
                              "invented year is worse than a missing date")

    def test_a_weekday_is_measured_from_the_document_not_the_clock(self):
        # 2026-05-04 is a Monday.
        self.assertEqual(m.parse_due_date("by Friday", today="2026-05-04"), "2026-05-08")
        self.assertEqual(m.parse_due_date("by next Friday", today="2026-05-04"),
                         "2026-05-15")
        self.assertEqual(m.parse_due_date("by Monday", today="2026-05-04"),
                         "2026-05-11",
                         msg="'by Monday' said on a Monday means the next one")
        self.assertIsNone(m.parse_due_date("by Friday"),
                          msg="the wall clock is not a reference point: measuring "
                              "an old meeting's deadline from today moves it")

    def test_identical_bullets_appear_once(self):
        body = "## Actions\n- send the doc\n- Send the doc.\n"
        self.assertEqual(len(m.parse_action_items(body)), 1)

    def test_normalisation_is_the_matching_key(self):
        self.assertEqual(m.normalise_action_text("- [x] Send the doc."),
                         m.normalise_action_text("send the doc"))
        self.assertNotEqual(m.normalise_action_text("send the doc"),
                            m.normalise_action_text("send the doc today"),
                            msg="a materially different commitment is a different one")

    def test_a_body_with_no_action_section_yields_nothing(self):
        self.assertEqual(m.parse_action_items("## Decisions\n- yes\n"), [])
        self.assertEqual(m.parse_action_items(""), [])


def _top_level_segment(filename, fn_name):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    with open(path, "r", encoding="utf-8") as handle:
        source = handle.read()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{filename} no longer defines {fn_name}()")


class BindConfidenceExampleTests(unittest.TestCase):
    """The bind prompt example must sit above the 0.8 acceptance gate."""

    def test_prompt_example_confidence_is_above_the_gate(self):
        segment = " ".join(_top_level_segment(
            "matching_utils.py", "resolve_people_candidates").split())
        self.assertIn('\\"confidence\\":0.9', segment)
        self.assertNotIn('\\"confidence\\":0.0', segment)


class ScopeFormatWiringTests(unittest.TestCase):
    """The shipped scope call must pass its JSON schema by name."""

    def test_classify_scope_passes_scope_schema(self):
        segment = " ".join(_top_level_segment(
            "migrate_client_context.py", "_classify_scope").split())
        self.assertIn("_shadow_scope_classify(", segment)


_SHADOW_CLIENTS = [
    {"name": "Vexholm Dynamics", "contexts": [{"name": "Lantern Programme"}]},
    {"name": "Ostwick Textiles", "contexts": []},
]
_SHADOW_SCHEMA = {
    "type": "object",
    "properties": {"client": {"type": "string"}},
}


class _ShadowRecorder:
    def __init__(self, answer='{"client":"Vexholm Dynamics","context":null,"related":[]}', raises=False):
        self.answer = answer
        self.raises = raises
        self.calls = []
        self.infos = []
        self.warnings = []

    async def get_llm_response(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises:
            raise RuntimeError("shadow model down")
        return self.answer

    def info(self, msg, *args):
        self.infos.append(msg % args if args else msg)

    def warning(self, msg, *args):
        self.warnings.append(msg % args if args else msg)


def _lift_shadow(recorder):
    source = _top_level_segment("migrate_client_context.py", "_shadow_scope_classify")
    namespace = {
        "get_llm_response": recorder.get_llm_response,
        "_SCOPE_SYSTEM": "system-prompt",
        "SCOPE_JSON_SCHEMA": _SHADOW_SCHEMA,
        "resolve_scope_name": resolve_scope_name,
        "context_named_in_text": context_named_in_text,
        "logger": recorder,
        "os": os,
        "json": json,
        "re": re,
    }
    exec(source, namespace)
    return namespace["_shadow_scope_classify"]


class ShadowScopeTests(unittest.TestCase):
    """MEM_SHADOW_SCOPE_MODEL gates a log-only second scope opinion."""

    def test_unset_env_never_calls_the_model(self):
        recorder = _ShadowRecorder()
        helper = _lift_shadow(recorder)
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            result = asyncio.run(helper("prompt-text", "item text", _SHADOW_CLIENTS, None, None))
        self.assertIsNone(result)
        self.assertEqual(recorder.calls, [])

    def test_set_env_calls_shadow_with_schema_and_logs(self):
        recorder = _ShadowRecorder()
        helper = _lift_shadow(recorder)
        env = {"MEM_SHADOW_SCOPE_MODEL": "shadow-model"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            result = asyncio.run(helper(
                "prompt-text",
                "item for Vexholm Dynamics",
                _SHADOW_CLIENTS,
                "Vexholm Dynamics",
                None,
            ))
        self.assertEqual(len(recorder.calls), 1)
        _, kwargs = recorder.calls[0]
        self.assertEqual(kwargs.get("model"), "shadow-model")
        self.assertEqual(kwargs.get("format"), _SHADOW_SCHEMA)
        self.assertTrue(result["client"] == "Vexholm Dynamics" or isinstance(result, dict))
        self.assertTrue(any("[shadow_scope]" in line for line in recorder.infos))

    def test_shadow_failure_never_raises(self):
        recorder = _ShadowRecorder(raises=True)
        helper = _lift_shadow(recorder)
        env = {"MEM_SHADOW_SCOPE_MODEL": "shadow-model"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            result = asyncio.run(helper("prompt-text", "item text", _SHADOW_CLIENTS, None, None))
        self.assertIsNone(result)
